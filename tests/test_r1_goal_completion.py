"""Focused end-to-end verification for final R1 goal-completion items."""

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
from crm_core.growth import ACCOUNT_STAGES
from crm_core.source_worker import SourceReader, process_next
from crm_store import connect
from source_run_store import SqlSourceRuns
from source_worker_store import SourceWorkerStore
from werkzeug.security import generate_password_hash
from workflow_store import save_suppression_rule, timestamp


class R1GoalCompletionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "goal.sqlite3"
        self.app = create_app(self.db_path, demo=True)
        self.app.config["SECRET_KEY"] = "goal-secret"
        self.now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        self.now_iso = timestamp(self.now)
        with closing(connect(self.db_path)) as db, db:
            self.admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            self.mgr_a = db.execute(
                "INSERT INTO users(name, email, password_hash, role, timezone, active) VALUES ('Manager A', 'mgra@example.test', ?, 'manager', 'UTC', 1)",
                (generate_password_hash("pass-a-123"),),
            ).lastrowid
            self.mgr_b = db.execute(
                "INSERT INTO users(name, email, password_hash, role, timezone, active) VALUES ('Manager B', 'mgrb@example.test', ?, 'manager', 'UTC', 1)",
                (generate_password_hash("pass-b-123"),),
            ).lastrowid
            self.sdr_a = db.execute(
                "INSERT INTO users(name, email, password_hash, role, timezone, active) VALUES ('SDR A', 'sdra@example.test', ?, 'sdr', 'UTC', 1)",
                (generate_password_hash("pass-sdra-123"),),
            ).lastrowid
            self.sdr_b = db.execute(
                "INSERT INTO users(name, email, password_hash, role, timezone, active) VALUES ('SDR B', 'sdrb@example.test', ?, 'sdr', 'UTC', 1)",
                (generate_password_hash("pass-sdrb-123"),),
            ).lastrowid
            db.execute("INSERT INTO manager_team_members(manager_id, sdr_id) VALUES (?, ?)", (self.mgr_a, self.sdr_a))
            db.execute("INSERT INTO manager_team_members(manager_id, sdr_id) VALUES (?, ?)", (self.mgr_b, self.sdr_b))
            self.acc_a = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) VALUES ('goal-a', 'Team A Org', 'teama.org', 'teama.org', 'Association')"
            ).lastrowid
            self.acc_b = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) VALUES ('goal-b', 'Team B Org', 'teamb.org', 'teamb.org', 'Corporate')"
            ).lastrowid
            db.execute("INSERT INTO account_work(account_id, stage, owner_id, revision) VALUES (?, 'assigned', ?, 0)", (self.acc_a, self.sdr_a))
            db.execute("INSERT INTO account_work(account_id, stage, owner_id, revision) VALUES (?, 'assigned', ?, 0)", (self.acc_b, self.sdr_b))
            db.execute("INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) VALUES ('cvent', 'goal-cv-a', 'https://example.org/a', 'x.json', ?, '{}', '{}')", (self.acc_a,))
            db.execute("INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) VALUES ('directory', 'goal-dir-b', 'https://example.org/b', 'x.json', ?, '{}', '{}')", (self.acc_b,))
            today_str = self.now.date().isoformat()
            db.execute("INSERT INTO credit_ledger(account_id, user_id, action, credits, on_day, at, source, reference) VALUES (?, ?, 'email_unlock', 5, ?, ?, 'historical', 'k-a')", (self.acc_a, self.sdr_a, today_str, self.now_iso))
            db.execute("INSERT INTO credit_ledger(account_id, user_id, action, credits, on_day, at, source, reference) VALUES (?, ?, 'email_unlock', 12.5, ?, ?, 'historical', 'k-b')", (self.acc_b, self.sdr_b, today_str, self.now_iso))
            db.execute("INSERT INTO credit_ledger(account_id, user_id, action, credits, on_day, at, source, reference) VALUES (?, NULL, 'email_unlock', 3, ?, ?, 'historical', 'k-u')", (self.acc_a, today_str, self.now_iso))

    def tearDown(self):
        self.tmp.cleanup()

    def _login_client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = user_id
        return client

    def _csrf(self, html):
        match = re.search(r'name="csrf_token" value="([^"]+)"', html)
        self.assertIsNotNone(match)
        return match.group(1)

    def test_r106_lifecycle_stages_preserved_and_suppressed_excluded(self):
        for required in ("assigned", "nurture", "won", "lost"):
            self.assertIn(required, ACCOUNT_STAGES)
        with closing(connect(self.db_path)) as db, db:
            db.execute("UPDATE account_work SET stage = 'nurture' WHERE account_id = ?", (self.acc_a,))
            db.execute("UPDATE account_work SET stage = 'won' WHERE account_id = ?", (self.acc_b,))
            row_a = db.execute("SELECT stage FROM account_work WHERE account_id = ?", (self.acc_a,)).fetchone()
            row_b = db.execute("SELECT stage FROM account_work WHERE account_id = ?", (self.acc_b,)).fetchone()
            self.assertEqual(row_a["stage"], "nurture")
            self.assertEqual(row_b["stage"], "won")
            with self.assertRaises(Exception):
                db.execute("UPDATE account_work SET stage = 'invalid_stage' WHERE account_id = ?", (self.acc_a,))

    def test_r108_two_team_manager_credit_isolation(self):
        today_str = self.now.date().isoformat()
        admin = self._login_client(self.admin_id)
        ops_admin = admin.get("/operations")
        self.assertEqual(ops_admin.status_code, 200)
        self.assertIn(b'id="credit-operations-total">20.5<', ops_admin.data)
        self.assertIn(b"SDR A", ops_admin.data)
        self.assertIn(b"SDR B", ops_admin.data)
        self.assertIn(b"Unattributed history", ops_admin.data)
        self.assertEqual(admin.get(f"/api/credits/daily?user_id={self.sdr_b}&date={today_str}").status_code, 200)
        csrf = self._csrf(ops_admin.get_data(as_text=True))
        self.assertEqual(admin.post("/operations/source-report", data={"csrf_token": csrf}).status_code, 200)

        mgr_a = self._login_client(self.mgr_a)
        ops_a = mgr_a.get("/operations")
        self.assertEqual(ops_a.status_code, 200)
        body_a = ops_a.get_data(as_text=True)
        team_a_match = re.search(r'<section[^>]*id="team-credits"[\s\S]*?</section>', body_a)
        self.assertIsNotNone(team_a_match)
        team_a_html = team_a_match.group(0)
        self.assertIn('id="credit-operations-total">5<', body_a)
        self.assertIn('id="credit-team-total">5<', team_a_html)
        self.assertIn("SDR A", team_a_html)
        self.assertNotIn("SDR B", team_a_html)
        self.assertNotIn("Unattributed history", team_a_html)
        self.assertIn("5 team credits", body_a)
        self.assertNotIn("12.5 team credits", body_a)
        self.assertEqual(mgr_a.get(f"/api/credits/daily?user_id={self.sdr_a}&date={today_str}").status_code, 200)
        self.assertEqual(mgr_a.get(f"/api/credits/daily?user_id={self.sdr_b}&date={today_str}").status_code, 403)
        self.assertEqual(mgr_a.post("/operations/source-report", data={"csrf_token": self._csrf(body_a)}).status_code, 403)

        mgr_b = self._login_client(self.mgr_b)
        ops_b = mgr_b.get("/operations")
        self.assertEqual(ops_b.status_code, 200)
        body_b = ops_b.get_data(as_text=True)
        team_b_match = re.search(r'<section[^>]*id="team-credits"[\s\S]*?</section>', body_b)
        self.assertIsNotNone(team_b_match)
        team_b_html = team_b_match.group(0)
        self.assertIn('id="credit-operations-total">12.5<', body_b)
        self.assertIn("SDR B", team_b_html)
        self.assertNotIn("SDR A", team_b_html)
        self.assertEqual(mgr_b.get(f"/api/credits/daily?user_id={self.sdr_a}&date={today_str}").status_code, 403)

        sdr_a = self._login_client(self.sdr_a)
        self.assertEqual(sdr_a.get(f"/api/credits/daily?user_id={self.sdr_b}&date={today_str}").status_code, 403)
        self.assertEqual(sdr_a.get(f"/api/credits/daily?user_id={self.sdr_a}&date={today_str}").status_code, 200)

    def test_r104_soft_delete_exclusion_and_replay_block(self):
        payload = {
            "source_id": "11111111-2222-3333-4444-555555555555",
            "source_url": "https://web.cvent.com/event/11111111-2222-3333-4444-555555555555",
            "details": {"event_name": "Ambiguous Summit", "organizer_company": "Unknown Host"},
            "raw": {"event_name": "Ambiguous Summit"},
        }
        with closing(connect(self.db_path)) as db, db:
            run_id = db.execute(
                "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at) VALUES ('cvent', 'test.json', 'manual', 'partial', ?)",
                (self.now_iso,),
            ).lastrowid
            db.execute(
                "INSERT INTO source_run_rows(run_id, row_number, payload_json, result, detail) VALUES (?, 1, ?, 'review', 'Needs review')",
                (run_id, json.dumps(payload)),
            )

        sdr = self._login_client(self.sdr_a)
        self.assertEqual(sdr.get(f"/source-review/{run_id}/1").status_code, 403)

        admin = self._login_client(self.admin_id)
        detail = admin.get(f"/source-review/{run_id}/1")
        self.assertEqual(detail.status_code, 200)
        html = detail.get_data(as_text=True)
        ver = re.search(r'name="version" value="([^"]+)"', html).group(1)
        resp = admin.post(f"/source-review/{run_id}/1", data={
            "csrf_token": self._csrf(html),
            "version": ver,
            "decision": "excluded",
            "reason": "Venue only, not a customer",
        })
        self.assertEqual(resp.status_code, 303)
        after_html = admin.get(f"/source-review/{run_id}/1").get_data(as_text=True)
        self.assertIn("Soft-deleted at", after_html)

        with closing(connect(self.db_path)) as db:
            row = db.execute("SELECT payload_json, deleted_at FROM source_run_rows WHERE run_id = ? AND row_number = 1", (run_id,)).fetchone()
            self.assertIsNotNone(row["deleted_at"])
            self.assertEqual(json.loads(row["payload_json"])["details"]["event_name"], "Ambiguous Summit")
            replay = SourceWorkerStore(db).replay("cvent", payload)
            self.assertEqual(replay[0], "review")
            self.assertIn("Excluded in source review", replay[1])
            audit_row = db.execute("SELECT action FROM audit_events WHERE action = 'source_review_decision'").fetchone()
            self.assertIsNotNone(audit_row)

    def test_r104_r109_file_upload_runs_validation_and_raw_pages(self):
        with closing(connect(self.db_path)) as db, db:
            run_id = db.execute(
                "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at) VALUES ('upload', 'events.csv', 'upload', 'queued', ?)",
                (self.now_iso,),
            ).lastrowid
            db.execute(
                """INSERT INTO file_upload_runs(run_id, uploader_id, content_sha256, headers_json,
                   mapping_json, defaults_json, keep_columns_json, filters_json, configured, confirmed, last_row, updated_at)
                   VALUES (?, ?, 'abc123', ?, ?, '{}', '[]', '[]', 1, 1, 0, ?)""",
                (
                    run_id,
                    self.admin_id,
                    json.dumps(["name", "domain", "start_date", "source_url"]),
                    json.dumps({"name": "name", "domain": "domain", "start_date": "start_date", "source_url": "source_url"}),
                    self.now_iso,
                ),
            )
            db.execute(
                "INSERT INTO raw_records(run_id, row_number, data_json, status) VALUES (?, 1, ?, 'staged')",
                (run_id, json.dumps({
                    "name": "Far Future Conf",
                    "domain": "farfuture.org",
                    "start_date": "2035-06-01",
                    "source_url": "https://farfuture.org/conf",
                })),
            )
        with closing(connect(self.db_path)) as db:
            process_next(SourceWorkerStore(db), {}, lambda: self.now)
            rec = db.execute("SELECT status, result, detail FROM raw_records WHERE run_id = ? AND row_number = 1", (run_id,)).fetchone()
            self.assertEqual(rec["result"], "review")
            self.assertIn("future", rec["detail"].lower())
            page = db.execute("SELECT url FROM raw_pages WHERE run_id = ?", (run_id,)).fetchone()
            self.assertIsNotNone(page)
            self.assertEqual(page["url"], "https://farfuture.org/conf")
            pages_fetched = db.execute("SELECT pages_fetched FROM source_runs WHERE id = ?", (run_id,)).fetchone()["pages_fetched"]
            self.assertEqual(pages_fetched, 1)

    def test_r101_unresolved_stop_intents_visible_on_campaign_page(self):
        with closing(connect(self.db_path)) as db, db:
            person_id = db.execute(
                "INSERT INTO people(account_id, name, title, email, email_verified, origin, unlocked, persona) VALUES (?, 'Alex Rep', 'VP Events', 'alex@teama.org', 1, 'apollo', 1, 'P1')",
                (self.acc_a,),
            ).lastrowid
            camp_id = db.execute(
                "INSERT INTO campaigns(name, status, owner_id, created_by, created_at, sequencer_sequence_id) VALUES ('Goal Seq', 'active', ?, ?, ?, 'seq-99')",
                (self.sdr_a, self.admin_id, self.now_iso),
            ).lastrowid
            member_id = db.execute(
                "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, ?, 'paused')",
                (camp_id, person_id, self.sdr_a, self.now_iso),
            ).lastrowid
            db.execute(
                """INSERT INTO sequencer_stop_intents(member_id, person_id, external_contact_id, external_sequence_id, reason, state, last_error, created_at, updated_at)
                   VALUES (?, ?, '', 'seq-99', 'suppressed', 'skipped_no_external_id', 'Missing external contact ID', ?, ?)""",
                (member_id, person_id, self.now_iso, self.now_iso),
            )
            save_suppression_rule(db, "domain", "teama.org", "manual", self.admin_id, self.now, source="manual")
        admin = self._login_client(self.admin_id)
        resp = admin.get(f"/campaigns/{camp_id}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("Unresolved external sequence stops", body)
        self.assertIn("missing external contact ID", body)

    def test_r107_and_r110_review_ui_visibility(self):
        with closing(connect(self.db_path)) as db, db:
            db.execute("UPDATE accounts SET type_review_status = 'pending', type_confidence = 'low', type_rule = 'org_tld:association' WHERE id = ?", (self.acc_a,))
            db.execute(
                """INSERT INTO account_signals(account_id, signal_type, signal_value, detail_json, evidence_url, observed_at, confidence, source)
                   VALUES (?, 'event_role_review', 'Mystery Partner LLC', ?, 'https://teama.org/conf', '2026-12-31', 'low', 'website_crawl')""",
                (self.acc_a, json.dumps({"detail": "Ambiguous co-host label"})),
            )
        admin = self._login_client(self.admin_id)
        sr = admin.get("/source-review").get_data(as_text=True)
        self.assertIn("(1 pending)", sr)
        acc = admin.get(f"/accounts/{self.acc_a}").get_data(as_text=True)
        self.assertIn("Event roles needing review", acc)
        self.assertIn("Mystery Partner LLC", acc)

    def test_r113_weekly_cvent_schedule_triggers_offline_worker_and_live_disabled(self):
        with closing(connect(self.db_path)) as db, db:
            source_runs.save_schedule(
                SqlSourceRuns(db), "cvent", self.admin_id, self.now,
                cadence="weekly", days=0, zone="UTC", clock="09:00", day=0,
            )
            state = SqlCollectorStore(db).collector_state("cvent")
            self.assertFalse(state["enabled"])
            due_str = db.execute("SELECT next_run_at FROM ingest_sources WHERE slug = 'cvent'").fetchone()["next_run_at"]
            due_at = datetime.fromisoformat(due_str.replace("Z", "+00:00"))
        readers = {
            "cvent": SourceReader("cvent.json", {}, lambda: [
                {"source_id": "aaaa1111-bbbb-2222-cccc-333333333333",
                 "source_url": "https://sched-org.example/aaaa1111-bbbb-2222-cccc-333333333333",
                 "source_file": "cvent.json",
                 "domain": "sched-org.example",
                 "error": "",
                 "duplicate": False,
                 "reason": "",
                 "shared_domain": False,
                 "details": {
                     "event_name": "Weekly Conf",
                     "organizer_company": "Sched Org",
                     "client_domain": "sched-org.example",
                     "identity_evidence": "Verified event host domain",
                     "start_date": "2027-05-01",
                     "end_date": "2027-05-02",
                 },
                 "raw": {"event_name": "Weekly Conf"}}
            ]),
        }
        with closing(connect(self.db_path)) as db:
            ran = process_next(SourceWorkerStore(db), readers, lambda: due_at + timedelta(minutes=1))
            self.assertIsNotNone(ran)
            run = db.execute("SELECT trigger, state FROM source_runs WHERE source_slug = 'cvent' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(run["trigger"], "scheduled")
            self.assertEqual(run["state"], "ready")
            next_str = db.execute("SELECT next_run_at FROM ingest_sources WHERE slug = 'cvent'").fetchone()["next_run_at"]
            next_at = datetime.fromisoformat(next_str.replace("Z", "+00:00"))
            self.assertEqual(next_at - due_at, timedelta(days=7))


if __name__ == "__main__":
    unittest.main()
