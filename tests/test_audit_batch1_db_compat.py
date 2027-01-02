"""Focused regression tests for Batch 1 R1/R2 audit fixes (A-1, A-2, A-3, A-10)."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

from account_classification_store import SqlAccountClassificationStore, initialize_classification
from crm_store import connect, initialize
from source_run_store import _migrate_health_zero_records
from workflow_store import initialize as initialize_workflow
from workflow_store import pause_restricted_campaign_members, suppression_reason


class _RecordingPgConnection:
    """Offline SQL recorder simulating PostgreSQL dialect without starting PostgreSQL."""

    dialect = "postgresql"

    def __init__(self, real_db=None, constraint_rows=()):
        self.real_db = real_db
        self.constraint_rows = constraint_rows
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        if "FROM pg_constraint" in sql:
            cur = MagicMock()
            cur.fetchall.return_value = list(self.constraint_rows)
            return cur
        if "information_schema.tables" in sql:
            return self.real_db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", params,
            )
        if self.real_db is not None:
            adapted = sql.replace("FALSE", "0")
            return self.real_db.execute(adapted, params)
        return MagicMock()


class Batch1DbCompatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "batch1.sqlite3"
        initialize(self.db_path)
        self.now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a1_pending_review_uses_boolean_safe_suppressed_predicate(self):
        with closing(connect(self.db_path)) as db, db:
            initialize_workflow(db)
            initialize_classification(db)
            db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, "
                "type_rule, type_confidence, type_review_status, suppressed) "
                "VALUES ('k1', 'Open Assoc', 'open.org', 'open.org', 'Association', 'org_tld:association', 'low', 'pending', 0)"
            )
            db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, "
                "type_rule, type_confidence, type_review_status, suppressed) "
                "VALUES ('k2', 'Blocked Assoc', 'blocked.org', 'blocked.org', 'Association', 'org_tld:association', 'low', 'pending', 1)"
            )
            rows = SqlAccountClassificationStore(db).pending_review()
            self.assertEqual([r["domain"] for r in rows], ["open.org"])
            all_rows = SqlAccountClassificationStore(db).pending_review(include_suppressed=True)
            self.assertEqual([r["domain"] for r in all_rows], ["blocked.org", "open.org"])

            recorder = _RecordingPgConnection(real_db=db)
            pg_rows = SqlAccountClassificationStore(recorder).pending_review()
            self.assertEqual([r["domain"] for r in pg_rows], ["open.org"])
            select_sql = next(s for s, _ in recorder.statements if "type_review_status = 'pending'" in s)
            self.assertNotIn("COALESCE(a.suppressed, 0)", select_sql)
            self.assertIn("NOT COALESCE(a.suppressed, FALSE)", select_sql)

    def test_a2_health_constraint_migration_scopes_to_current_schema(self):
        recorder = _RecordingPgConnection(
            constraint_rows=[("source_health_events_kind_check", "CHECK (kind IN ('skipped', 'failed', 'low_yield'))")],
        )
        _migrate_health_zero_records(recorder)
        inspect_sql = next(s for s, _ in recorder.statements if "FROM pg_constraint" in s)
        self.assertIn("to_regclass('source_health_events')", inspect_sql)
        self.assertNotIn("t.relname = 'source_health_events'", inspect_sql)

    def test_a3_legacy_people_without_outreach_status_survives_suppression(self):
        legacy_path = Path(self.tmp.name) / "legacy.sqlite3"
        initialize(legacy_path)
        with closing(connect(legacy_path)) as db, db:
            db.execute("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY, email TEXT UNIQUE, name TEXT, role TEXT, timezone TEXT DEFAULT 'UTC'
                )
            """)
            db.execute("""
                CREATE TABLE suppression (
                    id INTEGER PRIMARY KEY, kind TEXT, value TEXT, reason TEXT, source TEXT, reason_note TEXT,
                    created_by INTEGER, created_at TEXT, removed_at TEXT
                )
            """)
            db.execute("""
                CREATE TABLE audit_events (
                    id INTEGER PRIMARY KEY, actor_id INTEGER, account_id INTEGER, action TEXT, details TEXT, created_at TEXT
                )
            """)
            db.execute("""
                CREATE TABLE audit_log (
                    id INTEGER PRIMARY KEY, user_id INTEGER, action TEXT, entity TEXT, entity_id TEXT,
                    "before" TEXT, "after" TEXT, at TEXT, at_verified INTEGER
                )
            """)
            db.execute("""
                CREATE TABLE people (
                    id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, name TEXT, email TEXT,
                    status TEXT NOT NULL DEFAULT 'new', do_not_contact INTEGER NOT NULL DEFAULT 0, deleted_at TEXT
                )
            """)
            db.execute("""
                CREATE TABLE campaign_members (
                    id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL, person_id INTEGER NOT NULL, status TEXT NOT NULL
                )
            """)
            db.execute("INSERT INTO users(id, email, name, role) VALUES (1, 'a@example.com', 'Admin', 'admin')")
            acc_id = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, organization_type) "
                "VALUES ('leg-1', 'Legacy Org', 'legacy.org', 'Corporate')"
            ).lastrowid
            p_dnc = db.execute(
                "INSERT INTO people(account_id, name, email, status, do_not_contact) VALUES (?, 'Pat', 'pat@legacy.org', 'do_not_contact', 0)",
                (acc_id,),
            ).lastrowid
            p_ok = db.execute(
                "INSERT INTO people(account_id, name, email, status, do_not_contact) VALUES (?, 'Sam', 'sam@legacy.org', 'new', 0)",
                (acc_id,),
            ).lastrowid
            db.execute("INSERT INTO campaign_members(id, campaign_id, person_id, status) VALUES (1, 10, ?, 'active')", (p_dnc,))
            db.execute("INSERT INTO campaign_members(id, campaign_id, person_id, status) VALUES (2, 10, ?, 'active')", (p_ok,))

            pause_restricted_campaign_members(db, self.now, actor_id=1)
            statuses = dict(db.execute("SELECT id, status FROM campaign_members").fetchall())
            self.assertEqual(statuses, {1: "paused", 2: "active"})
            self.assertTrue(suppression_reason(db, acc_id, p_dnc))
            self.assertIsNone(suppression_reason(db, acc_id, p_ok))

    def test_a10_magicmock_preserves_dialect_attribute_in_test_r203(self):
        src = (Path(__file__).resolve().parent / "test_r203_migration.py").read_text(encoding="utf-8")
        self.assertIn("failing_db.dialect = getattr(db, \"dialect\", \"sqlite\")", src)


if __name__ == "__main__":
    unittest.main()
