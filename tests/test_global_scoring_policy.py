"""Global workspace scoring ON/OFF policy, transition, and invariant regressions."""

import json
import re
import shutil
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_core.account_merge import plan_merge
from crm_core.growth import (
    DEFAULT_RULES,
    GrowthConflict,
    GrowthRestricted,
    approve_enrichment_batch,
    change_qualification_rules,
    enrich_next,
    fit_satisfies,
    queue_eligible_auto_searches,
    queue_enrichment,
    queue_qualification_job,
    queue_website_crawl_job,
    retry_qualification_job,
    run_nightly_fit_recalculation,
    run_qualification_batch,
    run_website_crawl_batch,
    score_qualification,
    scoring_is_enabled,
    set_qualification_override,
)
from crm_store import connect
from account_merge_store import SqlAccountMergeStore
from growth_store import SqlGrowthStore, initialize as initialize_growth, recalculate_scored_accounts
from workflow_store import DEMO_PASSWORD, save_suppression_rule, timestamp


class GlobalScoringPolicyTest(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "instance"
        base.mkdir(parents=True, exist_ok=True)
        self.folder = base / f"global-scoring-{uuid4().hex[:10]}"
        self.folder.mkdir()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.database = self.folder / "test.sqlite3"
        self.now = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: self.now)

    def login(self, email):
        client = self.app.test_client()
        page = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)[1]
        res = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": token})
        self.assertEqual(res.status_code, 303)
        return client

    def post(self, client, url, data=None):
        with client.session_transaction() as session:
            csrf = session.get("csrf")
        if not csrf:
            page = client.get("/handoffs").get_data(as_text=True)
            match = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)
            csrf = match[1] if match else ""
        return client.post(url, data={"csrf_token": csrf, **(data or {})})

    def _set_scoring(self, enabled, *, auto_enabled=False):
        with closing(connect(self.database)) as conn, conn:
            store = SqlGrowthStore(conn)
            rules = store.rules()
            rules["scoring_enabled"] = bool(enabled)
            rules["auto_enabled"] = bool(auto_enabled)
            store.save_rules(rules)

    def _insert_account(self, conn, key, name, domain, *, source="cvent", stage=None, owner_id=None):
        acc_id = conn.execute(
            "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
            "VALUES (?, ?, ?, ?, 'Association')",
            (key, name, domain, domain),
        ).lastrowid
        if source:
            conn.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                "VALUES (?, ?, ?, 'fixture.json', ?, '{}', '{}')",
                (source, f"SRC-{key}", f"https://web.cvent.com/event/{key}", acc_id),
            )
        if stage or owner_id is not None:
            conn.execute(
                "INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, ?, 1, ?)",
                (acc_id, owner_id, stage or "discovered", timestamp(self.now) if owner_id else None),
            )
        return acc_id

    def _insert_score(self, conn, acc_id, score, *, override=None):
        conn.execute(
            "INSERT INTO qualifications(account_id, score, signals, breakdown_json, rules_version, observed_at, override) "
            "VALUES (?, ?, ?, ?, 1, ?, ?)",
            (
                acc_id,
                score,
                json.dumps([{"label": "Platform = Cvent confirmed", "points": score, "url": ""}]),
                json.dumps([{"label": "Platform = Cvent confirmed", "points": score, "url": ""}]),
                timestamp(self.now),
                override,
            ),
        )

    def test_default_off_admin_only_toggle_and_audit(self):
        self.assertIs(scoring_is_enabled(DEFAULT_RULES), False)
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertIs(scoring_is_enabled(SqlGrowthStore(conn).rules()), False)

        admin = self.login("admin@example.test")
        manager = self.login("manager@example.test")
        sdr = self.login("riya@example.test")
        ae = self.login("ae@example.test")
        for client in (manager, sdr, ae):
            self.assertEqual(self.post(client, "/operations/scoring-toggle", {"scoring_enabled": "1"}).status_code, 403)

        self.assertEqual(self.post(admin, "/operations/scoring-toggle", {"scoring_enabled": "1"}).status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertIs(scoring_is_enabled(SqlGrowthStore(conn).rules()), True)
            event = conn.execute(
                "SELECT action, details FROM audit_events WHERE action = 'qualification_settings' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(event)
            details = json.loads(event["details"])
            self.assertEqual(details["before"], {"scoring_enabled": False})
            self.assertEqual(details["after"], {"scoring_enabled": True})

        self.assertEqual(self.post(admin, "/operations/scoring-toggle", {"scoring_enabled": "0"}).status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertIs(scoring_is_enabled(SqlGrowthStore(conn).rules()), False)

    def test_off_pauses_auto_scoring_recalc_and_preserves_existing_scores(self):
        with closing(connect(self.database)) as conn, conn:
            admin_id = conn.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
            scored_id = self._insert_account(conn, "hist1", "Historical Scored Assoc", "hist-scored.example")
            unscored_id = self._insert_account(conn, "new1", "New Unscored Assoc", "new-unscored.example")
            self._insert_score(conn, scored_id, 65)
            store = SqlGrowthStore(conn)
            self.assertIsNone(score_qualification(store, {"id": unscored_id}, observed=self.now, config=store.rules()))
            self.assertEqual(recalculate_scored_accounts(conn, [scored_id], observed=self.now), 1)
            change_qualification_rules(
                store,
                {"id": admin_id, "role": "admin"},
                "conference, summit",
                "cvent.com=Cvent",
                "10",
                True,
                self.now,
                weights_input={**DEFAULT_RULES["scoring_weights"], "platform_cvent_confirmed": 50},
                qualified_at_input=45,
            )

        with closing(connect(self.database)) as conn:
            store = SqlGrowthStore(conn)
            self.assertIsNone(run_nightly_fit_recalculation(store, clock=lambda: self.now))
            self.assertEqual(store.qualification(scored_id)["score"], 65)
            self.assertIsNone(store.qualification(unscored_id))
            self.assertIsNone(store.work_state(unscored_id))

    def test_off_blocks_bulk_qualification_and_pauses_queued_job_on_toggle(self):
        with closing(connect(self.database)) as conn, conn:
            admin_id = conn.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
            disc_id = self._insert_account(conn, "bq1", "Bulk Discovered Assoc", "bulk-disc.example")
            store = SqlGrowthStore(conn)
            with self.assertRaises(GrowthConflict):
                queue_qualification_job(store, {"id": admin_id, "role": "admin", "timezone": "Asia/Kolkata"}, "all", self.now, (4, 9))

        # Queue while ON, switch OFF before worker runs -> pauses cleanly and frees active lock for crawl.
        self._set_scoring(True)
        with closing(connect(self.database)) as conn:
            store = SqlGrowthStore(conn)
            with store.atomic():
                job_id = queue_qualification_job(
                    store, {"id": admin_id, "role": "admin", "timezone": "Asia/Kolkata"}, "all", self.now, (4, 9),
                )
            self.assertIsNotNone(job_id)

        self._set_scoring(False)
        with closing(connect(self.database)) as conn:
            store = SqlGrowthStore(conn)
            run_qualification_batch(store, lambda acc, **kw: score_qualification(store, acc, **kw), clock=lambda: self.now, limit=10)
            job = conn.execute("SELECT state, processed, scored, qualified, error FROM qualification_jobs WHERE id = ?", (job_id,)).fetchone()
            self.assertEqual(job["state"], "failed")
            self.assertEqual(job["processed"], 0)
            self.assertEqual(job["scored"], 0)
            self.assertEqual(job["qualified"], 0)
            self.assertIn("Paused because workspace scoring was turned OFF", job["error"])
            self.assertIsNone(store.qualification(disc_id))
            self.assertIsNone(store.work_state(disc_id))

            # Retry is blocked while OFF, preserving history.
            with self.assertRaises(GrowthConflict):
                retry_qualification_job(store, {"id": admin_id, "role": "admin"}, job_id, self.now)

            # Active lock was freed so website crawl runs normally while scoring is OFF.
            with store.atomic():
                crawl_id = queue_website_crawl_job(
                    store, {"id": admin_id, "role": "admin", "timezone": "Asia/Kolkata"}, "all", self.now,
                )
            self.assertIsNotNone(crawl_id)
            run_website_crawl_batch(
                store,
                lambda targets, **kw: [{"account_id": t["account_id"], "status": "ok", "pages_fetched": 1, "signals": []} for t in targets],
                clock=lambda: self.now,
                limit=5,
            )
            self.assertIsNone(store.qualification(disc_id))
            self.assertEqual(conn.execute("SELECT state FROM qualification_jobs WHERE id = ?", (crawl_id,)).fetchone()[0], "done")

        # Switching back ON does not auto-launch mass scoring; explicit retry now succeeds.
        self._set_scoring(True)
        with closing(connect(self.database)) as conn:
            store = SqlGrowthStore(conn)
            self.assertIsNone(store.qualification(disc_id))
            with store.atomic():
                retry_qualification_job(store, {"id": admin_id, "role": "admin"}, job_id, self.now)
            run_qualification_batch(store, lambda acc, **kw: score_qualification(store, acc, **kw), clock=lambda: self.now, limit=10)
            self.assertEqual(conn.execute("SELECT state FROM qualification_jobs WHERE id = ?", (job_id,)).fetchone()[0], "done")
            self.assertIsNotNone(store.qualification(disc_id))
            self.assertIsNotNone(store.qualification(disc_id)["score"])

    def test_off_manual_override_does_not_force_scoring_and_survives_toggle_on(self):
        with closing(connect(self.database)) as conn, conn:
            mgr_id = conn.execute("SELECT id FROM users WHERE email='manager@example.test'").fetchone()[0]
            acc_id = self._insert_account(conn, "ovr1", "Override Unscored Assoc", "ovr-unscored.example")
            other_id = self._insert_account(conn, "ovr2", "Override Merge Peer", "ovr-merge.example")
            self._insert_score(conn, other_id, 65)
            store = SqlGrowthStore(conn)
            set_qualification_override(store, {"id": acc_id}, {"id": mgr_id, "role": "manager", "timezone": "Asia/Kolkata"}, "qualified", observed=self.now)

            qual = store.qualification(acc_id)
            self.assertIsNotNone(qual)
            self.assertIsNone(qual["score"])
            self.assertEqual(qual["override"], 1)
            self.assertEqual(store.work_state(acc_id)["stage"], "qualified")
            funnel = store.source_funnel()
            cvent_row = next(row for row in funnel if row["source_name"] == "cvent")
            # Only other_id has a non-NULL score.
            self.assertEqual(cvent_row["scored"], 1)
            # Appears in enrichment approvals without crashing.
            approval_ids = [row["account_id"] for row in store.enrichment_approval_candidates(store.rules())]
            self.assertIn(acc_id, approval_ids)

        # Account page and /operations render cleanly without "None points" or TypeError.
        admin = self.login("admin@example.test")
        ops_html = admin.get("/operations").get_data(as_text=True)
        self.assertIn("Override Unscored Assoc", ops_html)
        self.assertIn("Unscored", ops_html)
        self.assertIn("Bulk qualification is paused while workspace scoring is OFF", ops_html)
        acc_html = admin.get(f"/accounts/{acc_id}").get_data(as_text=True)
        self.assertIn("Manual override: Qualified", acc_html)
        self.assertIn("Scoring paused - no fit score calculated", acc_html)
        self.assertNotIn("None points", acc_html)

        # Clearing override while OFF returns account to discovered without scoring.
        with closing(connect(self.database)) as conn, conn:
            store = SqlGrowthStore(conn)
            set_qualification_override(store, {"id": acc_id}, {"id": mgr_id, "role": "manager", "timezone": "Asia/Kolkata"}, "auto", observed=self.now)
            self.assertIsNone(store.qualification(acc_id)["score"])
            self.assertIsNone(store.qualification(acc_id)["override"])
            self.assertEqual(store.work_state(acc_id)["stage"], "discovered")

            # Re-apply override, switch ON, and confirm override survives while merge works cleanly.
            set_qualification_override(store, {"id": acc_id}, {"id": mgr_id, "role": "manager", "timezone": "Asia/Kolkata"}, "qualified", observed=self.now)
            merge_plan = plan_merge(SqlAccountMergeStore(conn), [acc_id, other_id], observed=self.now)
            self.assertEqual(merge_plan["qualification"]["override"], 1)
            self.assertIsNone(merge_plan["qualification"]["score"])

    def test_manual_contact_search_approval_batch_and_paused_labels(self):
        with closing(connect(self.database)) as conn, conn:
            admin_id = conn.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
            mgr_id = conn.execute("SELECT id FROM users WHERE email='manager@example.test'").fetchone()[0]
            sdr_id = conn.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            unscored_id = self._insert_account(conn, "ms1", "SDR Unscored Assoc", "sdr-unscored.example", stage="assigned", owner_id=sdr_id)
            low_id = self._insert_account(conn, "ms2", "SDR LowScore Assoc", "sdr-low.example", stage="assigned", owner_id=sdr_id)
            self._insert_score(conn, low_id, 25)
            disq_id = self._insert_account(conn, "ms3", "SDR DisqOvr Assoc", "sdr-disq.example", stage="assigned", owner_id=sdr_id)
            self._insert_score(conn, disq_id, 80, override=0)
            supp_id = self._insert_account(conn, "ms4", "Suppressed Assoc", "supp-ms.example", stage="assigned", owner_id=sdr_id)
            save_suppression_rule(conn, "domain", "supp-ms.example", "customer", admin_id, self.now)

        # Scoring OFF: SDR UI and backend agree for unscored + low-score; override=0 and suppressed stay blocked.
        sdr = self.login("riya@example.test")
        for aid in (unscored_id, low_id):
            html = sdr.get(f"/accounts/{aid}").get_data(as_text=True)
            self.assertIn(f'action="/accounts/{aid}/enrich"', html)
        my_html = sdr.get("/my-accounts").get_data(as_text=True)
        self.assertIn("(paused)", my_html)
        low_html = sdr.get(f"/accounts/{low_id}").get_data(as_text=True)
        self.assertIn("(paused)", low_html)
        self.assertIn("Scoring paused", low_html)

        with closing(connect(self.database)) as conn, conn:
            store = SqlGrowthStore(conn)
            sdr_user = {"id": sdr_id, "role": "sdr", "timezone": "Asia/Kolkata"}
            mgr_user = {"id": mgr_id, "role": "manager", "timezone": "Asia/Kolkata"}
            self.assertTrue(queue_enrichment(store, {"id": unscored_id}, None, sdr_user, observed=self.now, manual_request=True))
            self.assertTrue(queue_enrichment(store, {"id": low_id}, None, sdr_user, observed=self.now, manual_request=True))
            with self.assertRaises(GrowthConflict):
                queue_enrichment(store, {"id": disq_id}, None, sdr_user, observed=self.now, manual_request=True)
            with self.assertRaises(GrowthConflict):
                queue_enrichment(store, {"id": supp_id}, None, sdr_user, observed=self.now, manual_request=True)

            # approve_enrichment_batch is null-safe on an unscored account (no TypeError).
            fresh_unscored = self._insert_account(conn, "ms5", "Mgr Approve Unscored", "mgr-unscored.example")
            res = approve_enrichment_batch(store, mgr_user, [fresh_unscored, disq_id, supp_id], observed=self.now)
            self.assertEqual(res["approved"], [fresh_unscored])
            skipped_map = dict(res["skipped"])
            self.assertIn("disqualified by a manual override", skipped_map[disq_id])
            self.assertIn("suppression", skipped_map[supp_id].lower())
            self.assertEqual(store.credit_usage(sdr_id, "2026-12-31"), 0)

        # Scoring ON: SDR is blocked on score=50 (40-59 band) with 403/GrowthRestricted and UI notice;
        # score=25 (< qualified_at) is blocked with GrowthConflict and hides button.
        self._set_scoring(True)
        with closing(connect(self.database)) as conn, conn:
            fresh_low = self._insert_account(conn, "ms6", "ON LowScore Assoc", "on-low.example", stage="assigned", owner_id=sdr_id)
            self._insert_score(conn, fresh_low, 25)
            fresh_mid = self._insert_account(conn, "ms7", "ON MidScore Assoc", "on-mid.example", stage="assigned", owner_id=sdr_id)
            self._insert_score(conn, fresh_mid, 50)
            store = SqlGrowthStore(conn)
            with self.assertRaises(GrowthRestricted):
                queue_enrichment(store, {"id": fresh_low}, None, {"id": sdr_id, "role": "sdr", "timezone": "Asia/Kolkata"}, observed=self.now, manual_request=True)
            with self.assertRaises(GrowthRestricted):
                queue_enrichment(store, {"id": fresh_mid}, None, {"id": sdr_id, "role": "sdr", "timezone": "Asia/Kolkata"}, observed=self.now, manual_request=True)
        low_on_html = sdr.get(f"/accounts/{fresh_low}").get_data(as_text=True)
        self.assertNotIn(f'action="/accounts/{fresh_low}/enrich"', low_on_html)
        mid_on_html = sdr.get(f"/accounts/{fresh_mid}").get_data(as_text=True)
        self.assertNotIn(f'action="/accounts/{fresh_mid}/enrich"', mid_on_html)
        self.assertIn("Contact search requires manager approval.", mid_on_html)

    def test_auto_enrichment_toggle_transition_and_manual_job_execution(self):
        self._set_scoring(True, auto_enabled=True)
        with closing(connect(self.database)) as conn, conn:
            sdr_id = conn.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            auto_acc = self._insert_account(conn, "ae1", "Auto Candidate Assoc", "auto-cand.example", stage="qualified")
            self._insert_score(conn, auto_acc, 75)
            manual_acc = self._insert_account(conn, "ae2", "Manual OFF Assoc", "manual-off.example", stage="assigned", owner_id=sdr_id)
            store = SqlGrowthStore(conn)
            queued = queue_eligible_auto_searches(store, observed=self.now)
            self.assertEqual(queued, [auto_acc])

        # Switch OFF before worker executes the auto job -> held/blocked with zero provider calls!
        self._set_scoring(False, auto_enabled=True)
        calls = []

        class OfflineDouble:
            requires_confirmation = False
            def __call__(self, job, *, idempotency_key):
                calls.append(job["account_id"])
                return {"candidates": [{"name": "Pat Lead", "title": "Executive Director"}]}

        with closing(connect(self.database)) as conn:
            store = SqlGrowthStore(conn)
            self.assertEqual(queue_eligible_auto_searches(store, observed=self.now), [])
            enrich_next(store, OfflineDouble(), clock=lambda: self.now)
            auto_job = conn.execute("SELECT state, error FROM credit_jobs WHERE account_id = ? AND auto = 1", (auto_acc,)).fetchone()
            self.assertEqual(auto_job["state"], "blocked")
            self.assertIn("paused while workspace scoring is OFF", auto_job["error"])
            self.assertEqual(calls, [])

            # Manual search queued while OFF runs cleanly and writes zero credit_ledger charge rows.
            with store.atomic():
                queue_enrichment(store, {"id": manual_acc}, None, {"id": sdr_id, "role": "sdr", "timezone": "Asia/Kolkata"}, observed=self.now, manual_request=True)
            enrich_next(store, OfflineDouble(), clock=lambda: self.now)
            self.assertEqual(calls, [manual_acc])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)

    def test_independent_invariants_suppression_quota_and_nullable_migration(self):
        legacy_db = self.folder / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_db)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE accounts(id INTEGER PRIMARY KEY, identity_key TEXT)")
            conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE people(id INTEGER PRIMARY KEY, account_id INTEGER, apollo_person_id TEXT)")
            conn.execute("CREATE TABLE account_work(account_id INTEGER PRIMARY KEY, stage TEXT)")
            conn.execute(
                "CREATE TABLE qualifications(account_id INTEGER PRIMARY KEY REFERENCES accounts(id), "
                "score INTEGER NOT NULL, signals TEXT NOT NULL, observed_at TEXT NOT NULL, "
                "override INTEGER CHECK (override IN (0, 1)))"
            )
            conn.execute("INSERT INTO accounts(id, identity_key) VALUES (1, 'leg1'), (2, 'leg2')")
            conn.execute("INSERT INTO qualifications(account_id, score, signals, observed_at, override) VALUES (1, 55, '[]', '2026-12-01', 1)")
            initialize_growth(conn)
            initialize_growth(conn)  # idempotent repeat
            score_col = next(r for r in conn.execute("PRAGMA table_info(qualifications)") if r[1] == "score")
            self.assertEqual(score_col[3], 0)  # nullable
            conn.execute("INSERT INTO qualifications(account_id, score, signals, observed_at, override) VALUES (2, NULL, '[]', '2026-12-31', 0)")
            self.assertEqual(conn.execute("SELECT score FROM qualifications WHERE account_id = 1").fetchone()[0], 55)
            self.assertIsNone(conn.execute("SELECT score FROM qualifications WHERE account_id = 2").fetchone()[0])

        # Suppression wins over override=1 even when scoring is OFF; daily quota 0 blocks SDR in OFF mode.
        with closing(connect(self.database)) as conn, conn:
            sdr_id = conn.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            conn.execute("UPDATE users SET daily_unlock_quota = 0 WHERE id = ?", (sdr_id,))
            acc_id = self._insert_account(conn, "inv1", "Quota Zero Assoc", "quota-zero.example", stage="assigned", owner_id=sdr_id)
            store = SqlGrowthStore(conn)
            self.assertFalse(fit_satisfies({"override": 1, "score": 95}, store.rules(), suppressed=True))
            with self.assertRaises(GrowthConflict) as ctx:
                queue_enrichment(store, {"id": acc_id}, None, {"id": sdr_id, "role": "sdr", "timezone": "Asia/Kolkata"}, observed=self.now, manual_request=True)
            self.assertIn("Daily credit quota reached", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
