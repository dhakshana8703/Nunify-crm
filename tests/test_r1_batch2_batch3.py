"""End-to-end integration tests for Batch 2 (R1-13 collector) and Batch 3 (R1-01/08/G safety & stops)."""

import re
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from apollo_provider import ApolloResponseError
from app import create_app
from collector_store import SqlCollectorStore
from crm_core.collector_runner import run_collector_cycle
from crm_core.growth import enrich_next
from crm_core.sequencer_stops import process_stop_intents
from crm_core.source_alerts import RecordingAlertSink
from crm_store import connect
from growth_store import SqlGrowthStore
from hubspot_sync_store import SqlHubSpotSyncStore
from sequencer_store import SqlStopIntentStore
from workflow_store import save_suppression_rule, timestamp, utcnow


class _FakeCollector:
    def __init__(self, records, *, new_cursor=None, all_complete=True):
        self.records = records
        self.new_cursor = new_cursor or {"partition_key": "US", "last_page": 2}
        self.all_complete = all_complete
        self.seen_cursors = []

    def run(self, source_config, cursor):
        self.seen_cursors.append(dict(cursor))
        return {
            "records": self.records,
            "new_cursor": self.new_cursor,
            "all_partitions_complete": self.all_complete,
            "stats": {"pages_fetched": 1 if self.records else 0, "errors": 0},
        }


class _FakeSequencerAdapter:
    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.stopped = []

    def stop_contact(self, *, external_contact_id, external_sequence_id, reason):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("temporary sequencer timeout")
        self.stopped.append((external_contact_id, external_sequence_id, reason))


class R1Batch2And3IntegrationsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "b23.sqlite3"
        self.app = create_app(self.db_path, demo=True)
        self.app.config["SECRET_KEY"] = "b23-secret"
        self.now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        self.today = self.now.date()
        self.now_iso = timestamp(self.now)
        with closing(connect(self.db_path)) as db, db:
            self.admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            self.riya_id = db.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            self.a_owned = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('b23-owned', 'Owned Assoc', 'owned-assoc.org', 'owned-assoc.org', 'Association')"
            ).lastrowid
            db.execute("INSERT INTO account_work(account_id, stage, owner_id, revision) VALUES (?, 'qualified', ?, 0)", (self.a_owned, self.riya_id))
            db.execute("INSERT INTO qualifications(account_id, score, signals, observed_at, override, breakdown_json, rules_version) VALUES (?, 80, '[]', ?, 1, '[]', 1)", (self.a_owned, self.now_iso))
            self.p_owned = db.execute(
                "INSERT INTO people(account_id, name, title, email, email_verified, origin, unlocked, persona, apollo_person_id) "
                "VALUES (?, 'Sam Leader', 'Executive Director', 'sam@owned-assoc.org', 1, 'apollo', 1, 'P1', 'ap-sam')",
                (self.a_owned,),
            ).lastrowid
            self.camp_id = db.execute(
                "INSERT INTO campaigns(name, status, owner_id, created_by, created_at, sequencer_sequence_id) "
                "VALUES ('B3 Active Seq', 'active', ?, ?, ?, 'seq-123')",
                (self.riya_id, self.admin_id, self.now_iso),
            ).lastrowid
            self.member_id = db.execute(
                "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, ?, 'active')",
                (self.camp_id, self.p_owned, self.riya_id, self.now_iso),
            ).lastrowid
            SqlCollectorStore(db).set_enabled("directory", True, self.now)

    def tearDown(self):
        self.tmp.cleanup()

    def _new_run(self, db, slug="directory"):
        with db:
            return db.execute(
                "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at) VALUES (?, 'fixture', 'scheduled', 'running', ?)",
                (slug, self.now_iso),
            ).lastrowid

    def _login(self, client, email, next_page="/sources"):
        html = client.get("/login").get_data(as_text=True)
        tok = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)
        client.post("/login", data={"email": email, "password": "nunify-demo", "csrf_token": tok})
        page = client.get(next_page).get_data(as_text=True)
        m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page)
        return m.group(1) if m else tok

    def test_r113_collector_incremental_delta_gone_alerts_and_event_tasks(self):
        sink = RecordingAlertSink()
        ev_date = (self.today + timedelta(days=180)).isoformat()  # ~6 months -> inside 4-9m window
        rec_a = {
            "source_id": "L-1", "name": "Owned Assoc", "domain": "owned-assoc.org",
            "source_url": "https://dir.example/1", "collection_region": "US",
            "type": "National", "category": "professional", "member_count": "5000",
            "event_name": "Owned Annual Expo", "start_date": ev_date, "last_updated": "2026-12-30",
        }
        rec_b = {
            "source_id": "L-2", "name": "Vanishing Org", "domain": "vanishing.org",
            "source_url": "https://dir.example/2", "collection_region": "US",
            "type": "National", "category": "professional", "member_count": "5000",
        }
        with closing(connect(self.db_path)) as db:
            store = SqlCollectorStore(db)
            # Run 1 (explicit automatic mode): both listings new + creates 1 event task in 4-9m window
            r1 = self._new_run(db)
            with db:
                out1 = run_collector_cycle(
                    store, _FakeCollector([rec_a, rec_b]), source_slug="directory", run_id=r1,
                    source_config={}, observed_at=self.now, today=self.today, mode="incremental",
                    promotion_mode="automatic", alert_port=sink,
                )
            self.assertEqual(out1["counts"]["new"], 2)
            self.assertEqual(out1["counts"]["tasks_created"], 1)
            self.assertEqual(store.collector_state("directory")["cursor"]["last_page"], 2)

            # Default D5 preview-first mode stages new listings without creating accounts or event tasks
            rp = self._new_run(db)
            preview_rec = {
                "source_id": "L-PREV", "name": "Preview Assoc", "domain": "preview-d5.org",
                "source_url": "https://dir.example/preview", "collection_region": "US",
                "type": "National", "category": "professional", "member_count": "5000",
                "event_name": "Preview Expo", "start_date": ev_date, "last_updated": "2026-12-31",
            }
            with db:
                outp = run_collector_cycle(
                    store, _FakeCollector([preview_rec]), source_slug="directory", run_id=rp,
                    source_config={}, observed_at=self.now, today=self.today, mode="incremental", alert_port=sink,
                )
            self.assertEqual(outp["state"], "ready")
            self.assertEqual(outp["counts"]["staged"], 1)
            self.assertEqual(outp["counts"]["tasks_created"], 0)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM accounts WHERE root_domain='preview-d5.org'").fetchone()[0], 0,
            )

            # Run 2: same listing unchanged -> zero duplicate task
            r2 = self._new_run(db)
            with db:
                out2 = run_collector_cycle(
                    store, _FakeCollector([rec_a, rec_b]), source_slug="directory", run_id=r2,
                    source_config={}, observed_at=self.now, today=self.today, mode="incremental",
                    promotion_mode="automatic", alert_port=sink,
                )
            self.assertEqual(out2["counts"]["unchanged"], 2)
            self.assertEqual(out2["counts"]["tasks_created"], 0)

            # 3 consecutive completed FULL refreshes missing L-2 -> status='gone' (account NOT deleted!)
            for _ in range(3):
                rf = self._new_run(db)
                with db:
                    outf = run_collector_cycle(
                        store, _FakeCollector([rec_a], all_complete=True), source_slug="directory", run_id=rf,
                        source_config={}, observed_at=self.now, today=self.today, mode="full",
                        promotion_mode="automatic", alert_port=sink,
                    )
            self.assertEqual(store.listing_states("directory")["L-2"]["status"], "gone")
            self.assertEqual(store.listing_states("directory")["L-2"]["missing_runs"], 3)
            self.assertEqual(db.execute("SELECT deleted_at FROM accounts WHERE root_domain='vanishing.org'").fetchone()[0], None)

            # Zero-records run emits health event + dispatches offline Admin email alert
            rz = self._new_run(db)
            with db:
                outz = run_collector_cycle(
                    store, _FakeCollector([]), source_slug="directory", run_id=rz,
                    source_config={}, observed_at=self.now, today=self.today, mode="incremental", alert_port=sink,
                )
            self.assertTrue(outz["zero_records"])
            self.assertTrue(any(m["kind"] == "zero_records" for m in sink.messages))

            # Low-yield (<30% of last 5 runs) alert check
            for i in range(5):
                rb = self._new_run(db)
                big = [dict(rec_a, source_id=f"B-{i}-{j}", domain=f"b{j}.example", source_url=f"https://dir.example/b{i}-{j}") for j in range(10)]
                with db:
                    run_collector_cycle(
                        store, _FakeCollector(big), source_slug="directory", run_id=rb,
                        source_config={}, observed_at=self.now, today=self.today, mode="incremental", alert_port=sink,
                    )
            rlow = self._new_run(db)
            with db:
                run_collector_cycle(
                    store, _FakeCollector([rec_a]), source_slug="directory", run_id=rlow,
                    source_config={}, observed_at=self.now, today=self.today, mode="incremental", alert_port=sink,
                )
            self.assertTrue(any(m["kind"] == "low_yield" for m in sink.messages))

    def test_r113_sources_enabled_stop_and_resume_rbac(self):
        with closing(connect(self.db_path)) as db:
            rid = self._new_run(db, "cvent")
        with self.app.test_client() as client:
            tok = self._login(client, "admin@example.test", "/sources")
            self.assertEqual(client.post("/sources/cvent/enabled", data={"csrf_token": tok, "enabled": "0"}).status_code, 303)
            with closing(connect(self.db_path)) as db:
                self.assertFalse(SqlCollectorStore(db).collector_state("cvent")["enabled"])
            self.assertEqual(client.post("/sources/cvent/stop", data={"csrf_token": tok}).status_code, 303)
            self.assertEqual(client.post(f"/sources/cvent/resume/{rid}", data={"csrf_token": tok}).status_code, 303)
            with closing(connect(self.db_path)) as db:
                self.assertEqual(db.execute("SELECT state FROM source_runs WHERE id=?", (rid,)).fetchone()[0], "queued")
        with self.app.test_client() as mgr:
            mtok = self._login(mgr, "manager@example.test", "/assignment")
            self.assertEqual(mgr.post("/sources/cvent/enabled", data={"csrf_token": mtok, "enabled": "1"}).status_code, 403)
            self.assertEqual(mgr.post(f"/sources/cvent/resume/{rid}", data={"csrf_token": mtok}).status_code, 403)

    def test_workstream_g_suppression_enqueues_durable_stop_intent_and_drains_safely(self):
        with closing(connect(self.db_path)) as db, db:
            save_suppression_rule(db, "domain", "owned-assoc.org", "customer", self.admin_id, self.now, source="manual")
            member = db.execute("SELECT status FROM campaign_members WHERE id=?", (self.member_id,)).fetchone()
            intent = db.execute("SELECT * FROM sequencer_stop_intents WHERE member_id=?", (self.member_id,)).fetchone()
        self.assertEqual(member["status"], "paused")
        self.assertIsNotNone(intent)
        self.assertEqual((intent["state"], intent["external_sequence_id"]), ("pending", "seq-123"))

        # Missing external_contact_id -> safely skipped_no_external_id (never guesses!)
        with closing(connect(self.db_path)) as db, db:
            res_skip = process_stop_intents(SqlStopIntentStore(db), _FakeSequencerAdapter(), clock=lambda: self.now)
            st = db.execute("SELECT state FROM sequencer_stop_intents WHERE id=?", (intent["id"],)).fetchone()[0]
        self.assertEqual(res_skip["skipped"], 1)
        self.assertEqual(st, "skipped_no_external_id")

        # Supply verified external_contact_id, test retry x2 then sent on attempt 3
        adapter = _FakeSequencerAdapter(fail_times=2)
        with closing(connect(self.db_path)) as db, db:
            db.execute("UPDATE sequencer_stop_intents SET state='pending', attempts=0, external_contact_id='ext-c-99' WHERE id=?", (intent["id"],))
            self.assertEqual(process_stop_intents(SqlStopIntentStore(db), adapter, clock=lambda: self.now)["retried"], 1)
            self.assertEqual(process_stop_intents(SqlStopIntentStore(db), adapter, clock=lambda: self.now)["retried"], 1)
            self.assertEqual(process_stop_intents(SqlStopIntentStore(db), adapter, clock=lambda: self.now)["sent"], 1)
        self.assertEqual(adapter.stopped, [("ext-c-99", "seq-123", "suppressed")])

    def test_r101_independent_manual_and_hubspot_suppression_both_orders(self):
        with closing(connect(self.db_path)) as db, db:
            hs = SqlHubSpotSyncStore(db)
            m_id = save_suppression_rule(db, "domain", "dual-order.example", "manual", self.admin_id, self.now, source="manual")
            self.assertEqual(hs.upsert_hubspot_rule("dual-order.example", "customer", self.now), "added")
            hs_rules = [r for r in hs.active_hubspot_rules() if r["value"] == "dual-order.example"]
            self.assertEqual(len(hs_rules), 1)
            # Remove HubSpot rule -> manual remains active!
            self.assertTrue(hs.remove_hubspot_rule(hs_rules[0]["id"], self.now))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM suppression WHERE id=? AND removed_at IS NULL", (m_id,)).fetchone()[0], 1)

            # Reverse order: HubSpot first, then manual; remove manual -> HubSpot remains active!
            hs.upsert_hubspot_rule("reverse-order.example", "open_deal", self.now)
            m2 = save_suppression_rule(db, "domain", "reverse-order.example", "opt_out", self.admin_id, self.now, source="manual")
            db.execute("UPDATE suppression SET removed_at=? WHERE id=?", (self.now_iso, m2))
            self.assertTrue(any(r["value"] == "reverse-order.example" for r in hs.active_hubspot_rules()))

    def test_r108_uncertain_paid_response_holds_for_reconciliation_without_double_spend(self):
        calls = []

        class _TimeoutProvider:
            requires_confirmation = True

            def __call__(self, job, *, idempotency_key):
                calls.append(idempotency_key)
                raise ApolloResponseError("Lost confirmation after network timeout.")

        with closing(connect(self.db_path)) as db, db:
            p2 = db.execute(
                "INSERT INTO people(account_id, name, title, origin, unlocked, persona, apollo_person_id) "
                "VALUES (?, 'Pay Candidate', 'CMO', 'apollo', 0, 'P1', 'ap-pay-1')",
                (self.a_owned,),
            ).lastrowid
            jid = db.execute(
                "INSERT INTO credit_jobs(account_id, person_id, actor_id, action, state, on_day, budget_day, request_key, created_at) "
                "VALUES (?, ?, ?, 'email_unlock', 'queued', '2026-12-31', '2026-12-31', 'req-uncertain-1', ?)",
                (self.a_owned, p2, self.riya_id, self.now_iso),
            ).lastrowid
        with closing(connect(self.db_path)) as db:
            enrich_next(SqlGrowthStore(db), _TimeoutProvider(), clock=utcnow, job_id=jid)
            row = db.execute("SELECT state, reconciliation_required FROM credit_jobs WHERE id=?", (jid,)).fetchone()
            # Re-running enrich_next MUST NOT send a second provider call!
            enrich_next(SqlGrowthStore(db), _TimeoutProvider(), clock=utcnow, job_id=jid)
            charges = db.execute("SELECT COUNT(*) FROM credit_ledger WHERE job_id=?", (jid,)).fetchone()[0]
        self.assertEqual((row["state"], row["reconciliation_required"]), ("failed", 1))
        self.assertEqual(len(calls), 1)
        self.assertEqual(charges, 0)
