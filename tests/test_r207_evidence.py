import json
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, transaction


class AccountPageEvidenceTest(unittest.TestCase):
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r207-evidence-{uuid4().hex}"
        folder.mkdir(parents=True)
        self.addCleanup(folder.rmdir)
        path = folder / "crm.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            self.addCleanup(path.with_name(path.name + suffix).unlink, missing_ok=True)
        return path

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        observed = datetime(2026, 11, 30, 20, tzinfo=timezone.utc)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: observed)
        self.client = self.app.test_client()
        form = RenderedForm("/login")
        form.feed(self.client.get("/login").get_data(as_text=True))
        self.assertEqual(self.client.post("/login", data={
            **form.hidden, "email": "manager@example.test", "password": DEMO_PASSWORD,
        }).status_code, 303)
        with closing(connect(self.database)) as db, transaction(db):
            self.account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type, platform, platform_confidence,
                    members, region, next_event_date, facts_as_of)
                VALUES ('two-sources', 'Two Source Society', 'society.example', 'Association', 'cvent', 'confirmed',
                    2400, 'India', '2026-12-01', '2026-12-01')
            """).lastrowid
            owner = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            db.execute("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'working')",
                       (self.account, owner))
            self.directory = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('directory-only', 'Directory Society', 'broken host')
            """).lastrowid
            self.add_source(db, self.account, "directory", "two-source-listing", {
                "id": "two-source-listing", "name": "Two Source Society", "country": "India", "members": "2400",
            })
            self.add_source(db, self.directory, "directory", "only-listing", {
                "id": "only-listing", "name": "Directory Society",
            })
            for account, score in ((self.account, 75), (self.directory, 30)):
                db.execute("""
                    INSERT INTO qualifications(account_id, score, signals, observed_at)
                    VALUES (?, ?, ?, '2026-11-30T20:00:00+00:00')
                """, (account, score, json.dumps([{"label": "Registration platform - Cvent", "points": 30}])))
            for key, title, day in (
                ("past", "Past forum fixture", "2026-11-30"),
                ("later", "Later forum fixture", "2026-12-22"),
                ("today", "Today forum fixture", "2026-12-01"),
                ("unknown", "Undated forum fixture", ""),
            ):
                self.add_event(db, key, title, day)

    def add_source(self, db, account, source, source_id, details, url=""):
        db.execute("""
            INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
            VALUES (?, ?, ?, 'test', ?, ?, '{}')
        """, (source, source_id, url, account, json.dumps(details)))
        return db.execute(
            "SELECT id FROM source_records WHERE source = ? AND source_id = ?",
            (source, source_id),
        ).fetchone()["id"]

    def add_event(self, db, key, title, day):
        self.add_source(db, self.account, "cvent", key, {
            "event_name": title, "start_date_iso": day, "evidence_keys": [],
        }, f"https://web.cvent.com/event/{key}/summary")

    def account_html(self, account, query=""):
        page = self.client.get(f"/accounts/{account}{query}")
        self.assertEqual(page.status_code, 200)
        return page.get_data(as_text=True)

    def test_r2071_header_combines_domain_sources_and_work_facts(self):
        header = self.account_html(self.account).split('<header class="account-header">', 1)[1].split("</header>", 1)[0]
        for value in ('href="https://society.example"', "Association", "Cvent", "Directory of Associations",
                      "India", "2400", "Next event", "2026-12-01", "Working", "Riya", "Fit score</dt><dd>75"):
            with self.subTest(value=value):
                self.assertIn(value, header)

    def test_r2072_why_panel_has_confirmed_events_and_preserves_directory_evidence(self):
        for account, expected in ((self.account, "Two Source Society"), (self.directory, "Directory Society")):
            page = self.account_html(account)
            why = page.split('aria-labelledby="why-account-heading"', 1)[1].split("</section>", 1)[0]
            self.assertIn(f"The Directory of Associations lists {expected}", why)
            if account == self.account:
                self.assertIn("Uses Cvent - confirmed", why)
                self.assertIn('href="https://web.cvent.com/event/today/summary"', why)
                self.assertIn('<time datetime="2026-12-01">', why)
                self.assertIn("Today forum fixture", why)
            else:
                self.assertNotIn("Uses Cvent - confirmed", why)
                self.assertNotIn('href="https://broken host"', page)
                self.assertIn("Detected in saved website evidence", page)

    def test_r2073_account_events_order_today_upcoming_past_and_undated(self):
        def event_panel(page):
            return page.split('aria-labelledby="events-heading"', 1)[1].split("</section>", 1)[0]

        panel = event_panel(self.account_html(self.account))
        positions = [panel.index(f"{name} forum fixture") for name in ("Today", "Later", "Past", "Undated")]
        self.assertEqual(positions, sorted(positions))
        with closing(connect(self.database)) as db, transaction(db):
            for index in range(49):
                self.add_event(db, f"archived-{index}", f"Archived fixture {index}", "2025-03-01")
        first = event_panel(self.account_html(self.account))
        self.assertIn("Later forum fixture", first)
        self.assertIn("Page 1 of 2", first)
        second = event_panel(self.account_html(self.account, "?event_page=2"))
        self.assertIn("Page 2 of 2", second)
        self.assertIn("Undated forum fixture", second)
        self.assertNotIn("Later forum fixture", second)
        api = self.client.get(f"/api/events?account_id={self.account}&sort_by=date").get_json()
        self.assertEqual(api["events"][0]["event_name"], "Archived fixture 0")

    def test_r2073_next_event_uses_same_owner_calendar_as_events_list(self):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET timezone = 'America/New_York' WHERE email = 'riya@example.test'")
        page = self.account_html(self.account)
        header = page.split('<header class="account-header">', 1)[1].split("</header>", 1)[0]
        self.assertIn('Next event</dt><dd><time datetime="2026-11-30">', header)
        events = page.split('aria-labelledby="events-heading"', 1)[1]
        self.assertLess(events.index("Past forum fixture"), events.index("Today forum fixture"))

    def test_r2072_company_and_blank_cvent_evidence_never_appear_as_events(self):
        with closing(connect(self.database)) as db, transaction(db):
            identifiers = [
                self.add_source(db, self.account, "cvent", key, {
                    "event_name": f"{name} evidence fixture", "start_date_iso": "2026-12-02", "evidence_keys": [],
                }, f"https://web.cvent.com/{name}/summary")
                for key, name in (("company:demo", "Company-only"), ("   ", "Blank-key"))
            ]
        page = self.account_html(self.account)
        for title in ("Company-only evidence fixture", "Blank-key evidence fixture"):
            self.assertFalse(title in page, f"{title} appeared as an event")
        self.assertIn("4 saved", page)
        api = self.client.get(f"/api/events?account_id={self.account}").get_json()
        self.assertEqual(api["total"], 4)
        for identifier in identifiers:
            self.assertEqual(self.client.get(f"/api/events/{identifier}").status_code, 404)
        with closing(connect(self.database, read_only=True)) as db:
            for identifier in identifiers:
                self.assertIsNotNone(db.execute("SELECT id FROM source_records WHERE id = ?", (identifier,)).fetchone())

    def test_r2072_company_only_evidence_does_not_confirm_event_usage(self):
        with closing(connect(self.database)) as db, transaction(db):
            self.add_source(db, self.directory, "cvent", "company:directory-fixture", {"evidence_keys": []})
        page = self.account_html(self.directory)
        self.assertFalse("Confirmed by event evidence" in page)
        self.assertFalse("Uses Cvent - confirmed" in page)
        self.assertIn("No Cvent events are linked to this account.", page)

        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE accounts SET platform = 'cvent', platform_confidence = 'confirmed', facts_as_of = ? WHERE id = ?",
                       ("2026-12-01", self.directory))
        verified_company = self.account_html(self.directory)
        self.assertIn("Confirmed by Cvent company evidence", verified_company)
        self.assertIn("Uses Cvent - confirmed", verified_company)

    def test_r2073_legacy_event_without_optional_evidence_keys_is_readable(self):
        with closing(connect(self.database)) as db, transaction(db):
            identifier = self.add_source(db, self.account, "cvent", "legacy-event", {
                "event_name": "Legacy event fixture", "start_date_iso": "2026-12-09",
            })
        self.assertIn("Legacy event fixture", self.account_html(self.account))
        response = self.client.get(f"/api/events/{identifier}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["evidence_keys"], [])


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresAccountPageEvidenceTest(PostgresDatabase, AccountPageEvidenceTest):
    pass
