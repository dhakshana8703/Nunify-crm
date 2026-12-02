import re
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from flask import g, request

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
        self.contact_action = f"{self.contact_url}/activities"
        self.contact_form_url = f"{self.contact_action}/new"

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
                target = self.contact_form_url if page == self.contact_url else self.form_url
                self.assertIn(f'href="{target}"', html)
        company_page = rep.get(self.account_url)
        self.form(company_page, self.action)
        self.assertIn('name="person_id"', company_page.get_data(as_text=True))
        plain = rep.get(self.contact_form_url)
        plain_fields = self.form(plain, self.contact_action)
        fragment = rep.get(self.contact_form_url, query_string={"dialog": "1"})
        self.assertEqual(self.form(fragment, self.contact_action)["csrf_token"], plain_fields["csrf_token"])
        self.assertNotIn("<html", fragment.get_data(as_text=True))
        for response in (plain, fragment):
            html = response.get_data(as_text=True)
            self.assertIn("Jamie Example", html)
            self.assertNotIn('name="person_id"', html)
        with closing(connect(self.database)) as connection, connection:
            connection.execute("""
                INSERT INTO tasks(account_id, person_id, owner_id, due_on, title) VALUES (?, ?, ?, ?, 'Call the organizer')
            """, (self.account_id, self.person, self.owner, self.clock.date().isoformat()))
        self.assertIn(f'href="{self.form_url}?person_id={self.person}"', rep.get("/today").get_data(as_text=True))
        today_form = rep.get(self.form_url, query_string={"person_id": self.person, "dialog": "1"})
        self.form(today_form, self.action)
        self.assertRegex(today_form.get_data(as_text=True), rf'<option value="{self.person}" selected>Jamie Example')

    def test_r2033_contact_form_saves_one_activity_and_follow_up_for_its_contact(self):
        rep = self.login("riya")
        data = self.form(rep.get(self.contact_form_url), self.contact_action)
        values = {**data, "channel": "email", "outcome": "replied", "due_tomorrow": "1",
                  "next_step": "Reply with the event details"}
        self.assertEqual(rep.post(self.contact_action, data=values).status_code, 303)
        self.assertEqual(rep.post(self.contact_action, data=values).status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            activities = connection.execute("SELECT id, account_id, person_id, actor_id FROM activities").fetchall()
            self.assertEqual(len(activities), 1)
            activity = activities[0]
            self.assertEqual(tuple(activity)[1:], (self.account_id, self.person, self.owner))
            tasks = connection.execute("SELECT activity_id, account_id, person_id, owner_id, due_on FROM tasks")
            self.assertEqual([tuple(row) for row in tasks], [
                (activity["id"], self.account_id, self.person, self.owner, "2026-12-01"),
            ])
            status = connection.execute("SELECT outreach_status FROM people WHERE id = ?", (self.person,))
            self.assertEqual(status.fetchone()[0], "replied")

    def test_r2033_contact_activity_rejects_another_contact_or_unauthorized_account(self):
        rep = self.login("riya")
        peer = self.login("jordan")
        with closing(connect(self.database)) as connection, connection:
            connection.execute("INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)",
                               (self.other_id, self.peer))
            sibling = self.insert_contact(connection, self.account_id, "Same Account Contact")
        contact_fields = self.form(rep.get(self.contact_form_url), self.contact_action)
        company_fields = self.form(rep.get(self.form_url), self.action)
        peer_action = f"/accounts/{self.other_id}/contacts/{self.other}/activities"
        peer_fields = self.form(peer.get(f"{peer_action}/new"), peer_action)
        values = {"channel": "call", "outcome": "no_answer", "due_tomorrow": "1"}
        mismatched_route = f"{self.account_url}/contacts/{self.other}/activities"
        self.assertEqual(rep.get(f"{mismatched_route}/new").status_code, 400)
        self.assertEqual(rep.post(mismatched_route, data={**contact_fields, **values}).status_code, 400)
        self.assertEqual(rep.post(self.action, data={**company_fields, **values, "person_id": self.other}).status_code, 400)
        for override in (self.other, sibling, self.person, ""):
            with self.subTest(override=override):
                response = rep.post(self.contact_action, data={**contact_fields, **values, "person_id": override})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(rep.post(peer_action, data={**contact_fields, **values}).status_code, 403)
        self.assertEqual(peer.post(self.contact_action, data={**peer_fields, **values}).status_code, 403)
        self.assertEqual(rep.post(self.contact_action, data={**values}).status_code, 400)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_r2033_contact_activity_rechecks_sign_in_at_save_time(self):
        @self.app.before_request
        def deactivate_before_contact_save():
            if request.method == "POST" and request.path == self.contact_action:
                self.assertEqual(g.crm_user["id"], self.owner)
                with closing(connect(self.database)) as connection, connection:
                    connection.execute("UPDATE users SET active = 0 WHERE id = ?", (self.owner,))

        rep = self.login("riya")
        fields = self.form(rep.get(self.contact_form_url), self.contact_action)
        response = rep.post(self.contact_action, data={**fields, "channel": "call", "outcome": "no_answer",
                                                       "due_tomorrow": "1"})
        self.assertEqual(response.status_code, 403)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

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
        covered_contact_fields = self.form(coverer.get(self.contact_form_url), self.contact_action)
        self.clock += timedelta(hours=2)
        self.assertEqual(coverer.get(self.form_url).status_code, 403)
        self.assertEqual(coverer.post(self.action, data={**covered_fields, "channel": "call",
                                                        "outcome": "no_answer"}).status_code, 403)
        self.assertEqual(coverer.get(self.contact_form_url).status_code, 403)
        self.assertEqual(coverer.post(self.contact_action, data={**covered_contact_fields, "channel": "call",
                                                                "outcome": "no_answer"}).status_code, 403)
        owner_fields = self.form(rep.get(self.contact_form_url), self.contact_action)
        with closing(connect(self.database)) as connection, connection:
            connection.execute("UPDATE people SET do_not_contact = 1 WHERE id = ?", (self.person,))
        self.assertEqual(rep.get(self.form_url, query_string={"person_id": self.person}).status_code, 403)
        self.assertEqual(rep.get(self.contact_form_url).status_code, 403)
        blocked = rep.post(self.contact_action, data={**owner_fields, "channel": "call", "outcome": "no_answer",
                                                      "due_tomorrow": "1"})
        self.assertEqual(blocked.status_code, 403)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM activities").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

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
            ("meeting", ("meeting_booked", "no_show")),
            ("note", ("noted", "nurture")),
            ("email", ("sent", "replied", "bounced")),
        )
        inbound = {"accepted", "replied", "bounced"}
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
                                                        "person_id": self.person, "note": "Offline fixture activity."})
                    self.assertEqual(saved.status_code, 303)
                    direction = "internal" if channel == "note" else "inbound" if outcome in inbound else "outbound"
                    rows.append((self.person, self.account_id, self.owner, channel, outcome, direction,
                                 "Offline fixture activity.", timestamp(self.clock), "manual"))
        with closing(connect(self.database, read_only=True)) as connection:
            history = connection.execute("""
                SELECT person_id, account_id, actor_id, channel, outcome, direction, note, occurred_at, source
                FROM activities ORDER BY id
            """)
            self.assertEqual([tuple(row) for row in history], rows)
