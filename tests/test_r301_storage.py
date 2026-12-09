"""Run the R3-01 storage contract against both CRM database adapters."""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet

import hubspot_store
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


NOW = datetime(2026, 12, 8, tzinfo=timezone.utc)
CATALOG = {"account_id": "101", "pipelines": [
    {"id": "sales", "label": "Sales", "stages": [{"id": "scheduled", "label": "Scheduled"}]}],
    "owners": [{"id": "889", "label": "Test owner"}]}


class HubSpotStorageTest(unittest.TestCase):
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance"
        folder.mkdir(exist_ok=True)
        path = folder / f"r301-storage-{uuid4().hex}.sqlite3"
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def setUp(self):
        self.db = connect(self.database_target())
        self.addCleanup(self.db.close)
        with transaction(self.db):
            self.db.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT, role TEXT, active INTEGER)")
            self.db.execute("""CREATE TABLE audit_events(id INTEGER PRIMARY KEY, actor_id INTEGER,
                account_id INTEGER, action TEXT, details TEXT, created_at TEXT)""")
            self.db.execute("""CREATE TABLE audit_log(id INTEGER PRIMARY KEY, user_id INTEGER, action TEXT,
                entity TEXT, entity_id TEXT, "before" JSON, "after" JSON, at TEXT, at_verified INTEGER)""")
            self.db.executemany("INSERT INTO users VALUES (?, ?, ?, 1)", [(1, "Pilot Admin", "admin"),
                (2, "Test AE", "ae"), (3, "Test SDR", "sdr"), (4, "Second AE", "ae")])
        self.vault = Fernet.generate_key()
        self.key = "test-only-bearer-that-must-never-be-returned"
        hubspot_store.initialize(self.db)
        self.store = hubspot_store.SqlHubSpotStore(self.db, encryption_key=self.vault)

    def configure(self):
        self.store.save_connection(0, self.key, CATALOG, 1, NOW)
        self.store.save_settings(1, "sales", "scheduled", "{account} - Outbound - {type}",
                                 {2: ("889", "India")}, 1, NOW)

    def test_repeat_migration_preserves_users_choices_and_ciphertext(self):
        original = [tuple(row) for row in self.db.execute("SELECT * FROM users ORDER BY id")]
        self.assertFalse(self.store.public_state()["connected"])
        self.assertEqual(self.store.public_state()["deal_template"], "{account} - Outbound - {type}")
        self.configure()
        state = self.store.public_state()
        self.assertEqual(state["aes"][0]["owner_id"], "")
        self.assertEqual(next(a for a in state["aes"] if a["id"] == 2)["region"], "India")
        ciphertext = self.db.execute("SELECT credential FROM hubspot_settings").fetchone()[0]
        self.assertNotIn(self.key, ciphertext)
        self.assertEqual(Fernet(self.vault).decrypt(ciphertext.encode()).decode(), self.key)
        self.assertEqual(self.store.stored_key(), self.key)
        hubspot_store.initialize(self.db)
        self.assertEqual(original, [tuple(row) for row in self.db.execute("SELECT * FROM users ORDER BY id")])
        self.assertEqual(state, self.store.public_state())
        for forbidden in [self.key, ciphertext]:
            self.assertNotIn(forbidden, json.dumps(state))
            self.assertFalse(any(forbidden in str(tuple(r)) for r in self.db.execute("SELECT * FROM audit_events")))
            self.assertFalse(any(forbidden in str(tuple(r)) for r in self.db.execute("SELECT * FROM audit_log")))
        self.assertEqual([row[0] for row in self.db.execute("SELECT action FROM audit_log ORDER BY id")],
                         ["hubspot_connection_verified", "hubspot_settings_saved"])

    def test_missing_invalid_and_wrong_vault_never_expose_key(self):
        self.configure()
        with patch.dict("os.environ", {"CRM_HUBSPOT_ENCRYPTION_KEY": ""}):
            for key in [None, b"invalid", Fernet.generate_key()]:
                with self.subTest(key_present=key is not None):
                    store = hubspot_store.SqlHubSpotStore(self.db, encryption_key=key)
                    with self.assertRaises(ValueError) as error:
                        store.stored_key()
                    self.assertNotIn(self.key, str(error.exception))
                    self.assertTrue(store.public_state()["connected"])

    def test_stale_or_peer_write_cannot_override_existing_key_or_choices(self):
        self.configure()
        self.store.record_properties(2, {"created": 12, "existing": 0}, 1, NOW)
        self.assertEqual(self.store.public_state()["property_result"], {"created": 12, "existing": 0})
        count = self.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
        for actor, revision in [(1, 2), (3, 3)]:
            with self.assertRaises((ValueError, PermissionError)):
                self.store.save_connection(revision, "changed", CATALOG, actor, NOW)
        self.assertEqual(self.store.stored_key(), self.key)
        self.assertEqual(self.store.public_state()["revision"], 3)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0], count)

    def test_invalid_mapping_rolls_back_and_archived_choices_are_removed(self):
        self.configure()
        for mappings in [{3: ("889", "India")}, {4: ("gone", "India")}]:
            with self.assertRaises(ValueError):
                self.store.save_settings(2, "sales", "scheduled", "{account}", mappings, 1, NOW)
            self.assertEqual(self.store.public_state()["revision"], 2)
        self.store.save_connection(2, self.key, CATALOG, 1, NOW)
        state = self.store.public_state()
        self.assertEqual(state["pipeline_id"], "sales")
        self.assertEqual(next(a for a in state["aes"] if a["id"] == 2)["owner_id"], "889")
        self.store.save_connection(3, self.key, CATALOG, 1, NOW)
        self.assertEqual(self.store.public_state(), dict(state, revision=4))
        self.store.save_connection(4, self.key, {"account_id": "101", "owners": [], "pipelines": []}, 1, NOW)
        state = self.store.public_state()
        self.assertEqual((state["pipeline_id"], state["stage_id"]), ("", ""))
        self.assertFalse(any(row["owner_id"] for row in state["aes"]))

    def test_cross_portal_replacement_clears_selections(self):
        self.configure()
        self.store.record_properties(2, {"created": 12, "existing": 0}, 1, NOW)
        self.store.save_connection(3, "different-key", dict(CATALOG, account_id="202"), 1, NOW)
        state = self.store.public_state()
        self.assertEqual(state["pipeline_id"], "")
        self.assertIsNone(state["property_result"])
        self.assertFalse(any(row["owner_id"] for row in state["aes"]))

    def test_last_property_check_survives_same_portal_retest_and_rotation(self):
        self.configure()
        counts = {"created": 9, "existing": 3}
        self.store.record_properties(2, counts, 1, NOW)
        self.store.save_connection(3, self.key, CATALOG, 1, NOW)
        self.assertEqual(self.store.public_state()["property_result"], counts)
        self.store.save_connection(4, "rotated-fixture-key", CATALOG, 1, NOW)
        self.assertEqual(self.store.public_state()["property_result"], counts)

    def test_each_ae_can_share_an_owner_while_retaining_its_own_region(self):
        self.configure()
        self.store.save_settings(2, "sales", "scheduled", "{account}",
                                 {2: ("889", "India"), 4: ("889", "US")}, 1, NOW)
        self.assertEqual({ae["id"]: (ae["owner_id"], ae["region"]) for ae in self.store.public_state()["aes"]},
                         {2: ("889", "India"), 4: ("889", "US")})


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to an isolated test database.")
class PostgresHubSpotStorageTest(PostgresDatabase, HubSpotStorageTest):
    pass
