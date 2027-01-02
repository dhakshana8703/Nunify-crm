"""Focused R4-05 contact discovery status, filter, budget, approval, and safety tests."""

import re
import shutil
import unittest
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_core.growth import (
    APOLLO_EMPTY_SEARCH,
    approve_enrichment_batch,
    contact_discovery_status,
    enrich_next,
    queue_eligible_auto_searches,
    queue_enrichment,
)
from crm_store import connect
from growth_store import SqlGrowthStore
from workflow_store import DEMO_PASSWORD, save_suppression_rule, timestamp


class _OfflineSearchDouble:
    requires_confirmation = False

    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def __call__(self, job, *, idempotency_key):
        self.calls.append((job["account_id"], job["action"], idempotency_key))
        return self._handler(job)


class R405ContactDiscoveryTest(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "instance"
        base.mkdir(parents=True, exist_ok=True)
        self.folder = base / f"r405-discovery-{uuid4().hex[:10]}"
        self.folder.mkdir()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.database = self.folder / "test.sqlite3"
        self.now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: self.now)

    def _login(self, email):
        client = self.app.test_client()
        page = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)[1]
        res = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": token})
        self.assertEqual(res.status_code, 303)
        return client

    def _set_rules(self, *, scoring_enabled=True, auto_enabled=True, daily_auto_budget=1):
        with closing(connect(self.database)) as conn, conn:
            store = SqlGrowthStore(conn)
            rules = store.rules()
            rules["scoring_enabled"] = bool(scoring_enabled)
            rules["auto_enabled"] = bool(auto_enabled)
            rules["daily_auto_budget"] = int(daily_auto_budget)
            store.save_rules(rules)

    def _add_account(self, conn, key, name, domain, *, score=None, stage="qualified", owner_id=None, override=None):
        aid = conn.execute(
            "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
            "VALUES (?, ?, ?, ?, 'Association')",
            (key, name, domain, domain),
        ).lastrowid
        conn.execute(
            "INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, ?, 1, ?)",
            (aid, owner_id, stage, timestamp(self.now) if owner_id else None),
        )
        if score is not None or override is not None:
            conn.execute(
                "INSERT INTO qualifications(account_id, score, signals, breakdown_json, rules_version, observed_at, override) "
                "VALUES (?, ?, '[]', '[]', 1, ?, ?)",
                (aid, score, timestamp(self.now), override),
            )
        return aid

    def test_pure_contact_discovery_classification(self):
        self.assertEqual(contact_discovery_status(None), ("not_searched", "Not searched"))
        self.assertEqual(contact_discovery_status({"state": "queued", "error": None}), ("pending", "Search pending"))
        self.assertEqual(contact_discovery_status({"state": "processing", "error": None}), ("pending", "Search pending"))
        self.assertEqual(contact_discovery_status({"state": "failed", "error": "Timeout"}), ("failed", "Search failed"))
        self.assertEqual(contact_discovery_status({"state": "blocked", "error": "Suppressed"}), ("failed", "Search failed"))
        self.assertEqual(contact_discovery_status({"state": "done", "error": APOLLO_EMPTY_SEARCH}), ("no_contacts_found", "No contacts found"))
        self.assertEqual(contact_discovery_status({"state": "done", "error": "Apollo returned candidates, but none could be safely linked to this account."}), ("failed", "Search failed"))
        self.assertEqual(contact_discovery_status({"state": "done", "error": None}), ("contacts_found", "Contacts found"))

    def test_auto_discovery_budget_approval_suppression_and_free_quota(self):
        self._set_rules(scoring_enabled=True, auto_enabled=True, daily_auto_budget=1)
        with closing(connect(self.database)) as conn, conn:
            admin_id = conn.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
            mgr_id = conn.execute("SELECT id FROM users WHERE email='manager@example.test'").fetchone()[0]
            sdr_id = conn.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            high_1 = self._add_account(conn, "h1", "High One Assoc", "high-one.example", score=80)
            high_2 = self._add_account(conn, "h2", "High Two Assoc", "high-two.example", score=70)
            mid_1 = self._add_account(conn, "m1", "Mid Score Assoc", "mid-score.example", score=50)
            supp_1 = self._add_account(conn, "s1", "Suppressed High Assoc", "supp-high.example", score=95)
            save_suppression_rule(conn, "domain", "supp-high.example", "customer", admin_id, self.now)

        with closing(connect(self.database)) as conn:
            store = SqlGrowthStore(conn)
            with store.atomic():
                queued = queue_eligible_auto_searches(store, observed=self.now)
            # Budget = 1 queues only the highest-scoring eligible account; suppressed & 40-59 excluded.
            self.assertEqual(queued, [high_1])
            self.assertEqual(store.auto_usage("2027-01-02"), 1)
            # Second call stops cleanly at budget.
            with store.atomic():
                self.assertEqual(queue_eligible_auto_searches(store, observed=self.now), [])
            # 40-59 appears in approval queue; suppressed & 60+ do not.
            approval_ids = [row["account_id"] for row in store.enrichment_approval_candidates(store.rules())]
            self.assertEqual(approval_ids, [mid_1])
            # Approve 40-59 account via Manager; suppressed account skipped.
            with store.atomic():
                res = approve_enrichment_batch(
                    store, {"id": mgr_id, "role": "manager", "timezone": "Asia/Kolkata"},
                    [mid_1, supp_1], observed=self.now,
                )
            self.assertEqual(res["approved"], [mid_1])
            self.assertIn("suppression", dict(res["skipped"])[supp_1].lower())
            # Free people_search consumes zero daily unlock quota and writes zero ledger charges.
            self.assertEqual(store.credit_usage(sdr_id, "2027-01-02"), Decimal("0"))
            self.assertEqual(store.credit_usage(mgr_id, "2027-01-02"), Decimal("0"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)
            self.assertNotIn(high_2, queued)

    def test_assignment_discovery_badges_filters_supersede_and_permissions(self):
        self._set_rules(scoring_enabled=True, auto_enabled=False, daily_auto_budget=5)
        with closing(connect(self.database)) as conn, conn:
            admin_id = conn.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
            a_found = self._add_account(conn, "d1", "Alpha Found Assoc", "alpha-found.example", score=75)
            a_empty = self._add_account(conn, "d2", "Beta Empty Assoc", "beta-empty.example", score=65)
            a_pending = self._add_account(conn, "d3", "Gamma Pending Assoc", "gamma-pending.example", score=70)
            a_failed = self._add_account(conn, "d4", "Delta Failed Assoc", "delta-failed.example", score=60)
            a_never = self._add_account(conn, "d5", "Epsilon Never Assoc", "epsilon-never.example", score=68)
            a_supp = self._add_account(conn, "d6", "Zeta Suppressed Assoc", "zeta-supp.example", score=88)
            save_suppression_rule(conn, "domain", "zeta-supp.example", "customer", admin_id, self.now)

            def insert_job(aid, state, error=None):
                conn.execute(
                    "INSERT INTO credit_jobs(account_id, person_id, actor_id, action, state, on_day, budget_day, request_key, created_at, error) "
                    "VALUES (?, NULL, ?, 'people_search', ?, '2027-01-02', '2027-01-02', ?, ?, ?)",
                    (aid, admin_id, state, uuid4().hex, timestamp(self.now), error),
                )

            insert_job(a_found, "done", None)
            insert_job(a_empty, "done", APOLLO_EMPTY_SEARCH)
            insert_job(a_pending, "queued", None)
            insert_job(a_failed, "failed", "Apollo search failed (TimeoutError).")
            insert_job(a_supp, "done", APOLLO_EMPTY_SEARCH)

        mgr = self._login("manager@example.test")
        admin = self._login("admin@example.test")
        sdr = self._login("riya@example.test")

        # SDR denied /assignment.
        self.assertEqual(sdr.get("/assignment").status_code, 403)

        # Unfiltered view displays all 5 distinct statuses and excludes suppressed account.
        all_html = mgr.get("/assignment?filter=qualified_unassigned").get_data(as_text=True)
        for text in ("Contacts found", "No contacts found", "Search pending", "Search failed", "Not searched"):
            self.assertIn(text, all_html)
        self.assertNotIn("Zeta Suppressed Assoc", all_html)

        # Each filter value isolates only the matching accounts.
        cases = (
            ("contacts_found", "Alpha Found Assoc", ("Beta Empty Assoc", "Gamma Pending Assoc", "Delta Failed Assoc", "Epsilon Never Assoc")),
            ("no_contacts_found", "Beta Empty Assoc", ("Alpha Found Assoc", "Gamma Pending Assoc", "Delta Failed Assoc", "Epsilon Never Assoc")),
            ("pending", "Gamma Pending Assoc", ("Alpha Found Assoc", "Beta Empty Assoc", "Delta Failed Assoc", "Epsilon Never Assoc")),
            ("failed", "Delta Failed Assoc", ("Alpha Found Assoc", "Beta Empty Assoc", "Gamma Pending Assoc", "Epsilon Never Assoc")),
            ("not_searched", "Epsilon Never Assoc", ("Alpha Found Assoc", "Beta Empty Assoc", "Gamma Pending Assoc", "Delta Failed Assoc")),
        )
        for code, expected, excluded in cases:
            with self.subTest(contact_discovery=code):
                html = mgr.get(f"/assignment?filter=qualified_unassigned&contact_discovery={code}").get_data(as_text=True)
                self.assertIn(expected, html)
                for other in excluded:
                    self.assertNotIn(other, html)
                self.assertNotIn("Zeta Suppressed Assoc", html)

        # Suppressed account stays excluded from discovery filter even with show_suppressed=1.
        admin_supp = admin.get("/assignment?filter=all&show_suppressed=1&contact_discovery=no_contacts_found").get_data(as_text=True)
        self.assertIn("Beta Empty Assoc", admin_supp)
        self.assertNotIn("Zeta Suppressed Assoc", admin_supp)

        # A later queued/completed search supersedes an earlier empty search.
        with closing(connect(self.database)) as conn, conn:
            conn.execute(
                "INSERT INTO credit_jobs(account_id, person_id, actor_id, action, state, on_day, budget_day, request_key, created_at) "
                "VALUES (?, NULL, ?, 'people_search', 'queued', '2027-01-02', '2027-01-02', ?, ?)",
                (a_empty, admin_id, uuid4().hex, timestamp(self.now)),
            )
        pending_html = mgr.get("/assignment?filter=qualified_unassigned&contact_discovery=pending").get_data(as_text=True)
        self.assertIn("Beta Empty Assoc", pending_html)
        self.assertNotIn("Beta Empty Assoc", mgr.get("/assignment?filter=qualified_unassigned&contact_discovery=no_contacts_found").get_data(as_text=True))

        # Run offline double to complete the repeat search with a real candidate -> clears empty search.
        provider = _OfflineSearchDouble(lambda _job: {"candidates": [{"name": "Pat Found", "title": "Executive Director"}]})
        with closing(connect(self.database)) as conn:
            enrich_next(SqlGrowthStore(conn), provider, clock=lambda: self.now)
        # First queued job in table is Gamma Pending Assoc; run one more pass for Beta Empty Assoc.
        with closing(connect(self.database)) as conn:
            enrich_next(SqlGrowthStore(conn), provider, clock=lambda: self.now)
        # Finding contacts promotes Beta Empty Assoc from 'qualified' to 'enriched' and clears empty-search status.
        found_html = mgr.get("/assignment?filter=unassigned&contact_discovery=contacts_found").get_data(as_text=True)
        self.assertIn("Beta Empty Assoc", found_html)
        self.assertNotIn("Beta Empty Assoc", mgr.get("/assignment?filter=unassigned&contact_discovery=no_contacts_found").get_data(as_text=True))

    def test_scoring_off_blocks_auto_discovery_but_allows_manual_search(self):
        self._set_rules(scoring_enabled=False, auto_enabled=True, daily_auto_budget=5)
        with closing(connect(self.database)) as conn, conn:
            sdr_id = conn.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            high_id = self._add_account(conn, "off1", "Off High Assoc", "off-high.example", score=85)
            disc_id = self._add_account(conn, "off2", "Off Discovered Assoc", "off-disc.example", stage="assigned", owner_id=sdr_id)

        provider = _OfflineSearchDouble(lambda _job: {"candidates": []})
        with closing(connect(self.database)) as conn:
            store = SqlGrowthStore(conn)
            with store.atomic():
                self.assertEqual(queue_eligible_auto_searches(store, observed=self.now), [])
                self.assertTrue(queue_enrichment(
                    store, {"id": disc_id}, None, {"id": sdr_id, "role": "sdr", "timezone": "Asia/Kolkata"},
                    observed=self.now, manual_request=True,
                ))
            enrich_next(store, provider, clock=lambda: self.now)
            self.assertEqual(store.credit_usage(sdr_id, "2027-01-02"), Decimal("0"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)
            self.assertIsNone(store.latest_search(high_id))

        mgr = self._login("manager@example.test")
        empty_html = mgr.get("/assignment?filter=all&contact_discovery=no_contacts_found").get_data(as_text=True)
        self.assertIn("Off Discovered Assoc", empty_html)
        self.assertNotIn("Off High Assoc", empty_html)


if __name__ == "__main__":
    unittest.main()
