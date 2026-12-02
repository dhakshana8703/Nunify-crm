"""R2-06 saved metrics and activity boundaries on SQLite and PostgreSQL."""

import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import timestamp, transaction


NOW = datetime.fromisoformat("2026-12-01T00:05:00+05:30")
TICK = timedelta(microseconds=1)


class MyAccountMetricsTest(unittest.TestCase):
    def database_target(self):
        directory = Path(__file__).resolve().parents[1] / "instance" / f"r206-metrics-{uuid4().hex}"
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
            self.rep = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()["id"]
            self.owned = self.add_account(db, "owned")
            self.other = self.add_account(db, "other")
            self.empty = self.add_account(db, "empty")

    @staticmethod
    def add_account(db, key):
        return db.execute("INSERT INTO accounts(identity_key, name, domain) VALUES (?, ?, ?)",
                          (f"r206-{key}", key, f"r206-{key}.example")).lastrowid

    @staticmethod
    def add_event(db, account, key, source="cvent"):
        db.execute("""
            INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
            VALUES (?, ?, 'https://events.example', 'fixture.json', ?, '{}', '{}')
        """, (source, key, account))

    @staticmethod
    def add_person(db, account, name, *, unlocked=0, deleted_at=None):
        return db.execute("""
            INSERT INTO people(account_id, name, unlocked, deleted_at) VALUES (?, ?, ?, ?)
        """, (account, name, unlocked, deleted_at)).lastrowid

    def add_task(self, db, account, status, person=None):
        db.execute("""
            INSERT INTO tasks(account_id, person_id, owner_id, title, due_on, status)
            VALUES (?, ?, ?, 'Call again', '2026-12-01', ?)
        """, (account, person, self.rep, status))

    def add_activity(self, db, account, channel, outcome, direction, when):
        db.execute("""
            INSERT INTO activities(account_id, actor_id, channel, outcome, direction, occurred_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (account, self.rep, channel, outcome, direction, timestamp(when)))

    def metrics(self, requested):
        from my_accounts_store import SqlMyAccountMetrics

        with closing(connect(self.database, read_only=True)) as db:
            return SqlMyAccountMetrics(db).for_accounts(requested, NOW)

    def test_r2061_counts_are_independent_scoped_and_use_active_records(self):
        with closing(connect(self.database)) as db, transaction(db):
            self.add_event(db, self.owned, "past-event")
            self.add_event(db, self.owned, "undated-event")
            self.add_event(db, self.owned, "company:synthetic")
            self.add_event(db, self.owned, "   ")
            self.add_event(db, self.owned, "directory-listing", source="directory")
            self.add_event(db, self.other, "another-account-event")
            person = self.add_person(db, self.owned, "Previously unlocked", unlocked=1)
            self.add_person(db, self.owned, "Locked candidate")
            deleted = self.add_person(db, self.owned, "Retired", unlocked=1, deleted_at=timestamp(NOW))
            foreign = self.add_person(db, self.other, "Another account", unlocked=1)
            self.add_task(db, self.owned, "open")
            self.add_task(db, self.owned, "snoozed", person)
            self.add_task(db, self.owned, "done", person)
            self.add_task(db, self.owned, "open", deleted)
            self.add_task(db, self.owned, "open", foreign)
            self.add_task(db, self.other, "open", foreign)
            for direction in ("inbound", "outbound"):
                self.add_activity(db, self.owned, "call", "connected", direction, NOW)

        self.assertEqual(self.metrics([self.owned, self.empty, self.owned]), {
            self.owned: {
                "event_count": 2, "lead_count": 2, "unlocked_count": 1, "open_task_count": 2,
                "has_activity": True, "last_touch_at": timestamp(NOW), "fit_score": None,
            },
            self.empty: {
                "event_count": 0, "lead_count": 0, "unlocked_count": 0, "open_task_count": 0,
                "has_activity": False, "last_touch_at": None, "fit_score": None,
            },
        })
        self.assertEqual(self.metrics([]), {})

    def test_r2061_last_touch_uses_elapsed_utc_time_and_excludes_internal_notes(self):
        last_touch = NOW - TICK
        with closing(connect(self.database)) as db, transaction(db):
            self.add_activity(db, self.owned, "email", "sent", "outbound", NOW - timedelta(days=1))
            self.add_activity(db, self.owned, "email", "replied", "inbound", last_touch)
            self.add_activity(db, self.owned, "email", "sent", "outbound", NOW + TICK)
            self.add_activity(db, self.owned, "note", "note", "internal", NOW)
            self.add_activity(db, self.other, "note", "note", "internal", NOW)
            self.add_activity(db, self.empty, "email", "sent", "outbound", NOW + TICK)

        metrics = self.metrics([self.owned, self.other, self.empty])
        self.assertEqual(metrics[self.owned]["last_touch_at"], timestamp(last_touch))
        self.assertIs(metrics[self.owned]["has_activity"], True)
        self.assertIsNone(metrics[self.other]["last_touch_at"])
        self.assertIs(metrics[self.other]["has_activity"], True)
        self.assertIsNone(metrics[self.empty]["last_touch_at"])
        self.assertIs(metrics[self.empty]["has_activity"], False)


@unittest.skipUnless(TEST_URL, "set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database")
class PostgresMyAccountMetricsTest(PostgresDatabase, MyAccountMetricsTest):
    pass
