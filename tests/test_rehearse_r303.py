"""Verify additive R3-03 migration preserves all existing tables and handoffs on PostgreSQL."""
import unittest
from contextlib import closing
from unittest.mock import patch

from crm_store import connect
from handoff_reroute_store import migrate_reroutes
from hubspot_delivery_store import migrate_delivery
from rehearse_r3_01 import BUSINESS, SETTINGS
from rehearse_r3_02 import _columns, _snapshot
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresR303MigrationTest(PostgresDatabase, unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(connect(self.database_target())))
        with transaction(self.db):
            for table in (*BUSINESS, *SETTINGS):
                columns = ", account_id INTEGER" if table == "handoffs" else ""
                self.db.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, value TEXT{columns})")
                self.db.execute(f"INSERT INTO {table}(id, value) VALUES (1, 'preserve')")
            self.db.execute("INSERT INTO handoffs(id, value) VALUES (2, 'pending')")
            migrate_delivery(self.db)
            self.db.execute("INSERT INTO hubspot_deliveries(handoff_id, deal_id) VALUES (1, '9001')")

    @patch("hubspot_delivery_provider.HubSpotDeliveryProvider.session",
           side_effect=AssertionError("A migration must never start a HubSpot session."))
    def test_two_migrations_preserve_all_records_and_rollback_leaves_no_reroute_table(self, provider_session):
        self.db.execute("BEGIN")
        try:
            schema = self.db.execute("SELECT current_schema()").fetchone()[0]
            before_cols = _columns(self.db, schema)
            before_rows = _snapshot(self.db, schema, before_cols)
            for _ in range(2):
                migrate_reroutes(self.db)
                cols = _columns(self.db, schema)
                self.assertIn("handoff_reroutes", cols)
                self.assertEqual(_snapshot(self.db, schema, before_cols), before_rows)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM handoff_reroutes").fetchone()[0], 0)
        finally:
            self.db.rollback()
        self.assertIsNone(self.db.execute("SELECT to_regclass('handoff_reroutes')").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT deal_id FROM hubspot_deliveries WHERE handoff_id=1").fetchone()[0], "9001")
        provider_session.assert_not_called()
