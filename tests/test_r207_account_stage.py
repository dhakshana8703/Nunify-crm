"""Manual account stage controls and audited disqualification reasons."""

import json
import unittest
from contextlib import closing
from unittest.mock import patch

import test_team_follow_up_queue as queue_tests
from crm_store import connect
from workflow_store import transaction


class AccountStageTest(unittest.TestCase):
    fixture = queue_tests.TeamFollowUpQueueTest
    database_target = fixture.database_target
    add_account = fixture.add_account
    form_data = fixture.form_data
    login = fixture.login
    assign = fixture.assign

    def setUp(self):
        self.fixture.setUp(self)
        self.manager = self.login("manager", "/assignment")
        self.riya = self.login("riya", "/today")
        self.assign(self.manager, self.company, "riya")
        self.account_page = f"/accounts/{self.company}"
        self.stage_action = f"{self.account_page}/stage"

    def form(self, client=None):
        client = client or self.riya
        return self.form_data(client.get(self.account_page), self.stage_action)

    def saved(self):
        with closing(connect(self.database, read_only=True)) as db:
            account = db.execute("SELECT stage, revision FROM account_work WHERE account_id = ?",
                                 (self.company,)).fetchone()
            events = db.execute("""
                SELECT actor_id, details FROM audit_events
                WHERE account_id = ? AND action = 'account_stage_changed' ORDER BY id
            """, (self.company,)).fetchall()
            return tuple(account), [(row["actor_id"], json.loads(row["details"])) for row in events]

    def test_r2076_stage_choices_and_saved_disqualification_reason(self):
        page = self.riya.get(self.account_page)
        for label in (b"Move to Nurture", b"Wrong fit", b"No events", b"Already customer", b"Competitor", b"Other"):
            self.assertIn(label, page.data)
        before, _ = self.saved()
        form = self.form()
        proposed = {**form, "stage": "disqualified", "reason": "no_events"}
        with patch("work_store.audit", side_effect=RuntimeError("fixture audit failure")):
            with self.assertRaisesRegex(RuntimeError, "fixture audit failure"):
                self.riya.post(self.stage_action, data=proposed)
        self.assertEqual(self.saved(), (before, []))
        response = self.riya.post(self.stage_action, data=proposed)
        self.assertEqual(response.status_code, 303)
        self.assertIn(b"Disqualification reason: No events", self.riya.get(self.account_page).data)
        self.assertEqual(self.saved(), (("disqualified", before[1] + 1), [(self.users["riya"]["id"], {
            "previous_stage": "assigned", "stage": "disqualified", "reason": "no_events",
        })]))
        repeat = self.riya.post(self.stage_action, data=proposed)
        self.assertEqual(repeat.status_code, 409)
        nurturing = self.manager.post(self.stage_action, data={**self.form(self.manager), "stage": "nurture"})
        self.assertEqual(nurturing.status_code, 303)
        self.assertNotIn(b"Disqualification reason:", self.riya.get(self.account_page).data)
        self.assertEqual(self.saved()[0], ("nurture", before[1] + 2))

    def test_r2077_missing_and_unknown_reasons_do_not_change_stage(self):
        before = self.saved()
        form = self.form()
        for reason in ("", "unsupported"):
            with self.subTest(reason=reason):
                response = self.riya.post(self.stage_action, data={**form, "stage": "disqualified", "reason": reason})
                self.assertEqual(response.status_code, 400)
                self.assertIn(b"Choose a disqualification reason", response.data)
        response = self.riya.post(self.stage_action, data={**form, "stage": "positive"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.saved(), before)

    def test_r2077_stage_action_obeys_current_account_scope_and_csrf(self):
        before = self.saved()
        form = self.form()
        self.assertEqual(self.riya.post(self.stage_action, data={"stage": "nurture"}).status_code, 400)
        for role, home in (("jordan", "/today"), ("ae", "/handoffs")):
            with self.subTest(role=role):
                client = self.login(role, home)
                other_form = self.form_data(client.get(home), "/logout")
                response = client.post(self.stage_action, data={**form, **other_form, "stage": "nurture"})
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.saved(), before)

    def test_r2077_stale_display_and_terminal_stage_are_protected(self):
        form = self.form()
        activity_path = f"{self.account_page}/activities"
        activity = self.riya.post(activity_path, data={
            **self.form_data(self.riya.get(f"{activity_path}/new"), activity_path),
            "channel": "call", "outcome": "no_answer",
        })
        self.assertEqual(activity.status_code, 303)
        self.assertEqual(self.saved()[0][0], "working")
        response = self.riya.post(self.stage_action, data={**form, "stage": "nurture"})
        self.assertEqual(response.status_code, 409)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE account_work SET stage = 'handed_off' WHERE account_id = ?", (self.company,))
        terminal = self.riya.get(self.account_page)
        self.assertNotIn(b"Move to Nurture", terminal.data)
        response = self.riya.post(self.stage_action, data={**form, "expected_stage": "handed_off", "stage": "nurture"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.saved()[0][0], "handed_off")
        self.assertEqual(self.saved()[1], [])


@unittest.skipUnless(queue_tests.TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresAccountStageTest(queue_tests.PostgresDatabase, AccountStageTest):
    pass
