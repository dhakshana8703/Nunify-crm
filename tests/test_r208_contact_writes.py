import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from flask import request

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, transaction


class ContactWriteTest(unittest.TestCase):
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r208-writes-{uuid4().hex}"
        folder.mkdir(parents=True)
        self.addCleanup(folder.rmdir)
        database = folder / "crm.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            self.addCleanup(database.with_name(database.name + suffix).unlink, missing_ok=True)
        return database

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: datetime(2026, 12, 1, 8, tzinfo=timezone.utc))
        self.revoke_at = None
        self.revoked_state = (0, "sdr")

        @self.app.before_request
        def revoke_after_initial_authentication():
            if request.method == "POST" and request.path == self.revoke_at:
                self.set_actor(*self.revoked_state)

        with closing(connect(self.database)) as db, transaction(db):
            self.actor = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            self.account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('contact-write', 'Fixture Company', 'fixture.test')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id, revision) VALUES (?, ?, 1)",
                       (self.account, self.actor))
            self.contact = db.execute("""
                INSERT INTO people(account_id, name, email) VALUES (?, 'Existing Fixture', 'existing@fixture.test')
            """, (self.account,)).lastrowid
            status_contact = db.execute("""
                INSERT INTO people(account_id, name, email) VALUES (?, 'Status Fixture', 'status@fixture.test')
            """, (self.account,)).lastrowid
        self.page = f"/accounts/{self.account}"
        self.add = f"{self.page}/contacts"
        self.edit = f"{self.add}/{self.contact}"
        self.status_page = f"{self.add}/{status_contact}"
        self.status = f"{self.status_page}/status"
        self.client = self.app.test_client()
        self.assertEqual(self.client.post("/login", data={
            **self.form("/login", "/login"), "email": "riya@example.test", "password": DEMO_PASSWORD,
        }).status_code, 303)

    def form(self, page, action):
        response = self.client.get(page)
        self.assertEqual(response.status_code, 200)
        form = RenderedForm(action)
        form.feed(response.get_data(as_text=True))
        self.assertTrue(form.found, action)
        self.assertIn("csrf_token", form.hidden)
        return form.hidden

    def set_actor(self, active, role):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET active = ?, role = ? WHERE id = ?", (active, role, self.actor))

    def test_r2082_manual_contact_writes_recheck_disabled_or_changed_actor(self):
        actions = (
            (self.add, self.form(self.page, self.add), {"name": "Should not be added"}),
            (self.edit, self.form(self.edit, self.edit), {"title": "Should not be changed"}),
            (self.status, self.form(self.status_page, self.status), {"status": "do_not_contact"}),
        )
        for state in ((0, "sdr"), (1, "ae")):
            for action, fields, changes in actions:
                with self.subTest(action=action, state=state):
                    self.revoke_at, self.revoked_state = action, state
                    self.set_actor(1, "sdr")
                    result = self.client.post(action, data={**fields, **changes})
                    self.assertEqual(result.status_code, 403)
        with closing(connect(self.database, read_only=True)) as db:
            rows = db.execute("SELECT name, title, outreach_status, do_not_contact FROM people ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in rows], [
                ("Existing Fixture", "", "not_contacted", 0), ("Status Fixture", "", "not_contacted", 0),
            ])
            self.assertEqual(db.execute("""SELECT COUNT(*) FROM audit_events
                WHERE action IN ('contact_add', 'contact_edit', 'contact_status')""").fetchone()[0], 0)
            self.assertEqual(db.execute("""SELECT COUNT(*) FROM suppression
                WHERE kind = 'email' AND value = 'status@fixture.test'""").fetchone()[0], 0)

    def test_r2083_rendered_company_form_saves_every_field_and_manual_origin(self):
        result = self.client.post(self.add, data={
            **self.form(self.page, self.add), "name": "New Fixture", "title": "Events Director",
            "email": "new@fixture.test", "phone": "+1 555 0100", "persona": "P2", "origin": "apollo",
            "linkedin_url": "https://uk.linkedin.com/in/Fixture-Contact/?trk=sample",
        })
        self.assertEqual((result.status_code, result.location), (303, self.page))
        with closing(connect(self.database, read_only=True)) as db:
            saved = db.execute("""SELECT id, account_id, title, email, phone, persona, linkedin_url, origin
                FROM people WHERE name = 'New Fixture'""").fetchone()
        self.assertEqual(tuple(saved)[1:], (self.account, "Events Director", "new@fixture.test", "+1 555 0100",
                                           "P2", "https://www.linkedin.com/in/fixture-contact", "manual"))
        self.assertIn(f"{self.add}/{saved['id']}".encode(), self.client.get(self.page).data)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresContactWriteTest(PostgresDatabase, ContactWriteTest):
    pass
