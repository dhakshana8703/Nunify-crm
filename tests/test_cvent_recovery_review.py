"""Regression tests for Cvent historical recovery staging and Admin-only review creation."""

import json
import re
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import cvent_import
from app import create_app
from crm_store import connect
from workflow_store import DEMO_PASSWORD, timestamp


class CventRecoveryReviewTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(__file__).resolve().parents[1] / "instance" / f"cvent-rec-test-{uuid4().hex}"
        self.folder.mkdir(parents=True)
        self.addCleanup(self._cleanup)
        self.database = self.folder / "recovery.sqlite3"
        self.app = create_app(self.database, demo=True)
        self.app.testing = True

        self.event_new_id = str(uuid4())
        self.event_merge_id = str(uuid4())
        self.event_supp_id = str(uuid4())
        self.event_plat_id = str(uuid4())
        self.event_blank_id = str(uuid4())

        self.export = self.folder / "master_cvent_events.json"
        self.export.write_text(json.dumps([
            {
                "event_uuid": self.event_new_id,
                "cvent_url": f"https://web.cvent.com/event/{self.event_new_id}/summary",
                "event_name": "Avalara Summit 2027",
                "organizer": "AVALARA",
                "client_domain": "events.avalara.com",
                "resolved_url": "https://events.avalara.com/summit",
                "start_date": "2027-05-10",
                "end_date": "2027-05-12",
                "contact_email": "private.person@avalara.com",
                "contact_name": "Private Person",
                "contact_phone": "555-0100",
                "creator_email": "creator@avalara.com",
                "general_emails": ["events@avalara.com"],
            },
            {
                "event_uuid": self.event_merge_id,
                "cvent_url": f"https://web.cvent.com/event/{self.event_merge_id}/summary",
                "event_name": "ABOTA Annual Meeting",
                "organizer": "ABOTA",
                "client_domain": "web.cvent.com",
                "resolved_url": f"https://web.cvent.com/event/{self.event_merge_id}/summary",
                "start_date": "2027-06-01",
                "end_date": "2027-06-03",
                "contact_email": "secret@abota.org",
            },
            {
                "event_uuid": self.event_supp_id,
                "cvent_url": f"https://web.cvent.com/event/{self.event_supp_id}/summary",
                "event_name": "Suppressed Event",
                "organizer": "Blocked Org",
                "client_domain": "blocked.example",
                "resolved_url": "https://blocked.example/event",
                "start_date": "2027-07-01",
                "end_date": "2027-07-02",
                "contact_email": "x@blocked.example",
            },
            {
                "event_uuid": self.event_plat_id,
                "cvent_url": f"https://web.cvent.com/event/{self.event_plat_id}/summary",
                "event_name": "Cvent Subdomain Event",
                "organizer": "cventevents",
                "client_domain": "sample.cventevents.com",
                "resolved_url": "https://sample.cventevents.com/event",
                "start_date": "2027-08-01",
                "end_date": "2027-08-02",
                "contact_email": "x@sample.cventevents.com",
            },
            {
                "event_uuid": self.event_blank_id,
                "cvent_url": f"https://web.cvent.com/event/{self.event_blank_id}/summary",
                "event_name": "No Organizer Event",
                "organizer": "",
                "client_domain": "web.cvent.com",
                "resolved_url": f"https://web.cvent.com/event/{self.event_blank_id}/summary",
                "start_date": "2027-09-01",
                "end_date": "2027-09-02",
            },
            {
                "event_uuid": "11111111-1111-4111-8111-111111111111",
                "cvent_url": "https://web.cvent.com/event/11111111-1111-4111-8111-111111111111/summary",
                "event_name": "HFMA Annual",
                "organizer": "HFMA",
                "client_domain": "web.cvent.com",
                "resolved_url": "https://web.cvent.com/event/11111111-1111-4111-8111-111111111111/summary",
                "start_date": "2027-10-01",
                "end_date": "2027-10-02",
                "contact_email": "info@hfma.org",
            },
        ]), encoding="utf-8")

        with closing(connect(self.database)) as db, db:
            self.dir_account_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type)
                VALUES ('abota', 'American Board of Trial Advocates', 'abota.org', 'abota.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'DIR-1', 'https://directoryofassociations.com/view/?di=1', 'dir.json', ?, '{}', '{}')
            """, (self.dir_account_id,))
            db.execute("""
                INSERT INTO suppression(kind, value, reason, created_at)
                VALUES ('domain', 'blocked.example', 'customer', ?)
            """, (timestamp(),))
            # Simulate an already-merged Directory + Cvent account whose Cvent link lives in imported_source_evidence
            self.hfma_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type)
                VALUES ('hfma', 'HFMA', 'hfma.org', 'hfma.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'DIR-HFMA', 'https://directoryofassociations.com/view/?di=2', 'dir.json', ?, '{}', '{}')
            """, (self.hfma_id,))
            db.execute("""
                INSERT INTO imported_source_evidence(source_slug, external_id, account_id, source_url, observed_at, payload_json)
                VALUES ('cvent', 'company:hfma', ?, 'https://web.cvent.com/event/x', ?, '{}')
            """, (self.hfma_id, timestamp()))

    def _cleanup(self):
        for p in self.folder.iterdir():
            p.unlink()
        self.folder.rmdir()

    def _sign_in(self, role):
        client = self.app.test_client()
        page = client.get("/login")
        token = self._field(page, "csrf_token")
        resp = client.post("/login", data={
            "email": f"{role}@example.test", "password": DEMO_PASSWORD, "csrf_token": token,
        })
        self.assertEqual(resp.status_code, 303)
        return client

    @staticmethod
    def _field(response, field):
        return re.search(rf'name="{field}" value="([^"]+)"', response.get_data(as_text=True))[1]

    def _seed_review_row(self, event_id, organizer, client_domain, candidate_domain, recovery_class):
        payload = dict(cvent_import._record({
            "event_uuid": event_id,
            "cvent_url": f"https://web.cvent.com/event/{event_id}/summary",
            "event_name": f"{organizer} Summit",
            "organizer": organizer,
            "client_domain": client_domain,
            "start_date": "2027-06-10",
            "end_date": "2027-06-11",
        }, {}, {}), duplicate=False, shared_domain=False)
        payload["details"]["candidate_domain"] = candidate_domain
        payload["details"]["recovery_class"] = recovery_class
        with closing(connect(self.database)) as db, db:
            run_id = db.execute("""
                INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at)
                VALUES ('cvent', 'cvent-historical-recovery', 'manual', 'ready', ?)
            """, (timestamp(),)).lastrowid
            db.execute("""
                INSERT INTO source_run_rows(run_id, row_number, payload_json, result, detail)
                VALUES (?, 1, ?, 'review', 'Candidate requires Admin review.')
            """, (run_id, json.dumps(payload)))
        return run_id

    def test_admin_only_approve_and_create_account(self):
        run_id = self._seed_review_row(
            self.event_new_id, "AVALARA", "events.avalara.com", "avalara.com", "strong_non_platform",
        )
        path = f"/source-review/{run_id}/1"

        manager = self._sign_in("manager")
        page = manager.get(path)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b'value="created"', page.data)
        forbidden = manager.post(path, data={
            "csrf_token": self._field(page, "csrf_token"),
            "version": self._field(page, "version"),
            "decision": "created",
            "new_name": "Avalara",
            "new_domain": "avalara.com",
            "evidence_url": "https://avalara.com/events",
            "organization_type": "Corporate",
            "reason": "Verified website.",
        })
        self.assertEqual(forbidden.status_code, 403)

        admin = self._sign_in("admin")
        apage = admin.get(path)
        self.assertIn(b'value="created"', apage.data)
        csrf, version = self._field(apage, "csrf_token"), self._field(apage, "version")

        # Rejects platform domain
        self.assertEqual(admin.post(path, data={
            "csrf_token": csrf, "version": version, "decision": "created",
            "new_name": "Fake Cvent", "new_domain": "web.cvent.com",
            "evidence_url": "https://web.cvent.com/event", "reason": "Test.",
        }).status_code, 400)
        # Rejects placeholder name
        self.assertEqual(admin.post(path, data={
            "csrf_token": csrf, "version": version, "decision": "created",
            "new_name": "cventevents", "new_domain": "avalara.com",
            "evidence_url": "https://avalara.com/events", "reason": "Test.",
        }).status_code, 400)
        # Rejects mismatched HTTPS evidence URL
        self.assertEqual(admin.post(path, data={
            "csrf_token": csrf, "version": version, "decision": "created",
            "new_name": "Avalara", "new_domain": "avalara.com",
            "evidence_url": "https://unrelated.example/events", "reason": "Test.",
        }).status_code, 400)
        # Rejects suppressed domain
        self.assertEqual(admin.post(path, data={
            "csrf_token": csrf, "version": version, "decision": "created",
            "new_name": "Blocked Org", "new_domain": "blocked.example",
            "evidence_url": "https://blocked.example/events", "reason": "Test.",
        }).status_code, 409)
        # Rejects existing root domain (must Link instead of duplicate)
        self.assertEqual(admin.post(path, data={
            "csrf_token": csrf, "version": version, "decision": "created",
            "new_name": "ABOTA", "new_domain": "abota.org",
            "evidence_url": "https://abota.org/events", "reason": "Test.",
        }).status_code, 409)

        # Valid Admin create succeeds (subdomain proof allowed for root domain)
        ok = admin.post(path, data={
            "csrf_token": csrf, "version": version, "decision": "created",
            "new_name": "Avalara", "new_domain": "events.avalara.com",
            "evidence_url": "https://events.avalara.com/summit",
            "organization_type": "Corporate", "reason": "Verified first-party event page.",
        })
        self.assertEqual(ok.status_code, 303)

        with closing(connect(self.database)) as db:
            acc = db.execute("SELECT id, name, domain, root_domain, organization_type FROM accounts WHERE root_domain = 'avalara.com'").fetchone()
            self.assertIsNotNone(acc)
            self.assertEqual((acc["name"], acc["domain"], acc["organization_type"]), ("Avalara", "avalara.com", "Corporate"))
            rec = db.execute("SELECT account_id, details_json FROM source_records WHERE source_id = ?", (self.event_new_id,)).fetchone()
            self.assertEqual(rec["account_id"], acc["id"])
            self.assertEqual(json.loads(rec["details_json"])["identity_review_url"], "https://events.avalara.com/summit")
            aud = db.execute("SELECT details FROM audit_events WHERE action = 'source_review_decision'").fetchone()
            self.assertEqual(json.loads(aud["details"])["action"], "created")
            staged = db.execute("SELECT result FROM source_run_rows WHERE run_id = ?", (run_id,)).fetchone()
            self.assertEqual(staged["result"], "review")

    def test_directory_merge_candidate_is_suggested_on_detail_page(self):
        run_id = self._seed_review_row(
            self.event_merge_id, "ABOTA", "web.cvent.com", "abota.org", "directory_merge_candidate",
        )
        admin = self._sign_in("admin")
        html = admin.get(f"/source-review/{run_id}/1").get_data(as_text=True)
        self.assertIn("abota.org", html)
        self.assertIn("American Board of Trial Advocates", html)
        self.assertIn("Needs double review - directory merge", html)

    def test_stage_cvent_recovery_dry_run_apply_no_pii_and_idempotent(self):
        import stage_cvent_recovery

        with closing(connect(self.database)) as db:
            summary = stage_cvent_recovery.stage_recovery(
                db, self.export, apply=False,
            )
            self.assertEqual(summary["staged_events"], 2)
            self.assertEqual(summary["excluded_suppressed"], 1)
            self.assertEqual(summary["excluded_platform"], 1)
            self.assertEqual(summary["excluded_unresolved"], 1)
            self.assertEqual(summary["skipped_existing_cvent"], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], 0)

        with closing(connect(self.database)) as db, db:
            applied = stage_cvent_recovery.stage_recovery(db, self.export, apply=True)
            self.assertEqual(applied["inserted_rows"], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 2)
            rows = db.execute("SELECT result, payload_json FROM source_run_rows ORDER BY row_number").fetchall()
            self.assertEqual([r["result"] for r in rows], ["review", "review"])
            for r in rows:
                self.assertNotIn("@", r["payload_json"])
                self.assertNotIn("Private Person", r["payload_json"])
                self.assertNotIn("555-0100", r["payload_json"])
            classes = {json.loads(r["payload_json"])["details"]["recovery_class"] for r in rows}
            self.assertEqual(classes, {"strong_non_platform", "directory_merge_candidate"})

        with closing(connect(self.database)) as db, db:
            replay = stage_cvent_recovery.stage_recovery(db, self.export, apply=True)
            self.assertEqual(replay["inserted_rows"], 0)
            self.assertEqual(replay["skipped_already_staged"], 2)


if __name__ == "__main__":
    unittest.main()
