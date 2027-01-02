"""R2-03 activity provenance on the normal write paths and during upgrades."""

import hashlib
import hmac
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, initialize, timestamp, transaction


OBSERVED = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
WEBHOOK_SECRET = "fixture-sequencer-secret"


class ActivityProvenanceTests(unittest.TestCase):
    def database_target(self):
        directory = Path(__file__).resolve().parents[1] / "instance" / f"r203-provenance-{uuid4().hex}"
        directory.mkdir(parents=True)
        self.addCleanup(self.clean_up, directory)
        return Path(directory) / "crm.sqlite3"

    @staticmethod
    def clean_up(directory):
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: OBSERVED, CRM_SEQ_WEBHOOK_SECRET=WEBHOOK_SECRET)
        with closing(connect(self.database)) as db, transaction(db):
            self.owner = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            self.account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('activity-fixture', 'Fixture', 'fixture.example')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'assigned')",
                       (self.account, self.owner))
            self.person = db.execute("""
                INSERT INTO people(account_id, name, email) VALUES (?, 'Fixture person', 'fixture@fixture.example')
            """, (self.account,)).lastrowid
            campaign = db.execute("INSERT INTO campaigns(name, created_by, created_at) VALUES ('Fixture', ?, ?)",
                                  (self.owner, timestamp(OBSERVED))).lastrowid
            db.execute("""
                INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at) VALUES (?, ?, ?, ?)
            """, (campaign, self.person, self.owner, timestamp(OBSERVED)))
            self.member = db.execute("""
                SELECT id FROM campaign_members WHERE campaign_id = ? AND person_id = ?
            """, (campaign, self.person)).fetchone()[0]

    @staticmethod
    def form_data(client, path, action):
        form = RenderedForm(action)
        form.feed(client.get(path).get_data(as_text=True))
        return form.hidden

    def insert_activity(self, db):
        return db.execute("""
            INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note, occurred_at)
            VALUES (?, ?, ?, 'email', 'replied', 'inbound', 'Fixture', ?)
        """, (self.account, self.person, self.owner, timestamp(OBSERVED))).lastrowid

    def link_event(self, db, event_id, activity_id):
        db.execute("""
            INSERT INTO sequence_events(id, member_id, event_type, payload_hash, activity_id, occurred_at, received_at)
            VALUES (?, ?, 'replied', 'fixture', ?, ?, ?)
        """, (event_id, self.member, activity_id, timestamp(OBSERVED), timestamp(OBSERVED)))

    @staticmethod
    def activity_columns(db):
        return {column[1] for column in db.execute("PRAGMA table_info(activities)")}

    def old_schema(self, db):
        if "source" in self.activity_columns(db):
            db.execute("ALTER TABLE activities DROP COLUMN source")

    @staticmethod
    def activity_history(db):
        return [tuple(row) for row in db.execute("""
            SELECT id, account_id, person_id, actor_id, channel, outcome, direction, note, occurred_at
            FROM activities ORDER BY id
        """)]

    def test_r2031_adapters_assign_the_source_and_ignore_client_source_fields(self):
        account_url = f"/accounts/{self.account}"
        activity_url = f"{account_url}/activities"
        rep = self.app.test_client()
        login = self.form_data(rep, "/login", "/login")
        login.update(email="riya@example.test", password=DEMO_PASSWORD)
        self.assertEqual(rep.post("/login", data=login).status_code, 303)
        form = self.form_data(rep, account_url, activity_url)
        form.update(channel="call", outcome="no_answer", person_id=self.person, source="webhook")
        self.assertEqual(rep.post(activity_url, data=form).status_code, 303)
        self.assertEqual(rep.post(activity_url, data=form).status_code, 303)

        body = json.dumps({"event_id": "source-reply", "type": "replied", "member_id": self.member, "source": "manual"})
        signature = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
        inbox = self.app.test_client()
        request = {"data": body, "content_type": "application/json", "headers": {"X-Nunify-Signature": signature}}
        self.assertEqual(inbox.post("/api/sequencer/events", **request).status_code, 201)
        self.assertEqual(inbox.post("/api/sequencer/events", **request).get_json(), {"status": "already_recorded"})

        with closing(connect(self.database, read_only=True)) as db:
            activities = db.execute("SELECT source, channel, outcome FROM activities ORDER BY id")
            self.assertEqual([tuple(row) for row in activities], [
                ("manual", "call", "no_answer"), ("webhook", "email", "replied"),
            ])

    def test_r2031_upgrade_preserves_history_and_links_and_repeats(self):
        with closing(connect(self.database)) as db, transaction(db):
            self.old_schema(db)
            manual = self.insert_activity(db)
            webhook = self.insert_activity(db)
            self.link_event(db, "legacy-reply", webhook)
            task = db.execute("""
                INSERT INTO tasks(account_id, person_id, owner_id, activity_id, title, due_on)
                VALUES (?, ?, ?, ?, 'Existing follow-up', '2026-12-01')
            """, (self.account, self.person, self.owner, manual)).lastrowid
            legacy = self.activity_history(db)

        for _ in range(2):
            create_app(self.database)
            with closing(connect(self.database, read_only=True)) as db:
                self.assertEqual(self.activity_history(db), legacy)
                self.assertEqual([tuple(row) for row in db.execute("SELECT id, source FROM activities ORDER BY id")],
                                 [(manual, "manual"), (webhook, "webhook")])
                self.assertEqual(db.execute("SELECT activity_id FROM tasks WHERE id = ?", (task,)).fetchone()[0], manual)
                self.assertEqual(db.execute("SELECT activity_id FROM sequence_events WHERE id = 'legacy-reply'").fetchone()[0],
                                 webhook)

    def test_r2031_upgrade_supports_legacy_database_without_sequence_events(self):
        with closing(connect(self.database)) as db, transaction(db):
            self.old_schema(db)
            db.execute("DROP TABLE sequence_events")
            manual = self.insert_activity(db)
        create_app(self.database)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT source FROM activities WHERE id = ?", (manual,)).fetchone()[0], "manual")

    def test_r2031_fresh_schema_requires_a_recognized_source(self):
        with closing(connect(self.database)) as db:
            with transaction(db):
                manual = self.insert_activity(db)
            for invalid in (None, "csv"):
                with self.assertRaises(sqlite3.IntegrityError), transaction(db):
                    db.execute("UPDATE activities SET source = ? WHERE id = ?", (invalid, manual))
            self.assertEqual(db.execute("SELECT source FROM activities WHERE id = ?", (manual,)).fetchone()[0], "manual")

    def test_r2031_failed_backfill_rolls_back_the_schema_change(self):
        with closing(connect(self.database)) as db:
            with transaction(db):
                self.old_schema(db)
                webhook = self.insert_activity(db)
                self.link_event(db, "legacy-reply", webhook)
                legacy = self.activity_history(db)

            def fail_backfill(statement, *params):
                if statement.lstrip().startswith("UPDATE activities"):
                    raise RuntimeError("fixture activity backfill failure")
                return db.execute(statement, *params)

            failing_db = MagicMock(wraps=db)
            failing_db.dialect = getattr(db, "dialect", "sqlite")
            failing_db.execute.side_effect = fail_backfill
            failing_db.__enter__.side_effect = db.__enter__
            failing_db.__exit__.side_effect = db.__exit__
            with self.assertRaisesRegex(RuntimeError, "fixture activity backfill failure"):
                initialize(failing_db)
            self.assertNotIn("source", self.activity_columns(db))
            self.assertEqual(self.activity_history(db), legacy)

        create_app(self.database)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT source FROM activities WHERE id = ?", (webhook,)).fetchone()[0], "webhook")


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run the PostgreSQL rehearsal.")
class PostgresActivityProvenanceTests(PostgresDatabase, ActivityProvenanceTests):
    pass
