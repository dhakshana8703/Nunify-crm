"""R2-05 personal counters and calendar boundaries."""

import re
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app import create_app
from campaign_store import CampaignStore
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, timestamp, transaction
from work_store import SqlWorkStore


# Tuesday, the first of the month in India, while UTC is still Monday in November.
NOW = datetime(2026, 11, 30, 18, 45, tzinfo=timezone.utc)
DAY_START = NOW - timedelta(minutes=15)
WEEK_START = DAY_START - timedelta(days=1)
TICK = timedelta(microseconds=1)
LABELS = ("Touches today", "Replies this week", "Positives this month")


class TodayCountersTest(unittest.TestCase):
    def database_target(self):
        directory = Path(__file__).resolve().parents[1] / "instance" / f"r205-counters-{uuid4().hex}"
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
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: NOW)
        with closing(connect(self.database)) as db, transaction(db):
            users = {row["email"]: row["id"] for row in db.execute("SELECT id, email FROM users")}
            self.rep = users["riya@example.test"]
            self.peer = users["jordan@example.test"]
            self.ae = users["ae@example.test"]
            self.integration = CampaignStore(db).system_actor()["id"]
            db.execute("UPDATE users SET timezone = 'Asia/Kolkata' WHERE id = ?", (self.rep,))
            self.account = self.add_account(db, "r205-owner", self.rep)
            self.other = self.add_account(db, "r205-peer", self.peer)

    @staticmethod
    def add_account(db, key, owner):
        account = db.execute("INSERT INTO accounts(identity_key, name, domain) VALUES (?, ?, ?)",
                             (key, key, f"{key}.example")).lastrowid
        db.execute("INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)", (account, owner))
        return account

    @staticmethod
    def add_activity(db, account, actor, outcome, direction, when, source="manual"):
        db.execute("""
            INSERT INTO activities(account_id, actor_id, channel, outcome, direction, occurred_at, source)
            VALUES (?, ?, 'email', ?, ?, ?, ?)
        """, (account, actor, outcome, direction, timestamp(when), source))

    def add_handoff(self, db, account, actor, name, when, state):
        person = db.execute("INSERT INTO people(account_id, name) VALUES (?, ?)", (account, name)).lastrowid
        db.execute("""
            INSERT INTO handoffs(account_id, person_id, ae_id, requested_by, outcome, context,
                                 next_step, payload, idempotency_key, status, created_at)
            VALUES (?, ?, ?, ?, 'demo_requested', 'Asked for a demo.', 'Follow up.', '{}', ?, ?, ?)
        """, (account, person, self.ae, actor, name, state, timestamp(when)))

    def seed_counts(self):
        with closing(connect(self.database)) as db, transaction(db):
            for observed in (DAY_START - TICK, DAY_START, NOW, NOW + TICK):
                self.add_activity(db, self.account, self.rep, "sent", "outbound", observed)
            self.add_activity(db, self.account, self.peer, "sent", "outbound", NOW)
            self.add_activity(db, self.account, self.integration, "sent", "outbound", NOW, "webhook")

            self.add_activity(db, self.account, self.rep, "replied", "inbound", WEEK_START - TICK)
            self.add_activity(db, self.account, self.rep, "replied", "inbound", WEEK_START)
            self.add_activity(db, self.other, self.rep, "pricing_requested", "inbound", NOW)
            self.add_activity(db, self.account, self.rep, "replied", "inbound", NOW + TICK)
            self.add_activity(db, self.account, self.integration, "replied", "inbound", NOW, "webhook")
            self.add_activity(db, self.other, self.integration, "replied", "inbound", NOW, "webhook")
            self.add_activity(db, self.account, self.peer, "replied", "inbound", NOW)
            for outcome in ("bounced", "opted_out", "accepted"):
                self.add_activity(db, self.account, self.rep, outcome, "inbound", NOW)

            self.add_handoff(db, self.account, self.rep, "last-month", DAY_START - TICK, "delivered")
            self.add_handoff(db, self.account, self.rep, "month-start", DAY_START, "pending")
            self.add_handoff(db, self.account, self.rep, "failed-delivery", NOW, "failed")
            self.add_handoff(db, self.account, self.rep, "future-handoff", NOW + TICK, "pending")
            self.add_handoff(db, self.other, self.peer, "peer-handoff", NOW, "delivered")

    def login(self, username):
        client = self.app.test_client()
        form = RenderedForm("/login")
        form.feed(client.get("/login").get_data(as_text=True))
        response = client.post("/login", data={**form.hidden, "email": f"{username}@example.test",
                                               "password": DEMO_PASSWORD})
        self.assertEqual(response.status_code, 303)
        return client

    def assert_counters(self, response, expected):
        self.assertEqual(response.status_code, 200)
        for label, count in zip(LABELS, expected):
            self.assertRegex(response.get_data(as_text=True),
                             rf"<dt>\s*{re.escape(label)}\s*</dt>\s*<dd>\s*{count}\s*</dd>")

    def test_r2054_today_counters_are_personal_and_independent_of_search(self):
        self.seed_counts()
        rep = self.login("riya")
        self.assert_counters(rep.get("/today"), (2, 3, 2))
        self.assert_counters(rep.get("/today?search=no+match&page=2&page_size=50"), (2, 3, 2))
        self.assertNotIn(LABELS[0], rep.get("/today?bucket=tomorrow").get_data(as_text=True))
        manager = self.login("manager")
        self.assertNotIn(LABELS[0], manager.get("/today").get_data(as_text=True))

    def test_r2054_zero_metrics_are_visible_on_empty_today(self):
        self.assert_counters(self.login("riya").get("/today"), (0, 0, 0))

    def test_r2054_saved_activity_counts_use_viewer_boundaries_and_owner_attribution(self):
        from crm_core.today_counts import today_counters

        self.seed_counts()
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(today_counters(SqlWorkStore(db), self.rep, "Asia/Kolkata", NOW), {
                "touches_today": 2, "replies_this_week": 3, "positives_this_month": 2,
            })
            self.assertEqual(today_counters(SqlWorkStore(db), self.rep, "UTC", NOW), {
                "touches_today": 3, "replies_this_week": 2, "positives_this_month": 3,
            })
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE account_work SET owner_id = ? WHERE account_id = ?", (self.rep, self.other))
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(today_counters(SqlWorkStore(db), self.rep, "Asia/Kolkata", NOW), {
                "touches_today": 2, "replies_this_week": 4, "positives_this_month": 2,
            })


@unittest.skipUnless(TEST_URL, "set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database")
class PostgresTodayCountersTest(PostgresDatabase, TodayCountersTest):
    pass
