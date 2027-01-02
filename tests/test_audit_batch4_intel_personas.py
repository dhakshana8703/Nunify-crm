"""Focused regression tests for Batch 4 R1/R2 audit fixes (A-6, B-3)."""

import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from crm_core.event_roles import detect_event_roles
from crm_core.personas import SEEDED_PERSONAS
from crm_core.website_crawl import CrawlPage, extract_website_evidence
from crm_store import connect, initialize
from persona_store import SqlPersonaStore, initialize_personas
from workflow_store import initialize as initialize_workflow


class Batch4IntelPersonasTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "batch4.sqlite3"
        initialize(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a6_event_roles_matches_uppercase_and_sentence_initial_phrases_without_false_positives(self):
        roles_upper = detect_event_roles(page_text="PRODUCED BY Acme Events LLC. Sponsored by Beta Corp.")
        by_role = {(r["role"], r["name"]) for r in roles_upper}
        self.assertIn(("producer", "Acme Events LLC"), by_role)
        self.assertIn(("sponsor", "Beta Corp"), by_role)

        roles_title = detect_event_roles(page_text="Produced by Apex Global and Hosted by Summit Org.")
        by_role_title = {(r["role"], r["name"]) for r in roles_title}
        self.assertIn(("producer", "Apex Global"), by_role_title)
        self.assertIn(("host", "Summit Org"), by_role_title)

        # Lowercase prose must not turn generic words into organizations.
        roles_fp = detect_event_roles(page_text="This guide is produced by volunteers for local members.")
        self.assertEqual(roles_fp, [])

    def test_a6_website_crawl_exposes_bounded_page_text_organizer_email_and_brand_domain(self):
        html = """
        <html>
          <head><title>Northstar Annual Conference</title></head>
          <body>
            <h1>Northstar Annual Conference 2027</h1>
            <p>Join us May 12-14, 2027 in Chicago, IL.</p>
            <p>PRODUCED BY Stellar Events Group. Register at <a href="mailto:events@stellarevents.com">Email us</a>.</p>
          </body>
        </html>
        """
        page = CrawlPage(url="https://northstar.org/events", html=html, final_url="https://northstar.org/events")
        out = extract_website_evidence(
            [page], website_url="https://northstar.org", observed_at=datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc),
        )
        event = out["event"]
        self.assertIsNotNone(event)
        self.assertIn("PRODUCED BY Stellar Events Group", event["page_text"])
        self.assertEqual(event["organizer_email"], "events@stellarevents.com")
        self.assertEqual(event["brand_domain"], "northstar.org")
        self.assertLessEqual(len(event["page_text"]), 4000)

        roles = detect_event_roles(
            organizer_name=event["name"],
            organizer_email=event["organizer_email"],
            brand_domain=event["brand_domain"],
            page_text=event["page_text"],
        )
        self.assertTrue(any(r["role"] == "producer" and "Stellar Events Group" in r["name"] for r in roles))

    def test_b3_organizer_p2_includes_exhibitor_sales_manager(self):
        org_p2 = next(p for p in SEEDED_PERSONAS if p["org_type"] == "Organizer" and p["tier"] == "P2")
        self.assertIn("Exhibitor Sales Manager", org_p2["title_keywords"])

    def test_b3_persona_backfill_skips_ambiguous_matches_and_preserves_custom_personas(self):
        with closing(connect(self.db_path)) as db:
            with db:
                initialize_workflow(db)
            initialize_personas(db)
            store = SqlPersonaStore(db)
            # Customize an Organizer P2 persona (must be preserved) and add a second active Organizer P2 persona.
            org_p2 = next(p for p in store.list_personas() if p["org_type"] == "Organizer" and p["tier"] == "P2")
            with db:
                store.update(
                    org_p2["id"], org_type="Organizer", tier="P2", name=org_p2["name"],
                    title_keywords="Custom Organizer Lead", seniorities="manager", departments="events", active=True,
                )
                store.create(
                    org_type="Organizer", tier="P2", name="Organizer P2 Alternate",
                    title_keywords="Floor Manager", seniorities="manager", departments="events", active=True,
                )
                acc_org = db.execute(
                    "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                    "VALUES ('org-amb', 'Amb Org', 'amb.org', 'amb.org', 'Organizer')"
                ).lastrowid
                acc_uni = db.execute(
                    "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                    "VALUES ('uni-uniq', 'Uniq Uni', 'uniq.edu', 'uniq.edu', 'University')"
                ).lastrowid
                p_amb = db.execute(
                    "INSERT INTO people(account_id, name, email, persona) VALUES (?, 'Ambiguous Pat', 'pat@amb.org', 'P2')",
                    (acc_org,),
                ).lastrowid
                p_uniq = db.execute(
                    "INSERT INTO people(account_id, name, email, persona) VALUES (?, 'Unique Sam', 'sam@uniq.edu', 'P2')",
                    (acc_uni,),
                ).lastrowid

            initialize_personas(db)

            # Ambiguous multi-match must remain NULL; unique match maps cleanly; custom persona untouched.
            self.assertIsNone(db.execute("SELECT persona_id FROM people WHERE id = ?", (p_amb,)).fetchone()[0])
            self.assertIsNotNone(db.execute("SELECT persona_id FROM people WHERE id = ?", (p_uniq,)).fetchone()[0])
            reloaded = store.get(org_p2["id"])
            self.assertEqual(reloaded["title_keywords"], ["Custom Organizer Lead"])


if __name__ == "__main__":
    unittest.main()
