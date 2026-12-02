import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_r108_credit_reporting import CreditReportingTest
from workflow_store import initialize, transaction


BEFORE_MIDNIGHT = datetime(2026, 11, 20, 18, 29, tzinfo=timezone.utc)


class DailyQuotaTest(unittest.TestCase):
    database_target = CreditReportingTest.database_target
    login = CreditReportingTest.login

    def setUp(self):
        CreditReportingTest.setUp(self)
        self.observed = BEFORE_MIDNIGHT
        self.app.config["CRM_CLOCK"] = lambda: self.observed
        provider = patch("growth_ops.web_enrichment_provider", return_value=None)
        self.addCleanup(provider.stop)
        provider.start()

    def post(self, client, endpoint, **data):
        client.get("/", follow_redirects=True)
        with client.session_transaction() as session:
            token = session["csrf"]
        return client.post(endpoint, data={"csrf_token": token, **data})

    def quota(self, user="riya"):
        with closing(connect(self.database, read_only=True)) as db:
            return db.execute("SELECT daily_unlock_quota FROM users WHERE id = ?", (self.users[user],)).fetchone()[0]

    def seed_enrichment(self):
        with closing(connect(self.database)) as db, transaction(db):
            account_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('quota-fixture', 'Quota Fixture', 'quota.example')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'assigned')",
                       (account_id, self.users["riya"]))
            db.execute("INSERT INTO qualifications(account_id, score, signals, observed_at) VALUES (?, 75, '[]', ?)",
                       (account_id, self.observed.isoformat()))
            candidates = [db.execute("""
                INSERT INTO people(account_id, name, origin) VALUES (?, ?, 'apollo_offline')
            """, (account_id, f"Fixture lead {number}")).lastrowid for number in range(2)]
        return f"/accounts/{account_id}/enrich", candidates

    def test_existing_quota_values_and_default_survive_repeat_migration(self):
        with closing(connect(self.database)) as db, transaction(db):
            columns = {row[1] for row in db.execute("PRAGMA table_info(users)")}
            if "daily_unlock_quota" in columns:
                db.execute("ALTER TABLE users RENAME COLUMN daily_unlock_quota TO daily_credit_quota")
            db.execute("UPDATE users SET daily_credit_quota = 0 WHERE id = ?", (self.users["riya"],))
            db.execute("UPDATE users SET daily_credit_quota = 13 WHERE id = ?", (self.users["jordan"],))
        with closing(connect(self.database)) as db:
            initialize(db)
            initialize(db)
            with transaction(db):
                db.execute(
                    "INSERT INTO users(name, email, role, timezone, password_hash) VALUES (?, ?, ?, ?, ?)",
                    ("Quota fixture", "quota-default@example.test", "sdr", "Asia/Kolkata", "disabled"),
                )
                saved = db.execute(
                    "SELECT daily_unlock_quota FROM users WHERE email = ?", ("quota-default@example.test",)
                ).fetchone()
                self.assertEqual(saved[0], 25)
        self.assertEqual((self.quota(), self.quota("jordan"), self.quota("admin")), (0, 13, 25))

    def test_admin_edits_from_team_and_nonadmins_are_denied(self):
        admin = self.login("admin")
        endpoint = f"/operations/users/{self.users['riya']}/quota"
        self.assertIn(f'action="{endpoint}"'.encode(), admin.get("/team").data)
        self.assertIn(b'aria-label="Daily unlock quota for Riya Rao"', admin.get("/team").data)
        for user in ("manager", "riya", "ae"):
            response = self.post(self.login(user), endpoint, quota=99, return_to="team")
            self.assertEqual(response.status_code, 403)
        response = self.post(admin, endpoint, quota=1, return_to="team")
        self.assertEqual((response.status_code, response.location, self.quota()), (303, "/team", 1))
        self.assertIn(b"Daily unlock quota updated.", admin.get(response.location).data)

    def test_invalid_team_edits_preserve_the_quota_and_its_audit_history(self):
        admin = self.login("admin")
        endpoint = f"/operations/users/{self.users['riya']}/quota"
        before = self.quota()
        with closing(connect(self.database, read_only=True)) as db:
            query = "SELECT COUNT(*) FROM audit_events WHERE action = 'sdr_quota_updated'"
            before_edits = db.execute(query).fetchone()[0]
        for value in ("-1", "100001", "4.5", ""):
            with self.subTest(value=value):
                response = self.post(admin, endpoint, quota=value, return_to="team")
                self.assertEqual(response.status_code, 400)
                self.assertIn(b"whole number from 0 to 100000", response.data)
        manager_endpoint = f"/operations/users/{self.users['manager']}/quota"
        self.assertEqual(self.post(admin, manager_endpoint, quota=1).status_code, 404)
        self.assertEqual(self.quota(), before)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute(query).fetchone()[0], before_edits)

    def test_both_requests_block_and_header_resets_at_local_midnight(self):
        route, candidates = self.seed_enrichment()
        riya = self.login("riya")
        endpoint = f"/operations/users/{self.users['riya']}/quota"
        self.assertEqual(self.post(self.login("admin"), endpoint, quota=1).status_code, 303)
        self.assertEqual(self.post(riya, route, person_id=candidates[0]).status_code, 303)
        empty = b'id="daily-quota-remaining">0</strong>'
        self.assertIn(empty, riya.get("/today").data)
        for values in ({}, {"person_id": candidates[1]}):
            denied = self.post(riya, route, **values)
            self.assertEqual(denied.status_code, 409)
            self.assertIn(b"0 credits remaining", denied.data)
            self.assertIn(b"2026-11-21 00:00 (Asia/Kolkata)", denied.data)
        self.observed += timedelta(minutes=1)
        self.assertIn(b'id="daily-quota-remaining">1</strong>', riya.get("/today").data)
        self.assertEqual(self.post(riya, route, person_id=candidates[1]).status_code, 303)

    def test_manager_and_admin_are_exempt_at_zero_quota(self):
        route, candidates = self.seed_enrichment()
        column = "daily_credit_quota"
        with closing(connect(self.database)) as db, transaction(db):
            if "daily_unlock_quota" in {row[1] for row in db.execute("PRAGMA table_info(users)")}:
                column = "daily_unlock_quota"
            db.execute(f"UPDATE users SET {column} = 0")
        for index, role in enumerate(("admin", "manager")):
            client = self.login(role)
            self.assertNotIn(b"daily-quota-remaining", client.get("/assignment").data)
            self.assertEqual(self.post(client, route, person_id=candidates[index]).status_code, 303)

    def test_quota_is_personal_and_resets_at_midnight_after_dst_change(self):
        self.observed = datetime(2026, 3, 8, 5, 0, tzinfo=timezone.utc)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET timezone = ?, daily_unlock_quota = 1 WHERE id = ?",
                       ("America/New_York", self.users["riya"]))
            db.execute("UPDATE users SET timezone = ?, daily_unlock_quota = 1 WHERE id = ?",
                       ("Asia/Kolkata", self.users["jordan"]))
        route, candidates = self.seed_enrichment()
        riya, colleague = self.login("riya"), self.login("jordan")
        self.assertEqual(self.post(riya, route, person_id=candidates[0]).status_code, 303)

        self.observed = datetime(2026, 3, 9, 3, 59, tzinfo=timezone.utc)
        denied = self.post(riya, route, person_id=candidates[1])
        self.assertEqual(denied.status_code, 409)
        self.assertIn(b"2026-03-09 00:00 (America/New_York)", denied.data)
        full = b'id="daily-quota-remaining">1</strong>'
        self.assertIn(full, colleague.get("/today").data)
        self.observed += timedelta(minutes=1)
        self.assertIn(full, riya.get("/today").data)
        self.assertEqual(self.post(riya, route, person_id=candidates[1]).status_code, 303)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL quota verification.")
class PostgresDailyQuotaTest(PostgresDatabase, DailyQuotaTest):
    pass
