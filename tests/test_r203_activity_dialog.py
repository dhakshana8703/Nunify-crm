import re
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from import_demo import import_demo
from source_fixtures import write_demo_fixtures
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, timestamp


class ActivityDialogTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(__file__).resolve().parents[1] / "instance" / f"r203-dialog-{uuid4().hex}"
        self.directory.mkdir(parents=True)
        self.addCleanup(self.clean_directory)
        self.database = self.directory / "crm.sqlite3"
        write_demo_fixtures(self.directory)
        result = import_demo(self.database, self.directory, self.directory)
        self.account_id = next(row["id"] for row in result["accounts"] if row["identity_key"] == "aarp")
        self.other_id = next(row["id"] for row in result["accounts"] if row["identity_key"] == "ctaa")
        self.clock = datetime(2026, 11, 30, 9, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: self.clock)
        with closing(connect(self.database)) as connection, connection:
            self.owner = self.user_id(connection, "riya")
            self.peer = self.user_id(connection, "jordan")
            connection.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'assigned', 1, ?)
            """, (self.account_id, self.owner, timestamp(self.clock)))
            self.person = self.insert_contact(connection, self.account_id, "Jamie Example")
            self.other = self.insert_contact(connection, self.other_id, "Other Account Contact")
        self.account_url = f"/accounts/{self.account_id}"
        self.contact_url = f"{self.account_url}/contacts/{self.person}"
        self.action = f"{self.account_url}/activities"
        self.form_url = f"{self.action}/new"

    def clean_directory(self):
        for path in self.directory.iterdir():
            path.unlink()
        self.directory.rmdir()

    @staticmethod
    def user_id(connection, username):
        return connection.execute("SELECT id FROM users WHERE email = ?", (f"{username}@example.test",)).fetchone()[0]

    @staticmethod
    def insert_contact(connection, account_id, name):
        return connection.execute("INSERT INTO people(account_id, name) VALUES (?, ?) RETURNING id",
                                  (account_id, name)).fetchone()[0]

    def login(self, username):
        client = self.app.test_client()
        token = self.form(client.get("/login"), "/login")["csrf_token"]
        response = client.post("/login", data={"email": f"{username}@example.test", "password": DEMO_PASSWORD,
                                               "csrf_token": token})
        self.assertEqual(response.status_code, 303)
        return client

    def form(self, response, action):
        self.assertEqual(response.status_code, 200)
        form = RenderedForm(action)
        form.feed(response.get_data(as_text=True))
        self.assertTrue(form.found, action)
        return form.hidden

    def test_r2033_account_contact_and_today_offer_the_same_activity_dialog(self):
        rep = self.login("riya")
        for page in (self.account_url, self.contact_url, "/today"):
            with self.subTest(page=page):
                html = rep.get(page).get_data(as_text=True)
                self.assertIn("<dialog", html)
                self.assertIn("data-activity-open", html)
                target = f"{self.form_url}?person_id={self.person}" if page == self.contact_url else self.form_url
                self.assertIn(f'href="{target}"', html)
        self.form(rep.get(self.account_url), self.action)
        contact_form = rep.get(self.form_url, query_string={"person_id": self.person})
        plain_fields = self.form(contact_form, self.action)
        self.assertRegex(contact_form.get_data(as_text=True), rf'<option value="{self.person}" selected>Jamie Example')
        fragment = rep.get(self.form_url, query_string={"person_id": self.person, "dialog": "1"})
        self.assertEqual(self.form(fragment, self.action)["csrf_token"], plain_fields["csrf_token"])
        self.assertNotIn("<html", fragment.get_data(as_text=True))
        self.assertRegex(fragment.get_data(as_text=True), rf'<option value="{self.person}" selected>Jamie Example')
        with closing(connect(self.database)) as connection, connection:
            connection.execute("""
                INSERT INTO tasks(account_id, person_id, owner_id, due_on, title) VALUES (?, ?, ?, ?, 'Call the organizer')
            """, (self.account_id, self.person, self.owner, self.clock.date().isoformat()))
        self.assertIn(f'href="{self.form_url}?person_id={self.person}"', rep.get("/today").get_data(as_text=True))

    def test_r2033_direct_form_enforces_account_contact_and_current_coverage(self):
        rep = self.login("riya")
        coverer = self.login("jordan")
        ae = self.login("ae")
        anonymous = self.app.test_client().get(self.form_url)
        self.assertEqual((anonymous.status_code, anonymous.location), (302, "/login"))
        self.assertEqual(ae.get(self.form_url).status_code, 403)
        self.assertEqual(coverer.get(self.form_url).status_code, 403)
        self.assertEqual(rep.get(self.form_url, query_string={"person_id": self.other}).status_code, 400)
        self.assertEqual(rep.get(self.form_url, query_string={"person_id": "invalid"}).status_code, 400)
        manager = self.login("manager")
        self.assertEqual(manager.get(f"/accounts/{self.other_id}/activities/new").status_code, 409)
        grant = f"{self.account_url}/coverages"
        data = self.form(manager.get(self.account_url), grant)
        coverage = manager.post(grant, data={**data, "rep_id": self.peer,
                                             "starts_at": "2026-11-30T14:00", "ends_at": "2026-11-30T15:00"})
        self.assertEqual(coverage.status_code, 303)
        covered_fields = self.form(coverer.get(self.form_url), self.action)
        self.clock += timedelta(hours=2)
        self.assertEqual(coverer.get(self.form_url).status_code, 403)
        self.assertEqual(coverer.post(self.action, data={**covered_fields, "channel": "call",
                                                        "outcome": "no_answer"}).status_code, 403)
        with closing(connect(self.database)) as connection, connection:
            connection.execute("UPDATE people SET do_not_contact = 1 WHERE id = ?", (self.person,))
        self.assertEqual(rep.get(self.form_url, query_string={"person_id": self.person}).status_code, 403)

    def test_r2034_standalone_form_has_keyboard_outcomes_and_uses_existing_save(self):
        rep = self.login("riya")
        page = rep.get(self.form_url)
        data = self.form(page, self.action)
        html = page.get_data(as_text=True)
        self.assertRegex(html, r'<input[^>]+type="radio"[^>]+name="outcome"[^>]+value="no_answer"[^>]+required')
        self.assertIsNone(re.search(r'<select[^>]+name="outcome"', html))
        self.assertRegex(html, r'<select[^>]+name="channel"[^>]+required')
        incomplete = rep.post(self.action, data={**data, "channel": "call", "person_id": self.person})
        self.assertEqual(incomplete.status_code, 400)
        mismatch = rep.post(self.action, data={**data, "channel": "email", "outcome": "no_answer"})
        self.assertEqual(mismatch.status_code, 400)
        values = {**data, "channel": "call", "outcome": "no_answer", "person_id": self.person}
        invalid_date = rep.post(self.action, data={**values, "due_on": "2026-11-29"})
        self.assertEqual(invalid_date.status_code, 400)
        self.assertEqual(rep.post(self.action, data=values).status_code, 303)
        self.assertEqual(rep.post(self.action, data=values).status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_r2032_every_specified_outcome_is_available_and_saved(self):
        rep = self.login("riya")
        cases = (
            ("call", ("no_answer", "voicemail", "connected", "wrong_number", "not_interested", "meeting_booked")),
            ("linkedin", ("connection_sent", "accepted", "message_sent", "replied")),
            ("email", ("sent", "replied", "bounced")),
        )
        rows = []
        for channel, outcomes in cases:
            for outcome in outcomes:
                with self.subTest(channel=channel, outcome=outcome):
                    page = rep.get(self.form_url)
                    data = self.form(page, self.action)
                    group = re.search(rf'<fieldset[^>]*data-channel="{channel}"[^>]*>(.*?)</fieldset>',
                                      page.get_data(as_text=True), re.DOTALL)
                    self.assertIsNotNone(group)
                    self.assertIn(f'value="{outcome}"', group[1])
                    saved = rep.post(self.action, data={**data, "channel": channel, "outcome": outcome,
                                                        "person_id": self.person})
                    self.assertEqual(saved.status_code, 303)
                    rows.append((channel, outcome))
        with closing(connect(self.database, read_only=True)) as connection:
            history = connection.execute("SELECT channel, outcome FROM activities ORDER BY id")
            self.assertEqual([tuple(row) for row in history], rows)
