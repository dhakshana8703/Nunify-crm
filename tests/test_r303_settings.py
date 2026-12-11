"""R303-1a. Exercise fallback selection with the shipped SQL adapter and no provider."""

import unittest

from crm_core.hubspot import HubSpotSettings
import test_r301_storage as storage
from test_postgres_pilot import PostgresDatabase, TEST_URL


class DefaultAESettingsTest(unittest.TestCase):
    database_target = storage.HubSpotStorageTest.database_target
    configure = storage.HubSpotStorageTest.configure

    def setUp(self):
        storage.HubSpotStorageTest.setUp(self)
        self.db.execute("CREATE TABLE workflow_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.db.commit()
        self.configure()
        self.app = HubSpotSettings(self.store, None, "101")
        self.admin = {"id": 1, "role": "admin", "active": True}

    def test_save_reopen_and_clear_without_provider(self):
        self.app.default_ae(self.admin, 2, 2, storage.NOW)
        self.assertEqual(storage.hubspot_store.SqlHubSpotStore(self.db).default_ae_id(), 2)
        with self.assertRaises(ValueError):
            self.app.default_ae(self.admin, 2, None, storage.NOW)
        self.app.default_ae(self.admin, 3, None, storage.NOW)
        self.assertIsNone(self.store.default_ae_id())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM audit_log WHERE action='hubspot_default_ae_saved'").fetchone()[0], 2)

    def test_unmapped_inactive_and_nonadmin_writes_are_rejected(self):
        for invalid in (3, 4, 999):
            with self.assertRaises(ValueError):
                self.app.default_ae(self.admin, 2, invalid, storage.NOW)
        with self.assertRaises(PermissionError):
            self.app.default_ae({"role": "manager", "id": 3}, 2, 2, storage.NOW)
        self.db.execute("UPDATE users SET active=0 WHERE id=2")
        self.db.commit()
        with self.assertRaises(ValueError):
            self.store.save_default_ae(2, 2, 1, storage.NOW)
        self.assertIsNone(self.store.default_ae_id())
        self.assertEqual(self.store.public_state()["revision"], 2)


@unittest.skipUnless(TEST_URL, "An isolated PostgreSQL test database is required.")
class PostgresDefaultAESettingsTest(PostgresDatabase, DefaultAESettingsTest):
    pass
