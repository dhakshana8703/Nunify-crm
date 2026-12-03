import unittest
from contextlib import closing
from unittest.mock import patch

from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL


@unittest.skipUnless(TEST_URL, "Requires a disposable PostgreSQL database.")
class PostgresAuditRehearsalTest(PostgresDatabase, unittest.TestCase):
    def setUp(self):
        self.target = self.database_target()
        with closing(connect(self.target)) as db, db:
            db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO users (id) VALUES (7)")
            db.execute("""CREATE TABLE audit_events (
                id INTEGER PRIMARY KEY, actor_id INTEGER, account_id INTEGER,
                action TEXT, details TEXT, created_at TEXT)""")
            db.execute("""INSERT INTO audit_events VALUES
                (1, 7, 15, 'assignment', '{"owner_id":7}', '2026-12-02T12:00:00+00:00'),
                (2, 7, 15, 'view', '{}', '2026-12-02T12:00:00+00:00')""")

    def test_first_and_existing_projection_are_rehearsed_without_changing_the_source(self):
        from audit_log_store import initialize_audit_log
        from rehearse_r2_12 import rehearse_audit_data
        with closing(connect(self.target)) as db:
            self.assertEqual(rehearse_audit_data(db)["supported_events"], 1)
            self.assertIsNone(db.execute(
                "SELECT to_regclass(quote_ident(current_schema()) || '.audit_log')"
            ).fetchone()[0])
            with db:
                initialize_audit_log(db)
            before = db.execute("SELECT row_to_json(a)::text FROM audit_log a").fetchone()[0]
            self.assertEqual(rehearse_audit_data(db)["existing_entries"], 1)
            after = db.execute("SELECT row_to_json(a)::text FROM audit_log a").fetchone()[0]
            self.assertEqual(before, after)

    def test_failure_rolls_back_the_entire_copy(self):
        from rehearse_r2_12 import rehearse_audit_data
        def reject_copy(db):
            self.copy = db.execute("SELECT current_schema()").fetchone()[0]
            raise RuntimeError("intentional migration failure")
        with closing(connect(self.target)) as db:
            with patch("rehearse_r2_12.initialize_audit_log", side_effect=reject_copy):
                with self.assertRaisesRegex(RuntimeError, "intentional"):
                    rehearse_audit_data(db)
            self.assertIsNone(db.execute("SELECT to_regnamespace(?)", (self.copy,)).fetchone()[0])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0], 2)
