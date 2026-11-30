"""R2-02 changes to existing contact data on both CRM database engines."""

import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import save_suppression_rule, suppression_reason, transaction


OBSERVED = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)
STATES = (
    "not_contacted", "in_sequence", "replied", "connected", "positive", "not_interested", "wrong_person",
    "bounced", "opted_out", "handed_off",
)


class OutreachMigrationTests(unittest.TestCase):
    def database_target(self):
        directory = Path(__file__).resolve().parents[1] / "instance" / f"outreach-migration-{uuid4().hex}"
        directory.mkdir(parents=True)
        self.addCleanup(self.clean_up, directory)
        return directory / "crm.sqlite3"

    def clean_up(self, directory):
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()

    def setUp(self):
        self.database = self.database_target()
        create_app(self.database, demo=True)
        with closing(connect(self.database)) as db, transaction(db):
            self.admin = db.execute("SELECT id FROM users WHERE role = 'admin'").fetchone()[0]
            self.account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('outreach-migration', 'Fixture', 'fixture.example')
            """).lastrowid

    def insert_contact(self, db, email, status="not_contacted", *, blocked=0, unlocked=0):
        return db.execute("""
            INSERT INTO people(account_id, name, email, status, do_not_contact, unlocked, email_verified)
            VALUES (?, 'Fixture person', ?, ?, ?, ?, ?)
        """, (self.account, email, status, blocked, unlocked, unlocked)).lastrowid

    def install_old_schema(self, db):
        if "outreach_status" in {row[1] for row in db.execute("PRAGMA table_info(people)")}:
            db.execute("ALTER TABLE people DROP COLUMN outreach_status")

    def contact_state(self, db, person):
        return tuple(db.execute("""
            SELECT status, outreach_status, do_not_contact, unlocked, email_verified FROM people WHERE id = ?
        """, (person,)).fetchone())

    def active_email_rules(self, db):
        rows = db.execute("""
            SELECT id, value, reason, source, reason_note, created_by, created_at FROM suppression
            WHERE kind = 'email' AND removed_at IS NULL
        """)
        return sorted((tuple(row) for row in rows), key=lambda row: row[1].casefold())

    def test_r202_fresh_schema_defaults_and_rejects_unsupported_status(self):
        with closing(connect(self.database)) as db:
            with transaction(db):
                person = self.insert_contact(db, "fixture@example.test")
                self.assertEqual(self.contact_state(db, person), ("not_contacted", "not_contacted", 0, 0, 0))
                for status in STATES:
                    db.execute("UPDATE people SET outreach_status = ? WHERE id = ?", (status, person))
            for invalid in ("unknown", "do_not_contact", None):
                with self.assertRaises(sqlite3.IntegrityError), transaction(db):
                    db.execute("UPDATE people SET outreach_status = ? WHERE id = ?", (invalid, person))
            self.assertEqual(self.contact_state(db, person)[1], "handed_off")

    def test_r202_upgrade_preserves_records_and_reuses_active_email_rules(self):
        with closing(connect(self.database)) as db, transaction(db):
            self.install_old_schema(db)
            series = (
                ("enrolled@example.test", "not_contacted", 0, 0, "in_sequence", 0),
                ("replied@example.test", "replied", 0, 1, "replied", 0),
                ("bounce@example.test", "bounced", 0, 1, "bounced", 1),
                ("optout@example.test", "opted_out", 0, 1, "opted_out", 1),
                ("legacy@example.test", "do_not_contact", 0, 0, "not_contacted", 1),
                ("unknown@example.test", "unmapped", 1, 0, "not_contacted", 1),
                ("held@example.test", "not_contacted", 0, 0, "not_contacted", 0),
                ("prévious@example.test", "opted_out", 1, 0, "opted_out", 1),
                ("", "opted_out", 0, 0, "opted_out", 1),
                ("paused@example.test", "not_contacted", 0, 0, "not_contacted", 0),
                ("unknown-active@example.test", "unmapped", 0, 0, "not_contacted", 0),
            )
            people = [self.insert_contact(db, email, status, blocked=blocked, unlocked=unlocked)
                      for email, status, blocked, unlocked, _, _ in series]
            campaign = db.execute("INSERT INTO campaigns(name, created_by, created_at) VALUES ('Fixture', ?, ?)",
                                  (self.admin, OBSERVED.isoformat())).lastrowid
            for index in (0, 1, 4, 6, 9, 10):
                db.execute("""
                    INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, ?, ?)
                """, (campaign, people[index], self.admin, OBSERVED.isoformat(), "paused" if index == 9 else "active"))
            for email in ("held@example.test", "PRÉVIOUS@example.test"):
                save_suppression_rule(db, "email", email, "manual", self.admin, OBSERVED, source="csv", reason_note="Prior rule")
            db.execute("INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)", (self.account, self.admin))
            activity = db.execute("""
                INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, occurred_at)
                VALUES (?, ?, ?, 'email', 'replied', 'inbound', ?)
            """, (self.account, people[1], self.admin, OBSERVED.isoformat())).lastrowid

        create_app(self.database)
        with closing(connect(self.database)) as db:
            for person, (_, legacy, _, unlocked, status, blocked) in zip(people, series):
                self.assertEqual(self.contact_state(db, person), (legacy, status, blocked, unlocked, unlocked))
            self.assertTrue(suppression_reason(db, self.account, people[2]))
            self.assertTrue(suppression_reason(db, self.account, people[3]))
            self.assertTrue(suppression_reason(db, self.account, people[4]))
            rules = self.active_email_rules(db)
            self.assertEqual([row[1:6] for row in rules], [
                ("held@example.test", "manual", "csv", "Prior rule", self.admin),
                ("optout@example.test", "opt_out", "outreach", "", None),
                ("PRÉVIOUS@example.test", "manual", "csv", "Prior rule", self.admin),
            ])
            self.assertEqual(rules[2][6], rules[0][6])
            self.assertEqual(db.execute("SELECT person_id FROM activities WHERE id = ?", (activity,)).fetchone()[0], people[1])
            self.assertEqual(db.execute("SELECT owner_id FROM account_work WHERE account_id = ?",
                                        (self.account,)).fetchone()[0], self.admin)
            with transaction(db):
                db.execute("UPDATE people SET outreach_status = 'connected' WHERE id = ?", (people[0],))

        create_app(self.database)
        with closing(connect(self.database)) as db:
            self.assertEqual(self.contact_state(db, people[0])[1], "connected")
            self.assertEqual(self.active_email_rules(db), rules)

    def test_r202_schema_and_status_roll_back_if_suppression_backfill_fails(self):
        with closing(connect(self.database)) as db, transaction(db):
            self.install_old_schema(db)
            person = self.insert_contact(db, "optout@example.test", "opted_out")
        with patch("workflow_store.save_suppression_rule", side_effect=RuntimeError("fixture write failure")):
            with self.assertRaisesRegex(RuntimeError, "fixture write failure"):
                create_app(self.database)
        with closing(connect(self.database)) as db:
            self.assertNotIn("outreach_status", {row[1] for row in db.execute("PRAGMA table_info(people)")})
            self.assertEqual(db.execute("SELECT do_not_contact FROM people WHERE id = ?", (person,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM suppression WHERE kind = 'email'").fetchone()[0], 0)
        create_app(self.database)
        with closing(connect(self.database)) as db:
            self.assertEqual(self.contact_state(db, person), ("opted_out", "opted_out", 1, 0, 0))


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run the PostgreSQL rehearsal.")
class PostgresOutreachMigrationTests(PostgresDatabase, OutreachMigrationTests):
    pass
