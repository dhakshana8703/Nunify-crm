"""Rendered task controls and scoped queue rows for R2-04."""

import re
import unittest
from contextlib import closing

import test_team_follow_up_queue as queue_tests
from crm_store import connect
from workflow_store import transaction


class TaskUiTest(unittest.TestCase):
    fixture = queue_tests.TeamFollowUpQueueTest
    database_target = fixture.database_target
    add_account = fixture.add_account
    form_data = fixture.form_data
    login = fixture.login
    assign = fixture.assign
    create_follow_up = fixture.create_follow_up
    insert_task = fixture.insert_task
    selected_queue = fixture.selected_queue
    task_row = fixture.task_row

    def setUp(self):
        self.fixture.setUp(self)
        self.manager = self.login("manager", "/assignment")
        self.riya = self.login("riya", "/today")
        self.assign(self.manager, self.company, "riya")
        self.account_url = f"/accounts/{self.company}"
        with closing(connect(self.database)) as db, transaction(db):
            self.contact_id = db.execute("""
                INSERT INTO people(account_id, name, email) VALUES (?, 'Organizer', 'organizer@example.test')
            """, (self.company,)).lastrowid
        self.contact_url = f"{self.account_url}/contacts/{self.contact_id}"

    def add_research_follow_up(self):
        action = f"{self.account_url}/tasks"
        response = self.riya.post(action, data={
            **self.form_data(self.riya.get(self.contact_url), action),
            "title": "Review conference notes", "due_on": "2026-11-27", "kind": "research",
            "note": "Private follow-up notes",
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.location, self.contact_url)
        with closing(connect(self.database, read_only=True)) as db:
            return db.execute("SELECT id FROM tasks WHERE title = 'Review conference notes'").fetchone()[0]

    def test_r2042_account_and_contact_forms_expose_task_details(self):
        for url in (self.account_url, self.contact_url):
            with self.subTest(url=url):
                page = self.riya.get(url)
                self.assertEqual(page.status_code, 200)
                select = re.search(rb'<select name="kind">(.*?)</select>', page.data, re.S)
                self.assertIsNotNone(select)
                self.assertEqual(set(re.findall(rb'<option value="(.*?)"', select[1])),
                                 {b"call", b"email", b"linkedin", b"research", b"other"})
                self.assertIn(b'<textarea name="note"', page.data)

        self.add_research_follow_up()
        for url in (self.account_url, self.contact_url):
            row = self.task_row(self.riya.get(url), "Review conference notes")
            self.assertIn(b"Research", row)
            self.assertIn(b"Private follow-up notes", row)

    def test_r2043_snooze_shortcuts_and_manager_reassign_are_separate_forms(self):
        self.create_follow_up(self.riya, self.company, "Prepare questions", "2026-11-27")
        manager_row = self.task_row(self.manager.get(self.selected_queue("riya")), "Prepare questions")
        forms = re.findall(rb"<form\b[^>]*>(.*?)</form>", manager_row, re.S)
        shortcut = next((form for form in forms if b'name="snooze_days"' in form), None)
        self.assertIsNotNone(shortcut)
        self.assertEqual(re.findall(rb'name="snooze_days" value="(\d+)"', shortcut), [b"1", b"3", b"7"])
        self.assertNotIn(b'name="due_on"', shortcut)
        self.assertIn(b'name="csrf_token"', shortcut)
        self.assertIn(b'name="bucket" value="all_open"', shortcut)
        self.assertIn(f'name="sdr" value="{self.users["riya"]["id"]}"'.encode(), shortcut)
        self.assertTrue(any(b'name="due_on"' in form and b'name="snooze_days"' not in form for form in forms))
        reassign = next((form for form in forms if b'value="reassign"' in form), None)
        self.assertIsNotNone(reassign)
        self.assertIn(f'name="expected_owner_id" value="{self.users["riya"]["id"]}"'.encode(), reassign)
        self.assertIn(b'<select name="owner_id"', reassign)
        self.assertIn(f'<option value="{self.users["jordan"]["id"]}">'.encode(), reassign)
        self.assertNotIn(f'<option value="{self.users["riya"]["id"]}">'.encode(), reassign)

        sdr_row = self.task_row(self.riya.get("/today"), "Prepare questions")
        self.assertIn(b'name="snooze_days"', sdr_row)
        self.assertNotIn(b'value="reassign"', sdr_row)

    def test_r2044_delegated_queue_task_keeps_company_details_private(self):
        task_id = self.add_research_follow_up()
        owner_row = self.task_row(self.riya.get("/today"), "Review conference notes")
        self.assertIn(f'href="{self.account_url}"'.encode(), owner_row)
        self.assertIn(b"Private follow-up notes", owner_row)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE tasks SET owner_id = ? WHERE id = ?", (self.users["jordan"]["id"], task_id))

        jordan = self.login("jordan", "/today")
        row = self.task_row(jordan.get("/today"), "Review conference notes")
        self.assertIn(b"Meeting Circle", row)
        self.assertIn(b"2026-11-27", row)
        self.assertIn(b"Mark complete", row)
        self.assertNotIn(f'href="{self.account_url}"'.encode(), row)
        self.assertNotIn(b"Log activity", row)
        self.assertNotIn(b"Private follow-up notes", row)

    def test_r2044_only_past_due_active_rows_are_visually_marked(self):
        with closing(connect(self.database)) as db, transaction(db):
            for title, day, state in (("Missed follow-up", "2026-11-26", "open"),
                                      ("Missed snoozed follow-up", "2026-11-26", "snoozed"),
                                      ("Due today", "2026-11-27", "open"),
                                      ("Completed follow-up", "2026-11-26", "done")):
                self.insert_task(db, self.company, "riya", title, day, person_id=self.contact_id, status=state)

        today = self.riya.get("/today")
        self.assertLess(today.data.index(b"Missed follow-up"), today.data.index(b"Due today"))
        for page in (today, self.manager.get(self.selected_queue("riya")),
                     self.riya.get(self.account_url), self.riya.get(self.contact_url)):
            for title in ("Missed follow-up", "Missed snoozed follow-up"):
                with self.subTest(url=page.request.path, title=title):
                    row = self.task_row(page, title)
                    self.assertIn(b'class="workflow-row is-overdue"', row)
                    self.assertIn(b'class="workflow-badge is-overdue">Overdue</span>', row)
            self.assertNotIn(b"is-overdue", self.task_row(page, "Due today"))
        self.assertNotIn(b"Completed follow-up", today.data)
        self.assertNotIn(b"is-overdue", self.task_row(self.riya.get(self.account_url), "Completed follow-up"))

    def test_r2042_form_retry_differs_from_a_separate_follow_up(self):
        action = f"{self.contact_url.rsplit('/contacts/', 1)[0]}/tasks"
        fields = {"title": "Review conference notes", "due_on": "2026-11-27", "kind": "research"}
        first = self.form_data(self.riya.get(self.contact_url), action)
        for form in (first, first, self.form_data(self.riya.get(self.contact_url), action)):
            self.assertEqual(self.riya.post(action, data={**form, **fields}).status_code, 303)
        with closing(connect(self.database, read_only=True)) as db:
            rows = db.execute("SELECT id, request_key FROM tasks WHERE account_id = ? ORDER BY id", (self.company,)).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(len({row["request_key"] for row in rows}), 2)
