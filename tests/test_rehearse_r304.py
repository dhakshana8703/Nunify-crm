"""Verify additive R3-04 migration preserves all existing records and rules on PostgreSQL."""
import unittest
from contextlib import closing
from unittest.mock import patch

from crm_store import connect
from handoff_reroute_store import migrate_reroutes
from hubspot_delivery_store import migrate_delivery
from hubspot_sync_store import migrate_suppression_sync
from rehearse_r3_01 import BUSINESS, SETTINGS
from rehearse_r3_02 import _columns, _snapshot
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresR304MigrationTest(PostgresDatabase, unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(connect(self.database_target())))
        with transaction(self.db):
            for table in (*BUSINESS, *SETTINGS):
                columns = ", account_id INTEGER" if table == "handoffs" else ""
                self.db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, value TEXT{columns})")
                self.db.execute(f"INSERT INTO {table}(id, value) VALUES (1, 'preserve')")
            migrate_delivery(self.db)
            migrate_reroutes(self.db)

    @patch("hubspot_sync_provider.HubSpotInboundProvider.session",
           side_effect=AssertionError("A migration must never start a HubSpot session."))
    def test_two_migrations_preserve_all_records_and_rollback_leaves_no_sync_table(self, provider_session):
        self.db.execute("BEGIN")
        try:
            schema = self.db.execute("SELECT current_schema()").fetchone()[0]
            before_cols = _columns(self.db, schema)
            before_rows = _snapshot(self.db, schema, before_cols)
            for _ in range(2):
                migrate_suppression_sync(self.db)
                cols = _columns(self.db, schema)
                self.assertIn("hubspot_suppression_sync", cols)
                self.assertEqual(_snapshot(self.db, schema, before_cols), before_rows)
        finally:
            self.db.rollback()
        self.assertIsNone(self.db.execute("SELECT to_regclass('hubspot_suppression_sync')").fetchone()[0])
        provider_session.assert_not_called()
