import shutil
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import create_app
from assignment_store import SqlAssignmentStore
from crm_core.assignment import AssignmentBlocked, AssignmentChange, StaleAssignment, round_robin_plan
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import timestamp, transaction


NOW = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)


class RoundRobinHardeningTest(unittest.TestCase):
    def account(self, **overrides):
        row = {
            "id": 31,
            "revision": 2,
            "owner_id": None,
            "stage": "qualified",
            "region": "Europe",
            "organization_type": "Association",
        }
        row.update(overrides)
        return row

    def test_non_qualified_account_is_rejected_before_allocation(self):
        for account in (self.account(stage="discovered"), self.account()):
            if account["stage"] == "qualified":
                del account["stage"]
            with self.subTest(account=account), self.assertRaisesRegex(AssignmentBlocked, "qualified"):
                round_robin_plan(
                    [{"id": 7, "account_count": 0}],
                    [(account, 2)], [7], 5, lambda _account_id: None,
                )

    def test_signed_region_and_organization_type_are_enforced(self):
        reps = [{"id": 7, "account_count": 0}]
        matching = [(self.account(), 2)]
        groups, unallocated, _snapshot = round_robin_plan(
            reps, matching, [7], 5, lambda _account_id: None,
            region="europe", organization_type="association",
        )
        self.assertEqual(([row["id"] for row in groups[0]["accounts"]], unallocated), ([31], 0))

        for rules in ({"region": "US"}, {"organization_type": "Corporate"}):
            with self.subTest(rules=rules), self.assertRaisesRegex(AssignmentBlocked, "no longer matches"):
                round_robin_plan(
                    reps, matching, [7], 5, lambda _account_id: None, **rules,
                )


class SqlAssignmentHardeningTest(unittest.TestCase):
    def database_target(self):
        self.folder = Path(__file__).resolve().parents[1] / "instance" / f"r211-core-{uuid4().hex}"
        self.folder.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.folder, True)
        return self.folder / "test.sqlite3"

    def setUp(self):
        self.database = self.database_target()
        create_app(self.database, demo=True)
        with closing(connect(self.database)) as db, db:
            self.users = dict(db.execute("SELECT email, id FROM users"))
            self.account_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('r211-atomic', 'R2-11 Atomic', 'r211-atomic.example', 'Association')
            """).lastrowid
            self.riya = self.users["riya@example.test"]
            self.jordan = self.users["jordan@example.test"]
            self.manager = self.users["manager@example.test"]
            db.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'qualified', 1, '2026-12-02T09:00:00+00:00')
            """, (self.account_id, self.riya))
            db.execute("""
                INSERT INTO assignments(account_id, user_id, assigned_by, assigned_at)
                VALUES (?, ?, ?, '2026-12-02T09:00:00+00:00')
            """, (self.account_id, self.riya, self.manager))
            self.task_id = db.execute("""
                INSERT INTO tasks(account_id, owner_id, title, due_on, status)
                VALUES (?, ?, 'Follow up', '2026-12-04', 'open')
            """, (self.account_id, self.riya)).lastrowid

    def change(self, *, revision=2):
        return AssignmentChange(
            account_id=self.account_id,
            previous_owner_id=self.riya,
            owner_id=self.jordan,
            actor_id=self.manager,
            stage="qualified",
            revision=revision,
            changed_at=NOW,
            method="manual",
        )

    def snapshot(self, db):
        work = tuple(db.execute(
            "SELECT owner_id, stage, revision, assigned_at FROM account_work WHERE account_id = ?",
            (self.account_id,),
        ).fetchone())
        periods = [tuple(row) for row in db.execute(
            "SELECT user_id, assigned_by, assigned_at, ended_at FROM assignments WHERE account_id = ? ORDER BY id",
            (self.account_id,),
        )]
        task_owner = db.execute("SELECT owner_id FROM tasks WHERE id = ?", (self.task_id,)).fetchone()[0]
        audits = db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE account_id = ? AND action = 'assignment'",
            (self.account_id,),
        ).fetchone()[0]
        return work, periods, task_owner, audits

    def test_stale_revision_is_rejected_before_history_tasks_or_audit(self):
        with closing(connect(self.database)) as db:
            before = self.snapshot(db)
            with self.assertRaisesRegex(StaleAssignment, "changed while this form was open"):
                with transaction(db):
                    SqlAssignmentStore(db).save(self.change(revision=1))
            self.assertEqual(self.snapshot(db), before)

    def test_late_audit_failure_rolls_back_work_history_and_task_owner(self):
        with closing(connect(self.database)) as db:
            before = self.snapshot(db)
            with patch("assignment_store.audit", side_effect=RuntimeError("forced audit failure")):
                with self.assertRaisesRegex(RuntimeError, "forced audit failure"):
                    with transaction(db):
                        SqlAssignmentStore(db).save(self.change())
            self.assertEqual(self.snapshot(db), before)

    def test_fresh_revision_commits_work_history_task_and_audit_once(self):
        with closing(connect(self.database)) as db:
            with transaction(db):
                SqlAssignmentStore(db).save(self.change())
            work, periods, task_owner, audits = self.snapshot(db)
        self.assertEqual((work[0], work[1], work[2]), (self.jordan, "qualified", 2))
        self.assertEqual([(row[0], row[3] is None) for row in periods], [(self.riya, False), (self.jordan, True)])
        self.assertEqual(task_owner, self.jordan)
        self.assertEqual(audits, 1)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class PostgresSqlAssignmentHardeningTest(PostgresDatabase, SqlAssignmentHardeningTest):
    pass


if __name__ == "__main__":
    unittest.main()
