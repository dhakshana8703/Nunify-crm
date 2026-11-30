"""Task metadata on both write paths and during a legacy database upgrade."""

import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from activity_store import SqlActivityStore
from app import create_app
from crm_core.activity import ActivitySubmission, record_activity
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from work_store import SqlWorkStore
from workflow_store import audit, timestamp, transaction


NOW = datetime(2026, 11, 30, 11, tzinfo=timezone.utc)
DUE_DAY = "2026-12-01"
DUE_AT = "2026-12-01T00:00:00+05:30"
METADATA = ("kind", "note", "due_at", "created_at", "completed_at")


class TaskMetadataTest(unittest.TestCase):
    def database_target(self):
        directory = Path(__file__).resolve().parents[1] / "instance" / f"r204-tasks-{uuid4().hex}"
        directory.mkdir(parents=True)
        self.addCleanup(self.clean_directory, directory)
        return directory / "crm.sqlite3"

    @staticmethod
    def clean_directory(directory):
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()

    def setUp(self):
        self.database = self.database_target()
        create_app(self.database, demo=True)
        with closing(connect(self.database)) as db, transaction(db):
            self.owner = self.user(db, "riya")
            self.next_owner = self.user(db, "jordan")
            self.manager = self.user(db, "manager")
            self.account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain)
                VALUES ('task-fixture', 'Task Fixture', 'task.example')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'assigned')",
                       (self.account, self.owner))
            self.person = db.execute("INSERT INTO people(account_id, name) VALUES (?, 'Fixture contact')",
                                     (self.account,)).lastrowid

    @staticmethod
    def user(db, name):
        return db.execute("SELECT id FROM users WHERE email = ?", (f"{name}@example.test",)).fetchone()[0]

    def insert_legacy_task(self, db, title, *, activity_id=None, status="open"):
        return db.execute("""
            INSERT INTO tasks(account_id, person_id, owner_id, activity_id, title, due_on, status, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (self.account, self.person, self.owner, activity_id, title, DUE_DAY, status, self.owner)).lastrowid

    def test_r2041_upgrade_backfills_known_evidence_and_preserves_old_tasks(self):
        with closing(connect(self.database)) as db, transaction(db):
            columns = {column[1] for column in db.execute("PRAGMA table_info(tasks)")}
            for column in METADATA:
                if column in columns:
                    db.execute(f"ALTER TABLE tasks DROP COLUMN {column}")
            activity = db.execute("""
                INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note, occurred_at)
                VALUES (?, ?, ?, 'email', 'replied', 'inbound', 'Linked activity context', ?)
            """, (self.account, self.person, self.owner, timestamp(NOW))).lastrowid
            linked = self.insert_legacy_task(db, "Linked", activity_id=activity)
            manual = self.insert_legacy_task(db, "Manual")
            archived = self.insert_legacy_task(db, "Completed without date", status="done")
            db.execute("INSERT INTO audit_events(actor_id, account_id, action, details, created_at) VALUES (?,?,?,?,?)",
                       (self.owner, self.account, "task_created", "legacy payload", timestamp(NOW)))
            db.execute("INSERT INTO audit_events(actor_id, account_id, action, details, created_at) VALUES (?,?,?,?,?)",
                       (self.owner, self.account, "task_created", f'{{"task_id": {manual}}}', "2026-11-30"))
            audited_at = NOW + timedelta(hours=1)
            audit(db, self.owner, self.account, "task_created", {"task_id": manual}, audited_at)

        for _ in range(2):
            create_app(self.database)
            with closing(connect(self.database, read_only=True)) as db:
                rows = list(db.execute("""
                    SELECT id, activity_id, owner_id, person_id, due_on, status, kind, note,
                           due_at, created_at, completed_at FROM tasks ORDER BY id
                """))
                self.assertEqual([tuple(row) for row in rows], [
                    (linked, activity, self.owner, self.person, DUE_DAY, "open", "email", "Linked activity context",
                     DUE_AT, timestamp(NOW), None),
                    (manual, None, self.owner, self.person, DUE_DAY, "open", "other", "",
                     DUE_AT, timestamp(audited_at), None),
                    (archived, None, self.owner, self.person, DUE_DAY, "done", "other", "",
                     DUE_AT, None, None),
                ])

    def test_r2041_write_paths_store_metadata_and_first_completion_time(self):
        with closing(connect(self.database)) as db, transaction(db):
            store = SqlWorkStore(db)
            task = {"account_id": self.account, "person_id": self.person, "owner_id": self.owner,
                    "title": "Research", "due_on": DUE_DAY, "actor_id": self.owner, "key": "manual",
                    "request_hash": "fixture", "kind": "research", "note": "Task context", "due_at": DUE_AT}
            store.save_task(task, NOW)
            account = {"id": self.account, "owner_id": self.owner, "owner_timezone": "Asia/Kolkata",
                       "revision": 0, "stage": "assigned"}
            submission = ActivitySubmission(actor_id=self.owner, actor_timezone="Asia/Kolkata", revision=0,
                                            key="linked", channel="call", outcome="connected", note="Call context",
                                            person_key=str(self.person), due_on=DUE_DAY, due_tomorrow=False,
                                            next_step="Call again")
            self.assertTrue(record_activity(SqlActivityStore(db), account, submission, NOW))
            self.assertFalse(record_activity(SqlActivityStore(db), account, submission, NOW))
            rows = list(db.execute("SELECT id, kind, note, due_at, created_at, activity_id FROM tasks ORDER BY id"))
            self.assertEqual([tuple(row)[1:5] for row in rows], [
                ("research", "Task context", DUE_AT, timestamp(NOW)),
                ("call", "Call context", DUE_AT, timestamp(NOW)),
            ])
            self.assertIsNone(rows[0]["activity_id"])
            self.assertIsNotNone(rows[1]["activity_id"])
            task_id = rows[0]["id"]
            store.snooze_task(task_id, "2026-12-02", "2026-12-02T00:00:00+05:30")
            completed = NOW + timedelta(hours=2)
            store.complete_task(task_id, completed)
            store.complete_task(task_id, completed + timedelta(hours=1))
            store.snooze_task(task_id, "2026-12-03", "2026-12-03T00:00:00+05:30")
            row = store.task(task_id)
            self.assertEqual((row["due_on"], row["due_at"], row["status"], row["completed_at"]),
                             ("2026-12-02", "2026-12-02T00:00:00+05:30", "done", timestamp(completed)))

        with closing(connect(self.database)) as db, self.assertRaises(sqlite3.IntegrityError), transaction(db):
            db.execute("UPDATE tasks SET kind = 'unrecognized'")

    def test_r2043_individual_task_transfer_persists_audit_and_leaves_company_owner(self):
        with closing(connect(self.database)) as db, transaction(db):
            task_id = self.insert_legacy_task(db, "Transfer")
            store = SqlWorkStore(db)
            self.assertIsNone(store.task_assignee(self.manager))
            self.assertEqual(store.task_assignee(self.next_owner)["id"], self.next_owner)
            store.reassign_task(store.task(task_id), self.next_owner, self.manager, NOW)
            self.assertEqual(store.task(task_id)["owner_id"], self.next_owner)
            current = db.execute("SELECT owner_id FROM account_work WHERE account_id = ?", (self.account,)).fetchone()
            self.assertEqual(current["owner_id"], self.owner)
            event = db.execute("SELECT actor_id, created_at FROM audit_events WHERE action = 'task_reassigned'").fetchone()
            self.assertEqual(tuple(event), (self.manager, timestamp(NOW)))


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run task storage tests on disposable PostgreSQL.")
class PostgresTaskMetadataTest(PostgresDatabase, TaskMetadataTest):
    pass
