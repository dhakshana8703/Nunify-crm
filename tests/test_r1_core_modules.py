"""Pure unit tests for R1-10 event roles, R1-12 named personas, and R1-13 health alerts."""

import unittest

from crm_core.event_roles import detect_event_roles
from crm_core.personas import SEEDED_PERSONAS, persona_search_filters, validate_persona
from crm_core.source_alerts import RecordingAlertSink, dispatch_health_alert


class EventRolesTest(unittest.TestCase):
    def test_detects_all_seven_phrases_and_non_account_venue(self):
        text = (
            "Annual Gala hosted by Robotics Assoc, produced by Apex Events, "
            "managed by Crew Co, organized by Summit Group, "
            "in partnership with Health Alliance, sponsored by TechCorp, "
            "powered by CloudSoft."
        )
        roles = detect_event_roles(page_text=text, venue_name="Austin Convention Center")
        by_role = {(r["role"], r["name"]) for r in roles}
        self.assertIn(("host", "Robotics Assoc"), by_role)
        self.assertIn(("producer", "Apex Events"), by_role)
        self.assertIn(("producer", "Crew Co"), by_role)
        self.assertIn(("producer", "Summit Group"), by_role)
        self.assertIn(("client", "Health Alliance"), by_role)
        self.assertIn(("sponsor", "TechCorp"), by_role)
        self.assertIn(("sponsor", "CloudSoft"), by_role)
        venues = [r for r in roles if r["role"] == "venue"]
        self.assertEqual(len(venues), 1)
        self.assertFalse(venues[0]["create_account"])

    def test_agency_domain_and_email_vs_brand_split(self):
        roles = detect_event_roles(
            organizer_name="Apex Agency",
            organizer_email="ops@apexagency.example",
            brand_domain="https://events.bigclient.org/summit",
            agency_domains=("apexagency.example",),
        )
        role_map = {(r["role"], r["domain"]) for r in roles}
        self.assertIn(("producer", "apexagency.example"), role_map)
        self.assertIn(("client", "bigclient.org"), role_map)

    def test_fallback_single_organizer_is_host(self):
        roles = detect_event_roles(organizer_name="Solo Society", brand_domain="solo.org")
        self.assertEqual(len(roles), 1)
        self.assertEqual(roles[0]["role"], "host")
        self.assertTrue(roles[0]["create_account"])


class PersonasCoreTest(unittest.TestCase):
    def test_unknown_falls_back_to_corporate_and_preserves_seniorities_departments(self):
        seeded = [dict(item, id=idx + 1) for idx, item in enumerate(SEEDED_PERSONAS)]
        unk = persona_search_filters(seeded, "Unknown")
        corp = persona_search_filters(seeded, "Corporate")
        assoc = persona_search_filters(seeded, "Association")
        self.assertEqual(unk["person_titles"], corp["person_titles"])
        self.assertIn("c_suite", unk["person_seniorities"])
        self.assertIn("marketing", unk["person_departments"])
        self.assertIn("Executive Director", assoc["person_titles"])
        self.assertNotEqual(assoc["person_titles"], corp["person_titles"])

    def test_validate_persona_rejects_bad_inputs(self):
        with self.assertRaises(ValueError):
            validate_persona(org_type="Association", tier="P3", name="Bad", title_keywords="CEO")
        with self.assertRaises(ValueError):
            validate_persona(org_type="Association", tier="P1", name="", title_keywords="CEO")
        clean = validate_persona(
            org_type="association", tier="p1", name="Execs",
            title_keywords="CEO, Executive Director, CEO",
            seniorities="c_suite, vp", departments="executive",
        )
        self.assertEqual(clean["org_type"], "Association")
        self.assertEqual(clean["title_keywords"], ["CEO", "Executive Director"])


class SourceAlertsTest(unittest.TestCase):
    def test_dispatches_urgent_alerts_and_skips_info_only_skip(self):
        sink = RecordingAlertSink()
        self.assertFalse(dispatch_health_alert(sink, source_slug="cvent", run_id=1, kind="skipped",
                                               message="active", occurred_at="2026-12-31T00:00:00Z"))
        self.assertTrue(dispatch_health_alert(sink, source_slug="cvent", run_id=2, kind="zero_records",
                                              message="0 rows returned", occurred_at="2026-12-31T01:00:00Z"))
        self.assertEqual(len(sink.messages), 1)
        self.assertEqual(sink.messages[0]["kind"], "zero_records")
        self.assertIn("cvent", sink.messages[0]["subject"])
