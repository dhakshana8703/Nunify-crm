"""Observable R2-09 quota checks with isolated databases and offline providers."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock

import test_r209_daily_quota as daily
from crm_core.growth import enrich_next
from crm_store import connect
from growth_store import SqlGrowthStore
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


class QuotaEnforcementTest(unittest.TestCase):
    setUp = daily.DailyQuotaTest.setUp
    database_target = daily.DailyQuotaTest.database_target
    seed_enrichment = daily.DailyQuotaTest.seed_enrichment
    post = daily.DailyQuotaTest.post
    login = daily.DailyQuotaTest.login

    def set_cap(self, amount, user="riya"):
        endpoint = f"/operations/users/{self.users[user]}/quota"
        self.assertEqual(self.post(self.login("admin"), endpoint, quota=amount).status_code, 303)

    def add_posting(self, day, amount):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("""
                INSERT INTO credit_ledger(user_id, action, credits, on_day, at, source, reference)
                VALUES (?, 'email_unlock', ?, ?, ?, 'historical', 'prior-charge')
            """, (self.users["riya"], amount, day, self.observed.isoformat()))

    def dispatch(self, provider, job_id=None):
        with closing(connect(self.database)) as db:
            return enrich_next(SqlGrowthStore(db), provider, clock=lambda: self.observed, job_id=job_id)

    def jobs(self):
        with closing(connect(self.database)) as db:
            return list(db.execute("SELECT * FROM credit_jobs ORDER BY id"))

    def test_search_and_unlock_refuse_fractional_remainder_smaller_than_one_reservation(self):
        route, candidates = self.seed_enrichment()
        self.set_cap(1)
        self.add_posting("2026-11-20", "0.5")
        riya = self.login("riya")
        for form in ({}, {"person_id": candidates[0]}):
            with self.subTest(form=form):
                result = self.post(riya, route, **form)
                self.assertEqual(result.status_code, 409)
                self.assertIn(b"0.5 credits remaining", result.data)
                self.assertIn(b"1 available credit to reserve", result.data)
                self.assertIn(b"2026-11-21 00:00 (Asia/Kolkata)", result.data)
        self.assertEqual(self.jobs(), [])

    def test_lowered_quota_limits_dispatch_in_reservation_order_and_can_resume(self):
        route, candidates = self.seed_enrichment()
        riya = self.login("riya")
        self.set_cap(2)
        for candidate in candidates:
            self.assertEqual(self.post(riya, route, person_id=candidate).status_code, 303)
        first, second = self.jobs()
        provider = Mock(side_effect=[{"email": "first@example.test"}, {"email": "second@example.test"}])
        self.set_cap(1)
        self.assertIsNone(self.dispatch(provider, second["id"]))
        provider.assert_not_called()
        self.assertEqual(self.dispatch(provider, first["id"]), first["id"])
        self.assertIsNone(self.dispatch(provider, second["id"]))
        self.assertEqual(provider.call_count, 1)
        self.assertEqual([row["state"] for row in self.jobs()], ["done", "queued"])
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 1)
        self.set_cap(2)
        self.assertEqual(self.dispatch(provider, second["id"]), second["id"])
        self.assertEqual([row["state"] for row in self.jobs()], ["done", "done"])

    def test_safe_retry_checks_current_day_before_provider_and_keeps_request_identity(self):
        route, candidates = self.seed_enrichment()
        self.set_cap(1)
        self.assertEqual(self.post(self.login("riya"), route, person_id=candidates[0]).status_code, 303)
        job, = self.jobs()
        self.dispatch(Mock(side_effect=RuntimeError("offline failure")), job["id"])
        self.assertEqual(self.jobs()[0]["state"], "failed")
        self.observed += timedelta(minutes=1)
        self.add_posting("2026-11-21", "1")
        retry = f"/operations/credits/{job['id']}/retry"
        self.assertEqual(self.post(self.login("manager"), retry).status_code, 303)
        provider = Mock(return_value={"email": "quota@example.test"})
        self.assertIsNone(self.dispatch(provider, job["id"]))
        provider.assert_not_called()
        self.set_cap(2)
        self.assertEqual(self.dispatch(provider, job["id"]), job["id"])
        self.assertEqual(provider.call_args.kwargs["idempotency_key"], job["request_key"])
        with closing(connect(self.database)) as db:
            posting = db.execute("SELECT on_day FROM credit_ledger WHERE job_id = ?", (job["id"],)).fetchone()
            self.assertEqual(posting[0], "2026-11-21")

    def test_simultaneous_enqueues_share_one_remaining_credit(self):
        route, candidates = self.seed_enrichment()
        self.set_cap(1)
        clients = [self.login("riya"), self.login("riya")]
        ready = Barrier(2)

        def request(index):
            ready.wait(timeout=10)
            return self.post(clients[index], route, person_id=candidates[index]).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(request, range(2)))
        self.assertEqual(sorted(responses), [303, 409])
        self.assertEqual(len(self.jobs()), 1)

    def test_in_flight_paid_unlock_at_midnight_reserves_capacity_until_receipt(self):
        route, candidates = self.seed_enrichment()
        riya = self.login("riya")
        self.set_cap(1)
        with closing(connect(self.database)) as db, transaction(db):
            for candidate in candidates:
                db.execute("UPDATE people SET apollo_person_id = ? WHERE id = ?", (f"fixture-{candidate}", candidate))
        self.assertEqual(self.post(riya, route, person_id=candidates[0]).status_code, 303)
        job, = self.jobs()
        attempts = []

        def deliver(job, *, idempotency_key):
            self.observed += timedelta(minutes=1)
            attempts.append(self.post(riya, route, person_id=candidates[1]).status_code)
            return {"credits": "0.5", "email": "quota@example.test", "email_verified": True}

        provider = Mock(requires_confirmation=True, side_effect=deliver)
        self.assertEqual(self.dispatch(provider, job["id"]), job["id"])
        provider.assert_called_once()
        self.assertEqual(attempts, [409])
        self.assertEqual(len(self.jobs()), 1)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT on_day FROM credit_ledger").fetchone()[0], "2026-11-21")
        denied = self.post(riya, route, person_id=candidates[1])
        self.assertEqual(denied.status_code, 409)
        self.assertIn(b"0.5 credits remaining", denied.data)

    def test_admin_and_manager_dispatch_at_zero_personal_quota(self):
        route, candidates = self.seed_enrichment()
        staff_ids = (self.users["admin"], self.users["manager"])
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET daily_unlock_quota = 0 WHERE id IN (?, ?)", staff_ids)
        provider = Mock(side_effect=[{"email": "first@example.test"}, {"email": "second@example.test"}])
        for role, candidate in zip(("admin", "manager"), candidates):
            self.assertEqual(self.post(self.login(role), route, person_id=candidate).status_code, 303)
            self.assertIsNotNone(self.dispatch(provider))
        self.assertEqual(provider.call_count, 2)
        with closing(connect(self.database)) as db:
            rows = db.execute("SELECT user_id FROM credit_ledger ORDER BY id")
            self.assertEqual(tuple(row[0] for row in rows), staff_ids)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run disposable PostgreSQL quota checks.")
class PostgresQuotaEnforcementTest(PostgresDatabase, QuotaEnforcementTest):
    pass
