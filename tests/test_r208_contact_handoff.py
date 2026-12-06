"""R2-08 Mark Positive action, live access checks, and locked email projection."""

import json
import re
import unittest
from contextlib import closing
from datetime import datetime, timezone
from html import unescape
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit
from uuid import uuid4

from flask import g, request

from app import create_app
from crm_store import connect
from sales_extensions import deliver_one
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, transaction


NOW = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
LOCKED_EMAIL = "locked-snapshot@example.test"
SAVED_EMAIL = "manual@example.test"


class ContactHandoffTest(unittest.TestCase):
    def database_target(self):
        directory = Path(__file__).resolve().parents[1] / "instance" / f"r208-handoff-{uuid4().hex}"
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
            self.owner = users["riya@example.test"]
            self.ae = users["ae@example.test"]
            self.account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain)
                VALUES ('r208-handoff', 'R2-08 Handoff Test', 'r208-handoff.example')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id, revision) VALUES (?, ?, 1)",
                       (self.account, self.owner))
            self.manual = self.add_person(db, "Manual Contact", SAVED_EMAIL, "manual")
            self.locked = self.add_person(db, "Locked Candidate", LOCKED_EMAIL, "apollo")
        self.account_url = f"/accounts/{self.account}"
        self.action = f"{self.account_url}/handoffs"
        self.revoke_actor = False

        @self.app.before_request
        def revoke_before_save():
            if self.revoke_actor and request.method == "POST" and request.path == self.action:
                self.assertEqual(g.crm_user["id"], self.owner)
                with closing(connect(self.database)) as db, transaction(db):
                    db.execute("UPDATE users SET active = 0 WHERE id = ?", (self.owner,))

        self.rep = self.login("riya")

    def add_person(self, db, name, email, origin):
        return db.execute("""
            INSERT INTO people(account_id, name, email, origin, persona)
            VALUES (?, ?, ?, ?, 'P1')
        """, (self.account, name, email, origin)).lastrowid

    def login(self, username):
        client = self.app.test_client()
        fields = self.fields(client.get("/login"), "/login")
        signed_in = client.post("/login", data={**fields, "email": f"{username}@example.test",
                                               "password": DEMO_PASSWORD})
        self.assertEqual(signed_in.status_code, 303)
        return client

    def fields(self, response, action):
        self.assertEqual(response.status_code, 200)
        form = RenderedForm(action)
        form.feed(response.get_data(as_text=True))
        self.assertTrue(form.found, action)
        return form.hidden

    def values(self, page, person_id):
        return {**self.fields(page, self.action), "person_id": person_id, "ae_id": self.ae,
                "outcome": "demo_requested", "context": "They requested a demo of our event registration flow.",
                "next_step": "Discuss the demo with the AE."}

    def stored_handoffs(self):
        with closing(connect(self.database, read_only=True)) as db:
            return [dict(row) for row in db.execute("SELECT id, person_id, payload, status FROM handoffs ORDER BY id")]

    def test_contact_intent_opens_handoff_form_with_only_the_contact_selected(self):
        contact_url = f"{self.account_url}/contacts/{self.manual}"
        page = self.rep.get(contact_url)
        match = re.search(r'<a [^>]*href="([^"]+)"[^>]*>Mark Positive</a>', page.get_data(as_text=True), re.I)
        self.assertIsNotNone(match)
        link = urlsplit(unescape(match[1]))
        self.assertEqual((link.path, link.fragment), (self.account_url, "handoff-heading"))
        selected_form = self.rep.get(link.path + "?" + link.query)
        details = selected_form.get_data(as_text=True)
        self.assertIn('<details class="event-details" open>', details)
        self.assertIn(f'<option value="{self.manual}" selected>Manual Contact', details)
        self.assertNotIn(f'<option value="{self.locked}" selected>', details)
        self.assertNotIn('<details class="event-details" open>',
                         self.rep.get(self.account_url).get_data(as_text=True))
        peer = self.login("jordan")
        self.assertEqual(peer.get(link.path + "?" + link.query).status_code, 403)

        response = self.rep.post(self.action, data=self.values(selected_form, self.manual))
        self.assertEqual(response.status_code, 303)
        handoff, = self.stored_handoffs()
        self.assertEqual((handoff["person_id"], handoff["status"]), (self.manual, "pending"))
        self.assertEqual(json.loads(handoff["payload"])["contact"]["email"], SAVED_EMAIL)

    def test_handoff_rechecks_active_role_at_save_time(self):
        self.revoke_actor = True
        response = self.rep.post(self.action, data=self.values(self.rep.get(self.account_url), self.manual))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.stored_handoffs(), [])

    def test_queued_handoff_omits_saved_email_of_locked_apollo_candidate(self):
        response = self.rep.post(self.action, data=self.values(self.rep.get(self.account_url), self.locked))
        self.assertEqual(response.status_code, 303)
        handoff, = self.stored_handoffs()
        self.assertNotIn(LOCKED_EMAIL, handoff["payload"])

    def test_legacy_locked_snapshot_is_hidden_in_the_handoff_view(self):
        handoff, location = self.legacy_handoff()
        for viewer in (self.rep, self.login("ae")):
            response = viewer.get(location)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Pending delivery", response.data)
            self.assertNotIn(LOCKED_EMAIL.encode(), response.data)
        self.assertEqual(self.stored_handoffs()[0]["payload"], handoff["payload"])

    def test_legacy_locked_snapshot_is_masked_for_provider_without_changing_saved_history(self):
        handoff, location = self.legacy_handoff()
        provider = Mock()
        provider.deliver.return_value = "offline-r208-receipt"
        with closing(connect(self.database)) as db:
            result = deliver_one(db, provider, clock=lambda: NOW)
        self.assertEqual(result, {"id": handoff["id"], "status": "delivered"})
        provider.deliver.assert_called_once()
        self.assertNotIn(LOCKED_EMAIL, json.dumps(provider.deliver.call_args.args[1]))
        self.assertEqual(self.stored_handoffs()[0]["payload"], handoff["payload"])
        self.assertNotIn(LOCKED_EMAIL.encode(), self.login("ae").get(location).data)

    def legacy_handoff(self):
        response = self.rep.post(self.action, data=self.values(self.rep.get(self.account_url), self.locked))
        self.assertEqual(response.status_code, 303)
        handoff, = self.stored_handoffs()
        snapshot = json.loads(handoff["payload"])
        snapshot["contact"]["email"] = LOCKED_EMAIL
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE handoffs SET payload = ? WHERE id = ?",
                       (json.dumps(snapshot, sort_keys=True), handoff["id"]))
        return self.stored_handoffs()[0], response.location


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresContactHandoffTest(PostgresDatabase, ContactHandoffTest):
    pass
