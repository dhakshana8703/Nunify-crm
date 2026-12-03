"""Focused R2-11 ownership-history migration and lifecycle checks."""

import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from account_merge_store import SqlAccountMergeStore
from app import create_app
from assignment_history_store import add_assignment, initialize_assignment_history
from crm_core.account_merge import apply_merge, plan_merge
from crm_core.record_deletion import delete_record
from crm_store import connect
from record_deletion_store import SqlRecordDeletion
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import audit, timestamp, transaction


class AssignmentHistoryMigrationTest(unittest.TestCase):
    def database_target(self):
        base = (Path(__file__).resolve().parents[1] / "instance").resolve()
        self.folder = (base / f"r211-history-{uuid4().hex}").resolve()
        self.assertEqual(self.folder.parent, base)
        self.folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.folder, True)
        return self.folder / "history.sqlite3"

    def setUp(self):
        self.database = self.database_target()
        create_app(self.database, demo=True)
        with closing(connect(self.database, read_only=True)) as db:
            self.users = dict(db.execute("SELECT email, id FROM users"))

    def add_account(self, db, label):
        identity = f"{label}-{uuid4().hex}"
        return db.execute("""
            INSERT INTO accounts(identity_key, name, domain, organization_type)
            VALUES (?, ?, ?, 'Association')
        """, (identity, label, f"{identity}.example")).lastrowid

    def reset_history(self, db):
        db.execute("DROP TABLE assignments")
        db.execute("""DELETE FROM workflow_settings
                      WHERE key IN ('assignment_history_v1', 'assignment_history_v2')""")

    def periods(self, account_id):
        with closing(connect(self.database, read_only=True)) as db:
            return [tuple(row) for row in db.execute("""
                SELECT user_id, assigned_by, assigned_at, ended_at
                FROM assignments WHERE account_id = ? ORDER BY id
            """, (account_id,))]

    def migration_reviews(self):
        with closing(connect(self.database, read_only=True)) as db:
            value = db.execute("""SELECT value FROM workflow_settings
                                  WHERE key = 'assignment_history_v2_review'""").fetchone()
        return json.loads(value[0]) if value else []

    def test_v2_corrects_a_database_that_already_ran_v1_and_then_is_a_noop(self):
        first = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        changed = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        actor = self.users["manager@example.test"]
        original = self.users["riya@example.test"]
        final = self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            account = self.add_account(db, "Existing v1 history")
            db.execute("DELETE FROM workflow_settings WHERE key = 'assignment_history_v2'")
            self.assertTrue(db.execute("""SELECT 1 FROM workflow_settings
                                          WHERE key = 'assignment_history_v1'""").fetchone())
            db.execute("""INSERT INTO account_work(account_id, owner_id, stage, assigned_at)
                          VALUES (?, ?, 'working', ?)""", (account, final, timestamp(changed)))
            audit(db, actor, account, "assignment", {"owner_id": original}, first)
            audit(db, actor, account, "assignment", {"owner_id": final}, changed)
            add_assignment(db, account, original, None, "2026-01-01T00:00:00+00:00")
            preserved_id = db.execute("SELECT id FROM assignments WHERE account_id = ?", (account,)).fetchone()[0]

        create_app(self.database, demo=True)
        expected = [
            (original, None, "2026-01-01T00:00:00+00:00", timestamp(changed)),
            (final, actor, timestamp(changed), None),
        ]
        self.assertEqual(self.periods(account), expected)
        with closing(connect(self.database, read_only=True)) as db:
            before = [tuple(row) for row in db.execute("""
                SELECT id, account_id, user_id, assigned_by, assigned_at, ended_at
                FROM assignments ORDER BY id
            """)]
            self.assertTrue(db.execute("""SELECT 1 FROM workflow_settings
                                          WHERE key = 'assignment_history_v2'""").fetchone())
            self.assertEqual([row[0] for row in before if row[1] == account][0], preserved_id)

        create_app(self.database, demo=True)
        with closing(connect(self.database, read_only=True)) as db:
            after = [tuple(row) for row in db.execute("""
                SELECT id, account_id, user_id, assigned_by, assigned_at, ended_at
                FROM assignments ORDER BY id
            """)]
        self.assertEqual(after, before)

    def test_v2_preserves_hand_recorded_and_merge_origin_periods_with_ids(self):
        first = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        merged = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        actor = self.users["admin@example.test"]
        original = self.users["riya@example.test"]
        final = self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            survivor = self.add_account(db, "Preserved merge survivor")
            duplicate = self.add_account(db, "Preserved merge duplicate")
            db.execute("DELETE FROM workflow_settings WHERE key = 'assignment_history_v2'")
            db.execute("""INSERT INTO account_work(account_id, owner_id, stage, assigned_at)
                          VALUES (?, ?, 'working', ?)""", (survivor, final, timestamp(merged)))
            db.execute("INSERT INTO account_merges(from_id, to_id, merged_at) VALUES (?, ?, ?)",
                       (duplicate, survivor, timestamp(merged)))
            add_assignment(db, survivor, original, None, timestamp(first), timestamp(merged))
            add_assignment(db, survivor, final, actor, timestamp(merged))
            audit(db, actor, survivor, "assignment", {"owner_id": original}, first)
            expected = [tuple(row) for row in db.execute("""
                SELECT id, user_id, assigned_by, assigned_at, ended_at
                FROM assignments WHERE account_id = ? ORDER BY id
            """, (survivor,))]

        create_app(self.database, demo=True)
        with closing(connect(self.database, read_only=True)) as db:
            actual = [tuple(row) for row in db.execute("""
                SELECT id, user_id, assigned_by, assigned_at, ended_at
                FROM assignments WHERE account_id = ? ORDER BY id
            """, (survivor,))]
        self.assertEqual(actual, expected)

    def test_known_hand_recorded_boundary_is_preserved_and_reported_for_review(self):
        first = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        current = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        known_end = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
        original = self.users["riya@example.test"]
        final = self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            account = self.add_account(db, "Known hand boundary")
            db.execute("DELETE FROM workflow_settings WHERE key = 'assignment_history_v2'")
            db.execute("""INSERT INTO account_work(account_id, owner_id, stage, assigned_at)
                          VALUES (?, ?, 'working', ?)""", (account, final, timestamp(current)))
            add_assignment(db, account, original, None, timestamp(first), timestamp(known_end))
            expected = [tuple(row) for row in db.execute("""
                SELECT id, user_id, assigned_by, assigned_at, ended_at
                FROM assignments WHERE account_id = ?
            """, (account,))]

        create_app(self.database, demo=True)
        with closing(connect(self.database, read_only=True)) as db:
            actual = [tuple(row) for row in db.execute("""
                SELECT id, user_id, assigned_by, assigned_at, ended_at
                FROM assignments WHERE account_id = ?
            """, (account,))]
        self.assertEqual(actual, expected)
        self.assertEqual(self.migration_reviews(), [{
            "account_id": account,
            "period_ids": [expected[0][0]],
            "reason": "a hand-recorded or merge-origin period has a conflicting known boundary",
        }])

    def test_closed_current_period_and_impossible_retirement_are_reported_without_rewrite(self):
        retired = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        assigned = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        closed = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
        owner = self.users["riya@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            live = self.add_account(db, "Closed current owner")
            impossible = self.add_account(db, "Ownership after retirement")
            db.execute("DELETE FROM workflow_settings WHERE key = 'assignment_history_v2'")
            db.executemany("""INSERT INTO account_work(account_id, owner_id, stage, assigned_at)
                              VALUES (?, ?, 'working', ?)""", [
                (live, owner, timestamp(assigned)),
                (impossible, owner, timestamp(assigned)),
            ])
            db.execute("UPDATE accounts SET deleted_at = ? WHERE id = ?", (timestamp(retired), impossible))
            add_assignment(db, live, owner, None, timestamp(assigned), timestamp(closed))
            add_assignment(db, impossible, owner, None, timestamp(assigned))
            expected = [tuple(row) for row in db.execute("""
                SELECT id, account_id, user_id, assigned_by, assigned_at, ended_at
                FROM assignments WHERE account_id IN (?, ?) ORDER BY account_id, id
            """, (live, impossible))]

        create_app(self.database, demo=True)
        with closing(connect(self.database, read_only=True)) as db:
            actual = [tuple(row) for row in db.execute("""
                SELECT id, account_id, user_id, assigned_by, assigned_at, ended_at
                FROM assignments WHERE account_id IN (?, ?) ORDER BY account_id, id
            """, (live, impossible))]
        self.assertEqual(actual, expected)
        self.assertEqual(self.migration_reviews(), [
            {
                "account_id": live,
                "period_ids": [expected[0][0]],
                "reason": "the current owner's matching period is already closed",
            },
            {
                "account_id": impossible,
                "period_ids": [expected[1][0]],
                "reason": "retirement is not after an active ownership period start",
            },
        ])

    def test_ambiguous_timestamp_and_unassigned_active_period_are_not_fabricated(self):
        observed = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        later = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        actor = self.users["manager@example.test"]
        original = self.users["riya@example.test"]
        final = self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            ambiguous = self.add_account(db, "Unknown final start")
            unassigned = self.add_account(db, "Unassigned audit only")
            conflicted = self.add_account(db, "Unassigned saved active period")
            db.execute("DELETE FROM workflow_settings WHERE key = 'assignment_history_v2'")
            db.execute("""INSERT INTO account_work(account_id, owner_id, stage, assigned_at)
                          VALUES (?, ?, 'working', 'not-a-timestamp')""", (ambiguous, final))
            audit(db, actor, ambiguous, "assignment", {"owner_id": original}, observed)
            audit(db, actor, ambiguous, "assignment", {"owner_id": original}, later)
            audit(db, actor, unassigned, "assignment", {"owner_id": original}, observed)
            add_assignment(db, conflicted, original, actor, timestamp(observed))
            conflicted_id = db.execute("SELECT id FROM assignments WHERE account_id = ?", (conflicted,)).fetchone()[0]

        create_app(self.database, demo=True)
        self.assertEqual(self.periods(ambiguous), [(final, None, None, None)])
        self.assertEqual(self.periods(unassigned), [])
        self.assertEqual(self.periods(conflicted), [(original, actor, timestamp(observed), None)])
        self.assertEqual(self.migration_reviews(), [{
            "account_id": conflicted,
            "period_ids": [conflicted_id],
            "reason": "active period exists for a currently unassigned account",
        }])

    def test_conflicting_later_audit_cannot_create_backward_or_overlapping_periods(self):
        first = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        saved = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
        conflicting = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
        retired = datetime(2026, 12, 3, 8, tzinfo=timezone.utc)
        actor = self.users["manager@example.test"]
        original = self.users["riya@example.test"]
        final = self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            account = self.add_account(db, "Conflicting saved order")
            self.reset_history(db)
            db.execute("""INSERT INTO account_work(account_id, owner_id, stage, assigned_at)
                          VALUES (?, ?, 'working', ?)""", (account, final, timestamp(saved)))
            audit(db, actor, account, "assignment", {"owner_id": original}, first)
            audit(db, actor, account, "assignment", {"owner_id": original}, conflicting)
            db.execute("UPDATE accounts SET deleted_at = ? WHERE id = ?", (timestamp(retired), account))

        create_app(self.database, demo=True)
        self.assertEqual(self.periods(account), [
            (original, actor, timestamp(first), timestamp(saved)),
            (final, None, timestamp(saved), timestamp(retired)),
        ])

    def test_retired_account_keeps_its_known_final_owner_interval(self):
        first = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        changed = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        retired = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
        actor = self.users["manager@example.test"]
        original = self.users["riya@example.test"]
        final = self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            account = self.add_account(db, "Retired ownership")
            self.reset_history(db)
            db.execute("""INSERT INTO account_work(account_id, owner_id, stage, assigned_at)
                          VALUES (?, ?, 'working', ?)""", (account, final, timestamp(changed)))
            audit(db, actor, account, "assignment", {"owner_id": original}, first)
            db.execute("UPDATE accounts SET deleted_at = ? WHERE id = ?", (timestamp(retired), account))

        create_app(self.database, demo=True)
        self.assertEqual(self.periods(account), [
            (original, actor, timestamp(first), timestamp(changed)),
            (final, None, timestamp(changed), timestamp(retired)),
        ])

    def test_pre_history_merge_does_not_invent_survivor_assignment_history(self):
        first = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        merged = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        actor = self.users["manager@example.test"]
        old_owner = self.users["riya@example.test"]
        new_owner = self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            survivor = self.add_account(db, "Merge survivor")
            duplicate = self.add_account(db, "Merge duplicate")
            self.reset_history(db)
            db.execute("""INSERT INTO account_work(account_id, owner_id, assigned_at)
                          VALUES (?, ?, ?)""", (duplicate, old_owner, timestamp(first)))
            db.execute("""INSERT INTO account_work(account_id, owner_id, assigned_at)
                          VALUES (?, ?, ?)""", (survivor, new_owner, timestamp(first)))
            db.execute("INSERT INTO account_merges(from_id, to_id, merged_at) VALUES (?, ?, ?)",
                       (duplicate, survivor, timestamp(merged)))
            # This is indistinguishable from a survivor event after old merge
            # code repointed the duplicate's audit rows.
            audit(db, actor, survivor, "assignment", {"owner_id": old_owner}, first)
            audit(db, actor, survivor, "assignment", {"owner_id": old_owner}, merged)

        # account_work is the remaining unambiguous source. Its stored start is
        # preserved exactly rather than inventing a merge-time assignment.
        expected_survivor = [(new_owner, None, timestamp(first), None)]
        expected_duplicate = [(old_owner, None, timestamp(first), timestamp(merged))]
        for _ in range(2):
            create_app(self.database, demo=True)
            self.assertEqual(self.periods(survivor), expected_survivor)
            self.assertEqual(self.periods(duplicate), expected_duplicate)

    def test_missing_actor_becomes_null(self):
        first = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        with closing(connect(self.database)) as db, transaction(db):
            missing_actor_account = self.add_account(db, "Missing actor")
            owner = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()[0]
            self.reset_history(db)
            db.execute("""INSERT INTO account_work(account_id, owner_id, assigned_at)
                           VALUES (?, ?, ?)""", (missing_actor_account, owner, timestamp(first)))

        # Simulate an old audit row whose actor no longer exists. Foreign keys
        # prevent creating this state today, but the migration must tolerate it.
        with closing(sqlite3.connect(self.database)) as legacy:
            legacy.execute("PRAGMA foreign_keys = OFF")
            legacy.execute("""INSERT INTO audit_events(actor_id, account_id, action, details, created_at)
                              VALUES (?, ?, 'assignment', ?, ?)""",
                           (999999, missing_actor_account, json.dumps({"owner_id": owner}), timestamp(first)))

        with closing(connect(self.database)) as db, transaction(db):
            initialize_assignment_history(db)

        self.assertEqual(self.periods(missing_actor_account), [(owner, None, timestamp(first), None)])

    def test_boolean_owner_is_ignored(self):
        first = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        saved = datetime(2026, 12, 2, 9, tzinfo=timezone.utc)
        valid_actor = self.users["manager@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            boolean_owner_account = self.add_account(db, "Boolean owner")
            owner = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()[0]
            self.assertEqual(owner, 1)
            self.reset_history(db)
            db.execute("""INSERT INTO account_work(account_id, owner_id, assigned_at)
                           VALUES (?, ?, ?)""", (boolean_owner_account, owner, timestamp(saved)))
            audit(db, valid_actor, boolean_owner_account, "assignment", {"owner_id": True}, first)

        create_app(self.database, demo=True)
        self.assertEqual(self.periods(boolean_owner_account), [(owner, None, timestamp(saved), None)])

    def test_schema_foreign_keys_and_one_active_period_are_enforced(self):
        with closing(connect(self.database)) as db:
            columns = {row[1]: row for row in db.execute("PRAGMA table_info(assignments)")}
            self.assertEqual(set(columns), {"id", "account_id", "user_id", "assigned_by", "assigned_at", "ended_at"})
            self.assertEqual(columns["account_id"][3], 1)
            self.assertEqual(columns["user_id"][3], 1)
            self.assertEqual(columns["assigned_by"][3], 0)
            foreign_keys = {(row[3], row[2], row[4]) for row in db.execute("PRAGMA foreign_key_list(assignments)")}
            self.assertEqual(foreign_keys, {
                ("account_id", "accounts", "id"),
                ("user_id", "users", "id"),
                ("assigned_by", "users", "id"),
            })
            index_sql = db.execute("""SELECT sql FROM sqlite_master
                                      WHERE type = 'index' AND name = 'assignments_one_active'""").fetchone()[0]
            self.assertIn("WHERE ended_at IS NULL", index_sql)
            with transaction(db):
                account = self.add_account(db, "Unique active period")
                owner = self.users["riya@example.test"]
                add_assignment(db, account, owner, None, timestamp())
            with self.assertRaises(sqlite3.IntegrityError), transaction(db):
                add_assignment(db, account, owner, None, timestamp())

    def test_archive_and_merge_close_active_periods(self):
        observed = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
        actor = self.users["admin@example.test"]
        owner = self.users["riya@example.test"]
        with closing(connect(self.database)) as db, transaction(db):
            archived = self.add_account(db, "Archived account")
            survivor = self.add_account(db, "History survivor")
            duplicate = self.add_account(db, "History duplicate")
            db.executemany("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'working')", [
                (archived, owner), (duplicate, owner),
            ])
            add_assignment(db, archived, owner, actor, timestamp(datetime(2026, 12, 1, tzinfo=timezone.utc)))
            add_assignment(db, duplicate, owner, actor, timestamp(datetime(2026, 12, 1, tzinfo=timezone.utc)))

        with closing(connect(self.database)) as db, transaction(db):
            self.assertTrue(delete_record(SqlRecordDeletion(db), actor, archived, observed))
        self.assertEqual(self.periods(archived)[0][3], timestamp(observed))

        with closing(connect(self.database)) as db:
            store = SqlAccountMergeStore(db)
            plan = plan_merge(store, [survivor, duplicate], observed=observed)
            self.assertEqual(plan["conflicts"], [])
            with transaction(db):
                apply_merge(store, plan, actor_id=actor, observed=observed)
        self.assertEqual(self.periods(duplicate)[0][3], timestamp(observed))
        self.assertEqual(self.periods(survivor), [(owner, actor, timestamp(observed), None)])


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class PostgresAssignmentHistoryMigrationTest(PostgresDatabase, AssignmentHistoryMigrationTest):
    def test_missing_actor_becomes_null(self):
        first = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        with closing(connect(self.database)) as db, transaction(db):
            account = self.add_account(db, "Null actor")
            owner = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()[0]
            self.reset_history(db)
            db.execute("""INSERT INTO account_work(account_id, owner_id, assigned_at)
                          VALUES (?, ?, ?)""", (account, owner, timestamp(first)))
            # This disposable schema emulates a legacy row whose actor became
            # unavailable before the current NOT NULL constraint existed.
            db.execute("ALTER TABLE audit_events ALTER COLUMN actor_id DROP NOT NULL")
            db.execute("""INSERT INTO audit_events(actor_id, account_id, action, details, created_at)
                          VALUES (NULL, ?, 'assignment', ?, ?)""",
                       (account, json.dumps({"owner_id": owner}), timestamp(first)))
            initialize_assignment_history(db)

        self.assertEqual(self.periods(account), [(owner, None, timestamp(first), None)])

    def test_schema_foreign_keys_and_one_active_period_are_enforced(self):
        with closing(connect(self.database)) as db:
            columns = {row[1]: row for row in db.execute("PRAGMA table_info(assignments)")}
            self.assertEqual(set(columns), {"id", "account_id", "user_id", "assigned_by", "assigned_at", "ended_at"})
            foreign_keys = {
                tuple(row) for row in db.execute("""
                    SELECT a.attname, target.relname, target_column.attname
                    FROM pg_constraint constraint_row
                    JOIN pg_class source ON source.oid = constraint_row.conrelid
                    JOIN pg_attribute a ON a.attrelid = source.oid AND a.attnum = ANY(constraint_row.conkey)
                    JOIN pg_class target ON target.oid = constraint_row.confrelid
                    JOIN pg_attribute target_column ON target_column.attrelid = target.oid
                         AND target_column.attnum = ANY(constraint_row.confkey)
                    WHERE source.relname = 'assignments' AND constraint_row.contype = 'f'
                """)
            }
            self.assertEqual(foreign_keys, {
                ("account_id", "accounts", "id"),
                ("user_id", "users", "id"),
                ("assigned_by", "users", "id"),
            })
            index_sql = db.execute("""SELECT indexdef FROM pg_indexes
                                      WHERE schemaname = current_schema()
                                      AND indexname = 'assignments_one_active'""").fetchone()[0]
            self.assertIn("WHERE (ended_at IS NULL)", index_sql)
            with transaction(db):
                account = self.add_account(db, "Unique active period")
                owner = self.users["riya@example.test"]
                add_assignment(db, account, owner, None, timestamp())
            with self.assertRaises(sqlite3.IntegrityError), transaction(db):
                add_assignment(db, account, owner, None, timestamp())


if __name__ == "__main__":
    unittest.main()
