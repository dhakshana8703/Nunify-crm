import json
import sqlite3
import unittest
from unittest.mock import patch

from audit_log_store import initialize_audit_log
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import audit, transaction


class AuditIntegrityTest(unittest.TestCase):
    def database_target(self):
        return None

    def setUp(self):
        target = self.database_target()
        if target:
            self.db = connect(target)
        else:
            self.db = sqlite3.connect(":memory:")
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA foreign_keys = ON")
        self.addCleanup(self.db.close)
        with transaction(self.db):
            self.db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            self.db.execute("INSERT INTO users(id) VALUES (1)")
            self.db.execute("""CREATE TABLE audit_events (id INTEGER PRIMARY KEY, actor_id INTEGER NOT NULL,
                             account_id INTEGER, action TEXT NOT NULL, details TEXT NOT NULL, created_at TEXT NOT NULL)""")

    def history(self):
        return [tuple(r) for r in self.db.execute("""SELECT id, entity_id, at, at_verified
                                                    FROM audit_log ORDER BY id""").fetchall()]

    def legacy_log(self):
        self.db.execute("""CREATE TABLE audit_log (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
            action TEXT NOT NULL, entity TEXT NOT NULL, entity_id TEXT, "before" JSON, "after" JSON, at TEXT NOT NULL)""")

    def test_upgrade_repairs_offsets_preserves_unknowns_and_historical_entity_then_repeats(self):
        offset = "2026-12-02T00:30:00+05:30"
        naive = "2026-12-02T09:30:00"
        with transaction(self.db):
            self.legacy_log()
            for event_id, date in [(11, offset), (12, naive), (13, "unknown"), (14, "2026-12-01T20:59:58Z")]:
                self.db.execute("""INSERT INTO audit_events VALUES (?,1,9,'assignment','{}',?)""", (event_id, date))
            self.db.execute("""INSERT INTO audit_log (id,user_id,action,entity,entity_id,at)
                               VALUES (11,1,'assignment','account','7',?)""", (offset,))
            initialize_audit_log(self.db)
        expected = [(11,"7","2026-12-01T19:00:00.000000+00:00",1), (12,"9",naive,0),
                    (13,"9","unknown",0), (14,"9","2026-12-01T20:59:58.000000+00:00",1)]
        self.assertEqual(self.history(), expected)
        with transaction(self.db):
            initialize_audit_log(self.db)
        self.assertEqual(self.history(), expected)
        self.assertEqual(self.db.execute("SELECT created_at FROM audit_events WHERE id=11").fetchone()[0], offset)

    def test_merge_snapshots_preserve_counts_and_ownership_without_copying_private_payloads(self):
        allocations = [{"account_id": 7, "owner_id": 2, "stage":"working", "private_note":"fixture-secret"}]
        qualifications = [{"account_id": 7, "score": 65, "signals":"fixture-secret"}]
        with transaction(self.db):
            initialize_audit_log(self.db)
            audit(self.db, 1, 9, "account_merge", {"from_ids":[7], "to_id":9, "allocations_before":allocations,
                "qualifications_before":qualifications, "counts":{"people":3, "unknown":"fixture-secret"}})
        row = self.db.execute('SELECT CAST("before" AS TEXT), CAST("after" AS TEXT) FROM audit_log').fetchone()
        self.assertEqual(json.loads(row[0]), {"from_ids":[7], "allocations_before":[{"account_id":7,"owner_id":2,"stage":"working"}],
                                              "qualifications_before":[{"account_id":7,"score":65}]})
        self.assertEqual(json.loads(row[1]), {"to_id":9, "counts":{"people":3}})

    def test_upgrade_cleans_nested_old_snapshots_and_refuses_nested_scalar_values(self):
        at = "2026-01-01T00:00:00+00:00"
        with transaction(self.db):
            self.legacy_log()
            before = {"qualifications_before":[{"account_id":6,"score":61,"signals":{"token":"fixture-secret"}}]}
            self.db.execute("""INSERT INTO audit_log VALUES (4,1,'account_merge','account','1',?,NULL,?)""",
                            (json.dumps(before), at))
            self.db.execute("""INSERT INTO audit_events VALUES (5,1,NULL,'source_key_rotated',?,?)""",
                            (json.dumps({"source":"example","after":{"key_active":{"token":"fixture-secret"}}}), at))
            initialize_audit_log(self.db)
        rows = self.db.execute('SELECT CAST("before" AS TEXT), CAST("after" AS TEXT) FROM audit_log ORDER BY id').fetchall()
        self.assertEqual(json.loads(rows[0][0]), {"qualifications_before":[{"account_id":6, "score":61}]})
        self.assertIsNone(rows[1][1])

    def test_malformed_historical_snapshot_has_no_payload_even_if_timestamp_is_already_canonical(self):
        with transaction(self.db):
            self.legacy_log()
            for event_id, payload in enumerate((["fixture-secret"], "fixture-secret", None), 4):
                self.db.execute("""INSERT INTO audit_log VALUES (?,1,'source_key_rotated','source','demo',NULL,?,
                                   '2026-01-01T00:00:00.000000+00:00')""", (event_id, json.dumps(payload)))
            initialize_audit_log(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM audit_log WHERE "after" IS NULL').fetchone()[0], 3)

    def test_incompatible_existing_event_rolls_back_the_entire_upgrade(self):
        with transaction(self.db):
            self.legacy_log()
            self.db.execute("""INSERT INTO audit_events VALUES (9,1,7,'assignment','{}','2026-01-01T00:00:00Z')""")
            self.db.execute("""INSERT INTO audit_log VALUES (9,1,'account_deleted','account','7',NULL,NULL,
                               '2026-01-01T00:00:00Z')""")
        with self.assertRaisesRegex(ValueError, "9"), transaction(self.db):
            initialize_audit_log(self.db)
        self.assertNotIn("at_verified", [r["name"] for r in self.db.execute("PRAGMA table_info(audit_log)")])
        self.assertEqual(self.db.execute("SELECT at FROM audit_log").fetchone()[0], "2026-01-01T00:00:00Z")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0], 1)

    def test_backfill_spans_batch_boundary_once(self):
        with transaction(self.db), patch("audit_log_store.BATCH_SIZE", 2):
            self.db.executemany("""INSERT INTO audit_events(id,actor_id,action,details,created_at)
                VALUES (?,1,'account_csv_export','{}','2026-01-01T00:00:00Z')""", [(1,), (2,), (3,)])
            initialize_audit_log(self.db)
            initialize_audit_log(self.db)
        self.assertEqual([r[0] for r in self.history()], [1, 2, 3])

    def test_audit_id_collision_rolls_back_business_action_and_source_event(self):
        with transaction(self.db):
            initialize_audit_log(self.db)
            self.db.execute("""INSERT INTO audit_log (id,user_id,action,entity,entity_id,at)
                               VALUES (1,1,'assignment','account','7','2026-12-01T00:00:00.000000+00:00')""")
        with self.assertRaises(sqlite3.IntegrityError), transaction(self.db):
            self.db.execute("INSERT INTO users(id) VALUES (2)")
            audit(self.db, 1, None, "account_csv_export", {"scope":"all", "rows":2})
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT entity_id FROM audit_log").fetchone()[0], "7")


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class PostgresAuditIntegrityTest(PostgresDatabase, AuditIntegrityTest):
    pass
