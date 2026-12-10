import unittest
from contextlib import closing
from unittest.mock import patch

from crm_store import connect
from rehearse_r3_01 import BUSINESS, SETTINGS, RehearsalFailure
from rehearse_r3_02 import isolated_target, rehearse
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


class RehearsalIsolationTest(unittest.TestCase):
    def test_rejects_live_parent_production_and_configured_endpoint(self):
        host = "ep-r302.region.aws.neon.tech"
        dsn = f"postgresql://demo:synthetic@{host}/neondb?sslmode=require"
        protected = ["ep-production.region.aws.neon.tech", "ep-parent.region.aws.neon.tech",
                     "ep-render.region.aws.neon.tech"]
        self.assertEqual(isolated_target(dsn, host, protected).hostname, host)
        for other in [host, host.replace("302.", "302-pooler.")]:
            with self.assertRaises(ValueError):
                isolated_target(dsn, host, [*protected, other])


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresR302MigrationTest(PostgresDatabase, unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(connect(self.database_target())))
        with transaction(self.db):
            for table in (*BUSINESS, *SETTINGS):
                columns = ", account_id INTEGER" if table == "handoffs" else ""
                self.db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, value TEXT{columns})")
                self.db.execute(f"INSERT INTO {table}(id, value) VALUES (1, 'preserve')")
            for identifier in (2,3):
                self.db.execute("INSERT INTO handoffs(id, value) VALUES (?, 'pending')", (identifier,))

    def test_two_migrations_preserve_history_and_rollback_removes_only_new_schema(self):
        self.assertEqual(rehearse(self.db)["handoffs"], 3)
        self.assertIsNone(self.db.execute("SELECT to_regclass('hubspot_deliveries')").fetchone()[0])
        from hubspot_delivery_store import migrate_delivery
        with transaction(self.db):
            migrate_delivery(self.db)
            self.db.execute("UPDATE accounts SET hubspot_company_id='42' WHERE id=1")
        self.assertEqual(rehearse(self.db)["accounts"],1)
        self.assertEqual(self.db.execute("SELECT hubspot_company_id FROM accounts").fetchone()[0],"42")

    def test_existing_row_change_is_detected_and_reverted(self):
        from hubspot_delivery_store import migrate_delivery
        def corrupt(db):
            migrate_delivery(db)
            db.execute("UPDATE credit_ledger SET value='changed' WHERE id=1")
        with patch("rehearse_r3_02.migrate_delivery", side_effect=corrupt), self.assertRaises(RehearsalFailure):
            rehearse(self.db)
        self.assertEqual(self.db.execute("SELECT value FROM credit_ledger").fetchone()[0], "preserve")

    def test_enrollment_backfill_would_fail_even_if_all_handoff_rows_were_preserved(self):
        from hubspot_delivery_store import migrate_delivery
        def enroll(db):
            migrate_delivery(db)
            db.execute("INSERT INTO hubspot_deliveries(handoff_id) VALUES (1)")
        with patch("rehearse_r3_02.migrate_delivery", side_effect=enroll), self.assertRaises(RehearsalFailure):
            rehearse(self.db)
        self.assertIsNone(self.db.execute("SELECT to_regclass('hubspot_deliveries')").fetchone()[0])
