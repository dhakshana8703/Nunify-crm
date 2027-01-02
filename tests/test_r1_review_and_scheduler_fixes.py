"""Focused tests for R1-04.4 linked editing, R1-07.4 shared queue, and R1-13 scheduler-collector wiring."""

import json
import re
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import create_app
from collector_store import SqlCollectorStore
from crm_core import source_runs
from crm_core.source_alerts import RecordingAlertSink
from crm_core.source_worker import process_next
from crm_store import connect
from source_run_store import SqlSourceRuns
from source_worker_store import SourceWorkerStore
from workflow_store import save_suppression_rule, timestamp


class _FakeCventCollector:
    def __init__(self, records):
        self.records = records
        self.calls = 0

    def run(self, source_config, cursor):
        self.calls += 1
        return {
            "records": self.records,
            "new_cursor": {"partition_key": "US", "last_page": 1},
            "all_partitions_complete": True,
            "stats": {"pages_fetched": len(self.records), "errors": 0},
        }


class R1ReviewAndSchedulerFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "fixes.sqlite3"
        self.app = create_app(self.db_path, demo=True)
        self.app.config["SECRET_KEY"] = "fixes-secret"
        self.now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        self.now_iso = timestamp(self.now)
        with closing(connect(self.db_path)) as db, db:
            self.admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            self.mgr_id = db.execute("SELECT id FROM users WHERE role='manager' ORDER BY id LIMIT 1").fetchone()[0]
            self.sdr_id = db.execute("SELECT id FROM users WHERE role='sdr' ORDER BY id LIMIT 1").fetchone()[0]
            self.acc_id = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, type_rule, type_confidence, type_review_status) "
                "VALUES ('fix-org', 'Alpha Assoc', 'alpha.org', 'alpha.org', 'Association', 'org_tld:association', 'low', 'pending')"
            ).lastrowid
            self.supp_id = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, type_rule, type_confidence, type_review_status) "
                "VALUES ('fix-supp', 'Blocked Org', 'blocked.org', 'blocked.org', 'Association', 'org_tld:association', 'low', 'pending')"
            ).lastrowid
            save_suppression_rule(db, "domain", "blocked.org", "competitor", self.admin_id, self.now, source="manual")

    def tearDown(self):
        self.tmp.cleanup()

    def _client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = user_id
        return client

    def _csrf(self, html):
        return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    def test_r104_inline_edit_linked_record_non_date_and_date_fields(self):
        sid = "77777777-7777-7777-7777-777777777777"
        payload = {
            "source_id": sid,
            "source_url": f"https://web.cvent.com/event/{sid}",
            "source_file": "cvent.json",
            "domain": "alpha.org",
            "details": {
                "event_name": "Alpha Summit Old",
                "organizer_company": "Alpha Assoc",
                "organizer_domain": "alpha.org",
                "city": "Old City",
                "state": "NY",
                "country": "United States",
                "venue_name": "Old Hall",
                "start_date": "2027-05-10",
                "start_date_iso": "2027-05-10",
                "end_date": "2027-05-12",
            },
            "raw": {"event_name": "Alpha Summit Old", "city": "Old City"},
        }
        with closing(connect(self.db_path)) as db, db:
            run_id = db.execute(
                "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at) VALUES ('cvent', 'cvent.json', 'manual', 'partial', ?)",
                (self.now_iso,),
            ).lastrowid
            db.execute(
                "INSERT INTO source_run_rows(run_id, row_number, payload_json, result, detail) VALUES (?, 1, ?, 'review', 'Confirmed link')",
                (run_id, json.dumps(payload)),
            )
            db.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json, first_seen_at, last_seen_at) "
                "VALUES ('cvent', ?, ?, 'cvent.json', ?, ?, ?, ?, ?)",
                (sid, payload["source_url"], self.acc_id, json.dumps(payload["details"]), json.dumps(payload["raw"]), self.now_iso, self.now_iso),
            )
            db.execute(
                "INSERT INTO source_review_decisions(decision_key, run_id, row_number, state, reason, evidence_url, account_id, actor_id, decided_at) "
                "VALUES (?, ?, 1, 'linked', 'Initial link', 'https://alpha.org', ?, ?, ?)",
                (f"cvent:{sid}", run_id, self.acc_id, self.admin_id, self.now_iso),
            )

        admin = self._client(self.admin_id)
        html = admin.get(f"/source-review/{run_id}/1").get_data(as_text=True)
        self.assertIn("Edit linked record fields (Admin only)", html)
        ver = re.search(r'name="version" value="([^"]+)"', html).group(1)
        csrf = self._csrf(html)

        # Reject Manager and SDR
        for uid in (self.mgr_id, self.sdr_id):
            c = self._client(uid)
            p_html = c.get("/", follow_redirects=True).get_data(as_text=True)
            t = re.search(r'name="csrf_token" value="([^"]+)"', p_html)
            resp = c.post(f"/source-review/{run_id}/1/edit-linked", data={
                "csrf_token": t.group(1) if t else csrf, "version": ver, "city": "Hack City", "reason": "No auth",
            })
            self.assertEqual(resp.status_code, 403)

        # Reject bad future date > 3 years
        bad = admin.post(f"/source-review/{run_id}/1/edit-linked", data={
            "csrf_token": csrf, "version": ver, "start_date": "2035-01-01", "reason": "Bad date test",
        })
        self.assertEqual(bad.status_code, 409)

        # Save valid non-date + date edits
        ok = admin.post(f"/source-review/{run_id}/1/edit-linked", data={
            "csrf_token": csrf, "version": ver,
            "event_name": "Alpha Summit Verified",
            "city": "Austin", "state": "TX", "venue_name": "Austin Center",
            "start_date": "2027-06-15", "end_date": "2027-06-17",
            "reason": "Corrected venue and dates from official page",
        })
        self.assertEqual(ok.status_code, 303)
        after = admin.get(f"/source-review/{run_id}/1").get_data(as_text=True)
        self.assertIn("Alpha Summit Verified", after)
        self.assertIn("Austin Center", after)

        with closing(connect(self.db_path)) as db:
            sr = db.execute("SELECT details_json, raw_json FROM source_records WHERE source='cvent' AND source_id=?", (sid,)).fetchone()
            details = json.loads(sr["details_json"])
            raw = json.loads(sr["raw_json"])
            self.assertEqual(details["event_name"], "Alpha Summit Verified")
            self.assertEqual(details["city"], "Austin")
            self.assertEqual(details["venue_name"], "Austin Center")
            self.assertEqual(details["start_date"], "2027-06-15")
            # Raw evidence preserved untouched
            self.assertEqual(raw["event_name"], "Alpha Summit Old")
            self.assertEqual(raw["city"], "Old City")
            aud = db.execute("SELECT details FROM audit_events WHERE action='source_review_decision' ORDER BY id DESC LIMIT 1").fetchone()
            aud_d = json.loads(aud["details"])
            self.assertEqual(aud_d["action"], "edited_linked")
            self.assertEqual(aud_d["changes"]["city"], {"before": "Old City", "after": "Austin"})

    def test_r107_shared_source_review_renders_and_confirms_inline(self):
        admin = self._client(self.admin_id)
        html = admin.get("/source-review").get_data(as_text=True)
        self.assertIn("Low-confidence account classifications (1)", html)
        self.assertIn("Alpha Assoc", html)
        self.assertNotIn("Blocked Org", html)
        resp = admin.post(f"/account-classification/{self.acc_id}/confirm", data={
            "csrf_token": self._csrf(html), "next": "source_review",
        })
        self.assertEqual(resp.status_code, 303)
        self.assertIn("/source-review#classification-review-heading", resp.location)
        after = admin.get("/source-review").get_data(as_text=True)
        self.assertIn("Low-confidence account classifications (0)", after)

    def test_r113_weekly_cvent_scheduler_invokes_collector_only_when_enabled(self):
        record = {
            "source_id": "88888888-8888-8888-8888-888888888888",
            "source_url": "https://sched-collector.org/event/88888888-8888-8888-8888-888888888888",
            "name": "Collector Weekly Org",
            "domain": "sched-collector.org",
            "event_name": "Collector Conf",
            "start_date": "2027-06-01",
        }
        with closing(connect(self.db_path)) as db, db:
            source_runs.save_schedule(
                SqlSourceRuns(db), "cvent", self.admin_id, self.now,
                cadence="weekly", days=0, zone="UTC", clock="09:00", day=0,
            )
            due_str = db.execute("SELECT next_run_at FROM ingest_sources WHERE slug='cvent'").fetchone()["next_run_at"]
            due_at = datetime.fromisoformat(due_str.replace("Z", "+00:00"))

        # Safe default: collector disabled -> collector.run() MUST NOT execute!
        disabled_fake = _FakeCventCollector([record])
        sink = RecordingAlertSink()
        with closing(connect(self.db_path)) as db:
            process_next(
                SourceWorkerStore(db), {}, lambda: due_at + timedelta(minutes=1),
                collectors={"cvent": disabled_fake}, collector_store=SqlCollectorStore(db), alert_port=sink,
            )
        self.assertEqual(disabled_fake.calls, 0)

        # Explicitly enabled: next weekly tick DOES invoke collector.run(), persists raw_pages & cursor, advances +7d!
        with closing(connect(self.db_path)) as db, db:
            SqlCollectorStore(db).set_enabled("cvent", True, self.now)
            db.execute("UPDATE ingest_sources SET next_run_at = ? WHERE slug = 'cvent'", (timestamp(due_at),))
            # Clear prior failed intake run from the disabled test tick
            db.execute("UPDATE source_runs SET state = 'failed' WHERE source_slug = 'cvent' AND state IN ('queued', 'running')")

        enabled_fake = _FakeCventCollector([record])
        with closing(connect(self.db_path)) as db:
            ran = process_next(
                SourceWorkerStore(db), {}, lambda: due_at + timedelta(minutes=1),
                collectors={"cvent": enabled_fake}, collector_store=SqlCollectorStore(db), alert_port=sink,
            )
            self.assertIsNotNone(ran)
            self.assertEqual(enabled_fake.calls, 1)
            run = db.execute("SELECT trigger, state, pages_fetched FROM source_runs WHERE id = ?", (ran,)).fetchone()
            self.assertEqual(run["trigger"], "scheduled")
            # Default D5 promotion_mode='preview' stages records for Admin review instead of auto-promoting.
            self.assertEqual(run["state"], "ready")
            self.assertEqual(run["pages_fetched"], 1)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM accounts WHERE root_domain='sched-collector.org'").fetchone()[0], 0,
            )
            page = db.execute("SELECT url FROM raw_pages WHERE run_id = ?", (ran,)).fetchone()
            self.assertIsNotNone(page)
            next_due = datetime.fromisoformat(
                db.execute("SELECT next_run_at FROM ingest_sources WHERE slug='cvent'").fetchone()["next_run_at"].replace("Z", "+00:00")
            )
            self.assertEqual(next_due - due_at, timedelta(days=7))


if __name__ == "__main__":
    unittest.main()
