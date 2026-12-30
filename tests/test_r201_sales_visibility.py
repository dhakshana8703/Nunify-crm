"""R2-01 acceptance checks for the pool and audited soft deletion."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

import test_postgres_pilot
from app import create_app
from crm_core.growth import enrich_next
from crm_store import connect
from growth_store import SqlGrowthStore
from workflow_store import utcnow


class SalesVisibilityTest(unittest.TestCase):
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r201-records-{uuid4().hex}"
        folder.mkdir(parents=True)
        self.addCleanup(self.remove_fixture, folder)
        return folder / "fixture.sqlite3"

    def remove_fixture(self, folder):
        for file in folder.iterdir():
            file.unlink()
        folder.rmdir()

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.app.config["TESTING"] = True
        with closing(connect(self.database)) as db, db:
            self.users = dict(db.execute("SELECT role, MIN(id) FROM users GROUP BY role"))
            self.account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('active-fixture', 'Fixture company', 'fixture.example')
            """).lastrowid
            self.pool_account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('pool-fixture', 'Pool prospect', 'pool.example')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)", (self.account, self.users["sdr"]))
            self.person = db.execute("""
                INSERT INTO people(account_id, name, email) VALUES (?, 'Fixture contact', 'contact@example.test')
            """, (self.account,)).lastrowid
            db.execute("INSERT INTO people(account_id, name, email) VALUES (?, 'Pool secret', 'pool-private@example.test')",
                       (self.pool_account,))
            db.execute("INSERT INTO qualifications(account_id, score, signals, observed_at) VALUES (?, 72, '[]', '2026-11-29')",
                       (self.pool_account,))
            self.task = db.execute("INSERT INTO tasks(account_id, person_id, owner_id, title, due_on) VALUES (?, ?, ?, ?, ?)",
                                   (self.account, self.person, self.users["sdr"], "Follow up archived contact", "2026-11-29")).lastrowid

    def client(self, role):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = self.users[role]
            session["csrf"] = "fixture-token"
        return client

    def post(self, role, route):
        return self.client(role).post(route, data={"csrf_token": "fixture-token"})

    def test_pool_shows_saved_score_and_safe_summary_only(self):
        client = self.client("sdr")
        content = client.get("/my-accounts?filter=pool&search=Pool&sort=stage").get_data(as_text=True)
        self.assertIn("Pool prospect", content)
        self.assertIn("<dt>Fit score</dt><dd>72</dd>", content)
        for private in ("Pool secret", "pool-private@example.test", "pool.example", f'href="/accounts/{self.pool_account}"'):
            self.assertNotIn(private, content)
        self.assertEqual(client.get(f"/accounts/{self.pool_account}").status_code, 403)

    def test_admin_soft_deletes_account_once_and_retains_links(self):
        path = f"/accounts/{self.account}"
        delete = f"{path}/delete"
        self.assertIn(delete, self.client("admin").get(path).get_data(as_text=True))
        self.assertNotIn(delete, self.client("manager").get(path).get_data(as_text=True))
        for role in ("manager", "sdr", "ae"):
            self.assertEqual(self.post(role, delete).status_code, 403)
        self.assertEqual(self.client("admin").post(delete).status_code, 400)
        with patch("record_deletion_store.audit", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
                self.post("admin", delete)
        self.assertEqual(self.client("admin").get(path).status_code, 200)
        self.assertEqual(self.post("admin", delete).status_code, 303)
        self.assertEqual(self.post("admin", delete).status_code, 303)
        self.assertEqual(self.client("admin").get(path).status_code, 404)
        self.assertEqual(self.client("sdr").get(f"/api/events?account_id={self.account}").status_code, 404)
        self.assertNotIn(b"Fixture company", self.client("manager").get("/assignment?show_suppressed=1").data)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertTrue(db.execute("SELECT deleted_at FROM accounts WHERE id = ?", (self.account,)).fetchone()[0])
            self.assertEqual(db.execute("SELECT account_id FROM people WHERE id = ?", (self.person,)).fetchone()[0], self.account)
            self.assertEqual(db.execute("SELECT person_id FROM tasks WHERE id = ?", (self.task,)).fetchone()[0], self.person)
            audit = db.execute("SELECT actor_id, account_id FROM audit_events WHERE action = 'account_deleted'").fetchall()
            self.assertEqual([tuple(row) for row in audit], [(self.users["admin"], self.account)])

    def test_admin_soft_deletes_contact_without_deleting_its_account_or_history(self):
        account_path = f"/accounts/{self.account}"
        path = f"{account_path}/contacts/{self.person}"
        delete = f"{path}/delete"
        self.assertIn(delete, self.client("admin").get(path).get_data(as_text=True))
        self.assertEqual(self.post("sdr", delete).status_code, 403)
        self.assertEqual(self.post("admin", f"/accounts/{self.pool_account}/contacts/{self.person}/delete").status_code, 404)
        self.assertEqual(self.post("admin", delete).status_code, 303)
        self.assertEqual(self.post("admin", delete).status_code, 303)
        owner = self.client("sdr")
        self.assertEqual(owner.get(path).status_code, 404)
        self.assertEqual(owner.get(account_path).status_code, 200)
        self.assertNotIn(b"Fixture contact", owner.get("/people?show_suppressed=1").data)
        self.assertNotIn(b"Follow up archived contact", self.client("manager").get("/today?bucket=all_open").data)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertTrue(db.execute("SELECT deleted_at FROM people WHERE id = ?", (self.person,)).fetchone()[0])
            self.assertEqual(db.execute("SELECT person_id FROM tasks WHERE id = ?", (self.task,)).fetchone()[0], self.person)
            audit = db.execute("SELECT details FROM audit_events WHERE action = 'contact_deleted'").fetchall()
            self.assertEqual([json.loads(row[0]) for row in audit], [{"person_id": self.person}])

    def test_archived_company_and_contact_hold_existing_provider_jobs(self):
        with closing(connect(self.database)) as db, db:
            for person, action in ((None, "people_search"), (self.person, "email_unlock")):
                db.execute("""
                    INSERT INTO credit_jobs(account_id, person_id, actor_id, action, state, on_day, budget_day,
                                            request_key, created_at)
                    VALUES (?, ?, ?, ?, 'queued', '2026-11-29', '2026-11-29', ?, '2026-11-29T00:00:00+00:00')
                """, (self.account, person, self.users["sdr"], action, action))
        provider = Mock()
        with closing(connect(self.database)) as db:
            # Free people_search jobs do not consume daily email unlock quota.
            self.assertEqual(SqlGrowthStore(db).credit_usage(self.users["sdr"], "2026-11-29"), 1)
        self.assertEqual(self.post("admin", f"/accounts/{self.account}/contacts/{self.person}/delete").status_code, 303)
        with closing(connect(self.database)) as db:
            store = SqlGrowthStore(db)
            unlock = db.execute("SELECT id FROM credit_jobs WHERE action = 'email_unlock'").fetchone()[0]
            self.assertEqual(enrich_next(store, provider, clock=utcnow, job_id=unlock), unlock)
            self.assertEqual(store.credit_usage(self.users["sdr"], "2026-11-29"), 0)
        self.assertEqual(self.post("admin", f"/accounts/{self.account}/delete").status_code, 303)
        with closing(connect(self.database)) as db:
            self.assertIsNotNone(enrich_next(SqlGrowthStore(db), provider, clock=utcnow))
            self.assertEqual([row[0] for row in db.execute("SELECT state FROM credit_jobs ORDER BY id")], ["blocked", "blocked"])
            self.assertEqual(SqlGrowthStore(db).credit_usage(self.users["sdr"], "2026-11-29"), 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)
        provider.assert_not_called()

    def test_archive_blocks_unstarted_work_with_no_quota_and_preserves_uncertain_charge(self):
        with closing(connect(self.database)) as db, db:
            db.execute("UPDATE users SET daily_unlock_quota=0 WHERE id=?", (self.users["sdr"],))
            db.execute("""
                INSERT INTO credit_jobs(account_id, actor_id, action, state, on_day, budget_day, request_key, created_at)
                VALUES (?, ?, 'people_search', 'queued', '2026-11-29', '2026-11-29', 'search', '2026-11-29')
            """, (self.account, self.users["sdr"]))
            db.execute("""
                INSERT INTO credit_jobs(account_id, actor_id, person_id, action, state, on_day, budget_day,
                                        request_key, created_at, reconciliation_required)
                VALUES (?, ?, ?, 'email_unlock', 'failed', '2026-11-29', '2026-11-29', 'unlock', '2026-11-29', 1)
            """, (self.account, self.users["sdr"], self.person))
        provider = Mock()
        with closing(connect(self.database)) as db:
            self.assertIsNone(enrich_next(SqlGrowthStore(db), provider, clock=utcnow))
            self.assertEqual(db.execute("SELECT state FROM credit_jobs WHERE request_key='search'").fetchone()[0],
                             "queued")
        self.assertEqual(self.post("admin", f"/accounts/{self.account}/delete").status_code, 303)
        with closing(connect(self.database)) as db:
            self.assertIsNotNone(enrich_next(SqlGrowthStore(db), provider, clock=utcnow))
            rows = db.execute("SELECT state, reconciliation_required FROM credit_jobs ORDER BY id")
            self.assertEqual([tuple(row) for row in rows], [("blocked", 0), ("failed", 1)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)
        provider.assert_not_called()


@unittest.skipUnless(test_postgres_pilot.TEST_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class PostgresSalesVisibilityTest(test_postgres_pilot.PostgresDatabase, SalesVisibilityTest):
    pass
