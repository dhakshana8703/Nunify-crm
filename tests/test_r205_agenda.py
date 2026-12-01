import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_core.agenda import delegated_followups, queue_items
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from work_store import SqlWorkStore
from workflow_store import account_rows, timestamp, transaction


NOW = datetime(2027, 10, 30, 22, tzinfo=timezone.utc)
LOCAL_DAY = date(2027, 10, 31)
ZONE = "Asia/Kolkata"


class TodayAgendaTest(unittest.TestCase):
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r205-agenda-{uuid4().hex}"
        folder.mkdir(parents=True)
        self.addCleanup(folder.rmdir)
        path = folder / "crm.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            self.addCleanup(path.with_name(path.name + suffix).unlink, missing_ok=True)
        return path

    def setUp(self):
        self.database = self.database_target()
        create_app(self.database, demo=True)
        self.db = connect(self.database)
        self.addCleanup(self.db.close)
        self.owner = self.db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
        self.peer = self.db.execute("SELECT id FROM users WHERE email = 'jordan@example.test'").fetchone()[0]
        self.store = SqlWorkStore(self.db)

    def account(self, key, *, next_event=None, assigned=NOW - timedelta(days=40)):
        account_id = self.db.execute("""
            INSERT INTO accounts(identity_key, name, domain) VALUES (?, ?, ?)
        """, (key, key, f"{key}.example")).lastrowid
        self.db.execute("""
            INSERT INTO account_work(account_id, owner_id, stage, assigned_at) VALUES (?, ?, 'assigned', ?)
        """, (account_id, self.owner, timestamp(assigned)))
        return dict(account_rows(self.db, LOCAL_DAY.isoformat(), account_id), relation="Owned", next_event=next_event)

    def person(self, account, name, *, status="replied", held=False, deleted=False):
        return self.db.execute("""
            INSERT INTO people(account_id, name, outreach_status, do_not_contact, deleted_at) VALUES (?, ?, ?, ?, ?)
        """, (account["id"], name, status, int(held), timestamp(NOW) if deleted else None)).lastrowid

    def activity(self, account, person, when, *, outbound=False, reviewed=False):
        outcome = "sent" if outbound else "replied"
        return self.db.execute("""
            INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction,
                                   occurred_at, acknowledged_at)
            VALUES (?, ?, ?, 'email', ?, ?, ?, ?)
        """, (account["id"], person, self.owner, outcome, "outbound" if outbound else "inbound",
              timestamp(when), timestamp(when) if reviewed else None)).lastrowid

    def agenda(self, accounts, *, bucket="today", sdr_id=None):
        return queue_items(self.store, accounts, bucket, LOCAL_DAY, ZONE, NOW, 4, 9,
                           sdr_id=self.owner if sdr_id is None else sdr_id)

    def test_personal_replies_use_contact_state_scope_ties_and_observation_time(self):
        with transaction(self.db):
            account = self.account("replies")
            other = self.account("other")
            recent = NOW - timedelta(hours=1)
            stale = self.person(account, "No longer replied", status="connected")
            self.activity(account, stale, recent)
            deleted = self.person(account, "Deleted contact", deleted=True)
            self.activity(account, deleted, recent)
            held = self.person(account, "Held contact", held=True)
            self.activity(account, held, recent)
            normal = self.person(account, "Future touch should not clear reply")
            kept = self.activity(account, normal, recent)
            self.activity(account, normal, NOW + timedelta(seconds=1), outbound=True)
            self.activity(other, normal, NOW, outbound=True)
            self.activity(account, normal, NOW + timedelta(seconds=2))
            tied = self.person(account, "Sent later with identical time")
            self.activity(account, tied, recent)
            self.activity(account, tied, recent, outbound=True)
            self.activity(account, tied, recent, reviewed=True)
            inbound_without_contact = self.activity(account, None, recent)
            self.activity(account, None, NOW, outbound=True)

        rows = self.agenda([account])
        replies = {row["reply_id"]: row for row in rows if row["reply_id"] is not None}
        self.assertEqual(set(replies), {kept, inbound_without_contact})
        self.assertTrue(all(row["section"] == "replies" for row in replies.values()))
        self.assertEqual(replies[kept]["contact_name"], "Future touch should not clear reply")
        self.assertIsNone(replies[inbound_without_contact]["person_id"])

    def test_window_includes_clamped_month_bounds_and_checks_rolling_activity(self):
        with transaction(self.db):
            lower = self.account("lower-bound", next_event="2028-02-29")
            upper = self.account("upper-bound", next_event="2028-07-31")
            early = self.account("too-early", next_event="2028-02-28")
            late = self.account("too-late", next_event="2028-08-01")
            recent = self.account("recent-activity", next_event="2028-04-15")
            older = self.account("older-activity", next_event="2028-04-15")
            future = self.account("future-activity", next_event="2028-04-15")
            cutoff = NOW - timedelta(days=30)
            self.activity(recent, None, cutoff, outbound=True)
            self.activity(older, None, cutoff - timedelta(microseconds=1), outbound=True)
            self.activity(future, None, NOW + timedelta(seconds=1), outbound=True)

        rows = self.agenda([lower, upper, early, late, recent, older, future])
        timing = {row["account_id"] for row in rows if row["reason"] == "Event planning window"}
        self.assertEqual(timing, {account["id"] for account in (lower, upper, older, future)})
        self.assertTrue(all(row["section"] == "timing" for row in rows if row["account_id"] in timing
                            and row["reason"] == "Event planning window"))

    def test_assignment_work_is_measured_from_current_assignment_through_observation(self):
        with transaction(self.db):
            assigned = NOW - timedelta(days=1)
            previous = self.account("prior-owner-work", assigned=assigned)
            current = self.account("worked-after-assignment", assigned=assigned)
            future_activity = self.account("future-saved-activity", assigned=assigned)
            future_assignment = self.account("future-saved-assignment", assigned=NOW + timedelta(days=1))
            self.activity(previous, None, assigned - timedelta(seconds=1), outbound=True)
            self.activity(current, None, assigned, outbound=True)
            self.activity(future_activity, None, NOW + timedelta(seconds=1), outbound=True)

        rows = self.agenda([previous, current, future_activity, future_assignment])
        assignments = [row for row in rows if row["reason"] == "Newly assigned"]
        self.assertEqual({row["account_id"] for row in assignments}, {previous["id"], future_activity["id"]})
        self.assertTrue(all(row["section"] == "assignments" for row in assignments))

    def test_due_tasks_include_scoped_contact_and_coverage_ends_at_midnight(self):
        tomorrow = LOCAL_DAY + timedelta(days=1)
        end_at_start = datetime(2027, 10, 31, 18, 30, tzinfo=timezone.utc)
        with transaction(self.db):
            account = self.account("tasks")
            person = self.person(account, "Visible contact")
            for title, due_on, owner, contact, note in (
                ("Due today", LOCAL_DAY, self.owner, person, "Owner note"),
                ("Due tomorrow", tomorrow, self.owner, person, "Owner note"),
                ("Delegated today", LOCAL_DAY, self.peer, person, "Private note"),
            ):
                self.db.execute("""
                    INSERT INTO tasks(account_id, person_id, owner_id, title, due_on, note)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (account["id"], contact, owner, title, due_on.isoformat(), note))
            self.db.execute("""
                INSERT INTO coverages(account_id, owner_id, rep_id, starts_at, ends_at, created_by)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (account["id"], self.owner, self.peer, timestamp(NOW - timedelta(hours=1)),
                  timestamp(end_at_start), self.owner))

        rows = self.agenda([dict(account, relation="Coverage")], bucket="tomorrow", sdr_id=self.peer)
        self.assertEqual(rows, [])
        with transaction(self.db):
            self.db.execute("UPDATE coverages SET ends_at = ?", (timestamp(end_at_start + timedelta(seconds=1)),))
        rows = self.agenda([dict(account, relation="Coverage")], bucket="tomorrow", sdr_id=self.peer)
        self.assertEqual([row["title"] for row in rows], ["Due tomorrow"])
        self.assertEqual(rows[0]["section"], "tasks")
        self.assertEqual(rows[0]["contact_name"], "Visible contact")
        delegated = self.store.open_tasks(self.peer)
        private = delegated_followups(self.store, delegated, {account["id"]: account}, "today", ZONE, NOW)
        self.assertEqual(private[0]["section"], "tasks")
        self.assertIsNone(private[0]["person_id"])
        self.assertFalse(private[0]["contact_name"])
        self.assertFalse(private[0]["note"])

    def test_task_only_masks_contact_name_from_default_activity_task_title(self):
        private_name = "Private contact fixture"
        default_title = f"Follow up with {private_name}"
        with transaction(self.db):
            account = self.account("delegated-default-title")
            person = self.person(account, private_name)
            origin = self.activity(account, person, NOW, outbound=True)
            custom_origin = self.activity(account, person, NOW, outbound=True)
            tasks = ((origin, default_title), (None, "Follow up with the event team"),
                     (custom_origin, "Prepare meeting agenda"))
            for activity_id, title in tasks:
                self.db.execute("""
                    INSERT INTO tasks(account_id, person_id, owner_id, activity_id, title, due_on)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (account["id"], person, self.peer, activity_id, title, LOCAL_DAY.isoformat()))

        delegated = self.store.open_tasks(self.peer)
        rows = delegated_followups(self.store, delegated, {account["id"]: account}, "today", ZONE, NOW)
        self.assertEqual([row["title"] for row in rows], ["Follow up", "Follow up with the event team",
                                                          "Prepare meeting agenda"])
        scoped = queue_items(self.store, [account], "today", LOCAL_DAY, ZONE, NOW, 4, 9)
        self.assertIn(default_title, [row["title"] for row in scoped])


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresTodayAgendaTest(PostgresDatabase, TodayAgendaTest):
    pass
