"""Rehearse the additive outcome migration on a disposable PostgreSQL schema."""

from contextlib import closing
import unittest

from crm_store import connect
from handoff_reroute_store import migrate_reroutes
from hubspot_delivery_store import migrate_delivery
from hubspot_outcome_store import migrate_outcome_sync
from hubspot_sync_store import migrate_suppression_sync
from rehearse_r3_01 import BUSINESS, SETTINGS
from rehearse_r3_02 import _columns, _snapshot
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresR305MigrationTest(PostgresDatabase, unittest.TestCase):
    def test_replay_and_rollback_preserve_r304_rows_without_enrolling_handoffs(self):
        db = self.enterContext(closing(connect(self.database_target())))
        with transaction(db):
            for table in (*BUSINESS, *SETTINGS):
                account_id = ", account_id INTEGER" if table == "handoffs" else ""
                db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, value TEXT{account_id})")
                db.execute(f"INSERT INTO {table}(id,value) VALUES (1,'preserve')")
            migrate_delivery(db)
            migrate_reroutes(db)
            migrate_suppression_sync(db)
            db.execute("UPDATE hubspot_suppression_sync SET status='ok', added=23")
            db.execute("INSERT INTO hubspot_deliveries(handoff_id,portal,deal_id) VALUES (1,'99','42')")

        schema = db.execute("SELECT current_schema()").fetchone()[0]
        original_columns = _columns(db, schema)
        original_rows = _snapshot(db, schema, original_columns)
        db.execute("BEGIN")
        try:
            for _ in range(2):
                migrate_outcome_sync(db)
                self.assertEqual(set(_columns(db, schema)) - set(original_columns),
                                 {"handoff_deal_outcomes", "hubspot_outcome_sync"})
                self.assertEqual(_snapshot(db, schema, original_columns), original_rows)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM handoff_deal_outcomes").fetchone()[0], 0)
                self.assertEqual(tuple(db.execute("SELECT singleton,status FROM hubspot_outcome_sync").fetchone()),
                                 (1, "idle"))
        finally:
            db.rollback()
        self.assertEqual(_columns(db, schema), original_columns)
        self.assertEqual(_snapshot(db, schema, original_columns), original_rows)
