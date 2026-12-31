"""Focused R4-05 Apollo credit-gated auto-enrichment, approval, persona, and safety tests."""

import json
import re
import shutil
import unittest
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import worker
from app import create_app
from crm_core.growth import (
    APOLLO_EMPTY_SEARCH,
    DEFAULT_RULES,
    classify_candidate_persona,
    enrich_next,
    ordered_persona_titles,
    queue_eligible_auto_searches,
)
from crm_store import connect
from growth_store import SqlGrowthStore
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import DEMO_PASSWORD, save_suppression_rule, timestamp, transaction


class FakeApolloProvider:
    requires_confirmation = True

    def __init__(self, handler=None):
        self.calls = []
        self._handler = handler

    def __call__(self, job, *, idempotency_key):
        self.calls.append((dict(job), idempotency_key))
        if self._handler is not None:
            return self._handler(job, idempotency_key=idempotency_key)
        if job["action"] == "people_search":
            return {"credits": 0, "candidates": []}
        return {"credits": Decimal("1"), "email": f"lead@{job['domain']}", "email_verified": True}


class R405ApolloEnrichmentTest(unittest.TestCase):
    def database_target(self):
        return self.directory / "r405.sqlite3"

    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "instance"
        base.mkdir(parents=True, exist_ok=True)
        self.directory = base / f"r405-test-{uuid4().hex[:10]}"
        self.directory.mkdir()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.database = self.database_target()
        self.now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.app.config["CRM_CLOCK"] = lambda: self.now
        self.app.config["APOLLO_WEB_ENABLED"] = True
        self.app.config["APOLLO_ALLOW_PAID"] = True

        with closing(connect(self.database)) as conn, transaction(conn):
            self.admin_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            self.manager_id = conn.execute("SELECT id FROM users WHERE email = 'manager@example.test'").fetchone()[0]
            self.sdr_id = conn.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]

            def add_account(key, name, domain, org_type="Association", score=None, override=None, owner_id=None):
                acc_id = conn.execute(
                    "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) VALUES (?, ?, ?, ?, ?)",
                    (key, name, domain, domain, org_type),
                ).lastrowid
                if score is not None:
                    conn.execute(
                        "INSERT INTO qualifications(account_id, score, signals, breakdown_json, rules_version, observed_at, override) VALUES (?, ?, '[]', '[]', 1, ?, ?)",
                        (acc_id, score, timestamp(self.now), override),
                    )
                if owner_id is not None:
                    conn.execute(
                        "INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'qualified', 1, ?)",
                        (acc_id, owner_id, timestamp(self.now)),
                    )
                return acc_id

            self.high_a = add_account("r405:ha", "High Alpha Assoc", "highalpha.example", score=75)
            self.high_b = add_account("r405:hb", "High Beta Assoc", "highbeta.example", score=60)
            self.mid_a = add_account("r405:ma", "Mid Alpha Assoc", "midalpha.example", score=55)
            self.mid_b = add_account("r405:mb", "Mid Beta Assoc", "midbeta.example", score=40)
            self.low_acc = add_account("r405:lo", "Low Assoc", "low.example", score=30)
            self.low_ovr = add_account("r405:ov", "Override Assoc", "override.example", score=25, override=1)
            self.unscored = add_account("r405:un", "Unscored Assoc", "unscored.example", score=None)
            self.suppressed = add_account("r405:sp", "Suppressed Assoc", "suppressed.example", score=90)
            self.social_dom = add_account("r405:so", "Platform Assoc", "linkedin.com", score=85)
            save_suppression_rule(conn, "domain", "suppressed.example", "opt_out", self.admin_id, self.now,
                                  reason_note="Do not contact")
            conn.execute(
                "INSERT INTO workflow_settings(key, value) VALUES ('qualification', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps({**DEFAULT_RULES, "scoring_enabled": True, "auto_enabled": True, "daily_auto_budget": 2}),),
            )

    def login(self, email, landing="/operations"):
        client = self.app.test_client()
        page = client.get("/login")
        csrf = re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data)[1].decode()
        res = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": csrf})
        self.assertEqual(res.status_code, 303)
        self.assertEqual(client.get(landing).status_code, 200)
        return client

    def post(self, client, url, data=None):
        with client.session_transaction() as session:
            csrf = session["csrf"]
        return client.post(url, data={"csrf_token": csrf, **(data or {})})

    def test_auto_search_eligibility_budget_zero_credits_and_persona_tiers(self):
        def fake_handler(job, **_kw):
            if job["action"] == "people_search":
                # P1 titles must come before P2 titles.
                self.assertIn("Executive Director", job["titles"])
                self.assertIn("Conference Manager", job["titles"])
                self.assertLess(job["titles"].index("Executive Director"), job["titles"].index("Conference Manager"))
                return {
                    "credits": 0,
                    "candidates": [
                        {"apollo_person_id": f"{job['account_id']}-p1", "name": "Alice Boss", "title": "Executive Director"},
                        {"apollo_person_id": f"{job['account_id']}-p2", "name": "Bob Ops", "title": "Conference Manager"},
                    ],
                }
            raise AssertionError("Automatic enrichment must never trigger paid email_unlock.")

        provider = FakeApolloProvider(fake_handler)
        self.app.config["APOLLO_PROVIDER"] = provider

        with closing(connect(self.database)) as conn, transaction(conn):
            # Advance fit_scoring_nightly marker so synthetic score fixtures stay stable across worker passes.
            conn.execute(
                "INSERT INTO workflow_settings(key, value) VALUES ('fit_scoring_nightly', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps({"day": "2026-12-20", "cursor": 0, "done_day": "2026-12-20"}),),
            )
            # First worker pass queues high_a (75) and high_b (60), hitting daily_auto_budget=2.
        with closing(connect(self.database)) as conn, patch.object(worker.workflow_store, "utcnow", lambda: self.now):
            worker.run_pass(conn, Path("."), Path("."), apollo=provider)
            worker.run_pass(conn, Path("."), Path("."), apollo=provider)
            # Re-running does not queue duplicates or exceed budget.
            with SqlGrowthStore(conn).atomic():
                extra = queue_eligible_auto_searches(SqlGrowthStore(conn), observed=self.now)
            self.assertEqual(extra, [])

        with closing(connect(self.database, read_only=True)) as conn:
            jobs = conn.execute(
                "SELECT account_id, actor_id, action, person_id, auto, state FROM credit_jobs ORDER BY id",
            ).fetchall()
            self.assertEqual(len(jobs), 2)
            self.assertEqual(
                [(j["account_id"], j["actor_id"], j["action"], j["person_id"], j["auto"], j["state"]) for j in jobs],
                [
                    (self.high_a, self.admin_id, "people_search", None, 1, "done"),
                    (self.high_b, self.admin_id, "people_search", None, 1, "done"),
                ],
            )
            # Zero Apollo credits consumed and zero ledger rows written for free searches.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)
            # P1 and P2 tiers persisted accurately (never hardcoded to P1).
            personas = {
                row["apollo_person_id"]: (row["persona"], row["origin"], row["unlocked"])
                for row in conn.execute("SELECT apollo_person_id, persona, origin, unlocked FROM people").fetchall()
            }
            self.assertEqual(personas[f"{self.high_a}-p1"], ("P1", "apollo", 0))
            self.assertEqual(personas[f"{self.high_a}-p2"], ("P2", "apollo", 0))
            # Audit history recorded automatic queueing.
            auto_audits = conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = 'enrichment_auto_queued'",
            ).fetchone()[0]
            self.assertEqual(auto_audits, 2)

    def test_approval_queue_single_bulk_permissions_and_unassigned_enrichment(self):
        manager = self.login("manager@example.test", "/operations")
        sdr = self.login("riya@example.test", "/today")
        ae = self.login("ae@example.test", "/handoffs")

        ops_html = manager.get("/operations").get_data(as_text=True)
        # 40-59 and <40 Manager-override appear in approvals; 60+, <40, unscored, suppressed do not.
        self.assertIn("Mid Alpha Assoc", ops_html)
        self.assertIn("Mid Beta Assoc", ops_html)
        self.assertIn("Override Assoc", ops_html)
        self.assertNotIn("Low Assoc", ops_html)
        self.assertNotIn("Unscored Assoc", ops_html)
        self.assertNotIn("Suppressed Assoc", ops_html)

        # SDR and AE cannot approve or bypass approval.
        self.assertEqual(self.post(sdr, "/operations/enrichment-approvals", {"account_ids": [self.mid_a]}).status_code, 403)
        self.assertEqual(self.post(ae, "/operations/enrichment-approvals", {"account_ids": [self.mid_a]}).status_code, 403)
        self.assertEqual(self.post(sdr, f"/accounts/{self.mid_a}/enrich").status_code, 403)
        # Unassigned account enrichment blocked for SDR (403 scope check), allowed for Manager!
        self.assertEqual(self.post(sdr, f"/accounts/{self.high_a}/enrich").status_code, 403)

        # Single-row Approve search button approves ONLY account_id even if checkboxes are checked.
        res_single = self.post(manager, "/operations/enrichment-approvals",
                               {"account_ids": [self.mid_b, self.low_ovr], "account_id": str(self.mid_a)})
        self.assertEqual(res_single.status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            queued = [r["account_id"] for r in conn.execute("SELECT account_id FROM credit_jobs ORDER BY id").fetchall()]
            self.assertEqual(queued, [self.mid_a])

        # Bulk approve queues mid_b and low_ovr (ignoring low, unscored, suppressed).
        res_bulk = self.post(manager, "/operations/enrichment-approvals",
                             {"account_ids": [self.mid_b, self.low_ovr, self.low_acc, self.unscored, self.suppressed]})
        self.assertEqual(res_bulk.status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            queued = [r["account_id"] for r in conn.execute("SELECT account_id FROM credit_jobs ORDER BY id").fetchall()]
            self.assertEqual(queued, [self.mid_a, self.mid_b, self.low_ovr])
            audits = conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'enrichment_approved'").fetchone()[0]
            self.assertEqual(audits, 3)

        # Manager can manually enrich an unassigned qualified account directly (write=False for Staff).
        self.app.config["APOLLO_PROVIDER"] = FakeApolloProvider()
        res_mgr = self.post(manager, f"/accounts/{self.high_a}/enrich")
        self.assertEqual(res_mgr.status_code, 303)
        # Empty search displays "No contacts found" on the Account page.
        self.assertIn(b"No contacts found", manager.get(f"/accounts/{self.high_a}").data)

    def test_suppression_score_drop_reconciliation_and_dedup_precedence(self):
        # 1. Existing contact with same Apollo ID keeps its manually edited name and title.
        with closing(connect(self.database)) as conn, transaction(conn):
            existing_id = conn.execute(
                "INSERT INTO people(account_id, name, title, persona, origin, apollo_person_id) VALUES (?, 'Manual Name', 'Manual Title', 'P1', 'manual', 'dup-1')",
                (self.high_a,),
            ).lastrowid

        def dup_search(job, **_kw):
            if job["action"] == "people_search":
                return {
                    "credits": 0,
                    "candidates": [
                        {"apollo_person_id": "dup-1", "name": "Apollo Name", "title": "Meetings Manager"},
                        {"apollo_person_id": "new-2", "name": "New Op", "title": "Registration Manager"},
                    ],
                }
            raise RuntimeError("Network timeout after Apollo accepted request")

        provider = FakeApolloProvider(dup_search)
        manager = self.login("manager@example.test", "/operations")
        self.app.config["APOLLO_PROVIDER"] = provider

        # Run search on high_a via direct queue + worker.
        with closing(connect(self.database)) as conn, transaction(conn):
            store = SqlGrowthStore(conn)
            queue_eligible_auto_searches(store, observed=self.now, limit=1)
        with closing(connect(self.database)) as conn:
            enrich_next(SqlGrowthStore(conn), provider, clock=lambda: self.now)

        with closing(connect(self.database, read_only=True)) as conn:
            saved = conn.execute("SELECT name, title, persona FROM people WHERE id = ?", (existing_id,)).fetchone()
            self.assertEqual(tuple(saved), ("Manual Name", "Manual Title", "P1"))
            new_p = conn.execute("SELECT persona FROM people WHERE apollo_person_id = 'new-2'").fetchone()
            self.assertEqual(new_p["persona"], "P2")

        # 2. Mid-queue suppression and score drop both block execution before calling Apollo.
        self.assertEqual(self.post(manager, "/operations/enrichment-approvals", {"account_ids": [self.mid_a, self.mid_b]}).status_code, 303)
        with closing(connect(self.database)) as conn, transaction(conn):
            save_suppression_rule(conn, "domain", "midalpha.example", "opt_out", self.admin_id, self.now,
                                  reason_note="Late suppression")
            conn.execute("UPDATE qualifications SET score = 10 WHERE account_id = ?", (self.mid_b,))
        calls_before = len(provider.calls)
        with closing(connect(self.database)) as conn:
            enrich_next(SqlGrowthStore(conn), provider, clock=lambda: self.now)
            enrich_next(SqlGrowthStore(conn), provider, clock=lambda: self.now)
        self.assertEqual(len(provider.calls), calls_before)
        with closing(connect(self.database, read_only=True)) as conn:
            states = {
                r["account_id"]: r["state"]
                for r in conn.execute("SELECT account_id, state FROM credit_jobs WHERE account_id IN (?, ?)",
                                      (self.mid_a, self.mid_b)).fetchall()
            }
            self.assertEqual(states, {self.mid_a: "blocked", self.mid_b: "blocked"})

        # 3. Timeout on paid unlock sets reconciliation_required=1 and blocks blind retry + charges 0.
        with closing(connect(self.database)) as conn:
            self.post(manager, f"/accounts/{self.high_a}/enrich", {"person_id": existing_id})
        with closing(connect(self.database, read_only=True)) as conn:
            unlock_job = conn.execute(
                "SELECT id, state, reconciliation_required FROM credit_jobs WHERE account_id = ? AND person_id = ?",
                (self.high_a, existing_id),
            ).fetchone()
            self.assertEqual((unlock_job["state"], unlock_job["reconciliation_required"]), ("failed", 1))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)
        # Blind retry refused with 409.
        self.assertEqual(self.post(manager, f"/operations/credits/{unlock_job['id']}/retry").status_code, 409)

    def test_r112_unknown_accounts_use_corporate_titles(self):
        config = {"persona_tiers": {"corporate": {"P1": ["Revenue Director"], "P2": ["Marketing Manager"]}}}
        self.assertEqual(ordered_persona_titles(config, "Unknown"), ordered_persona_titles(config, "Corporate"))
        self.assertEqual(classify_candidate_persona("Revenue Director", config, "Unknown"), "P1")
        self.assertNotEqual(ordered_persona_titles(config, "Other"), ordered_persona_titles(config, "Corporate"))

    def test_admin_can_edit_persona_tiers_and_sdr_quota_ignores_auto_search(self):
        admin = self.login("admin@example.test", "/operations")
        res = self.post(admin, "/operations/qualification-settings", {
            "terms": "conference, annual meeting",
            "platform_domains": "cvent.com=Cvent",
            "daily_auto_budget": "5",
            "auto_enabled": "1",
            "persona_association_p1": "Chief Event Officer, Executive Director",
            "persona_association_p2": "Event Specialist",
        })
        self.assertEqual(res.status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            cfg = SqlGrowthStore(conn).rules()
            combined, p1, p2 = ordered_persona_titles(cfg, "Association")
            self.assertEqual(p1, ("Chief Event Officer", "Executive Director"))
            self.assertEqual(p2, ("Event Specialist",))
            self.assertEqual(combined, ("Chief Event Officer", "Executive Director", "Event Specialist"))
            self.assertEqual(classify_candidate_persona("Chief Event Officer", cfg, "Association"), "P1")
            self.assertEqual(classify_candidate_persona("Event Specialist", cfg, "Association"), "P2")

        # Verify an SDR's personal daily quota of 0 does not block a free auto=1 people_search.
        from crm_core.growth import select_credit_job
        with closing(connect(self.database)) as conn, transaction(conn):
            conn.execute("UPDATE users SET daily_unlock_quota = 0 WHERE id = ?", (self.sdr_id,))
            conn.execute(
                "INSERT INTO credit_jobs(account_id, person_id, actor_id, action, state, on_day, budget_day, request_key, auto, created_at) "
                "VALUES (?, NULL, ?, 'people_search', 'queued', '2026-12-20', '2026-12-20', 'auto-sdr-key', 1, ?)",
                (self.high_a, self.sdr_id, timestamp(self.now)),
            )
            selected = select_credit_job(SqlGrowthStore(conn), self.now, live=True)
            self.assertIsNotNone(selected)
            self.assertEqual(selected["account_id"], self.high_a)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL R4-05 tests.")
class PostgresR405ApolloEnrichmentTest(PostgresDatabase, R405ApolloEnrichmentTest):
    pass


if __name__ == "__main__":
    unittest.main()
