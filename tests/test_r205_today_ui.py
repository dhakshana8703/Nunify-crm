"""Rendered SDR Today checks for R2-05."""

import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone

import test_team_follow_up_queue as queue_tests
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import timestamp, transaction


OBSERVED = datetime(2026, 12, 1, 4, tzinfo=timezone.utc)
TODAY = "2026-12-01"
HEADINGS = (
    b"Replies and inbound needing response",
    b"Tasks due today and overdue",
    b"Accounts in the timing window",
    b"Newly assigned accounts",
)


class TodayUiTest(unittest.TestCase):
    fixture = queue_tests.TeamFollowUpQueueTest
    database_target = fixture.database_target
    add_account = fixture.add_account
    form_data = fixture.form_data
    login = fixture.login
    task_row = fixture.task_row
    insert_task = fixture.insert_task

    def setUp(self):
        self.fixture.setUp(self)
        self.app.config.update(CRM_CLOCK=lambda: OBSERVED)
        self.riya = self.login("riya", "/today")

    def account_for(self, db, name, owner="riya", *, event_date=None, assigned_at=None):
        key = name.lower().replace(" ", "-")
        account = self.add_account(db, key, name)
        db.execute("INSERT INTO account_work(account_id, owner_id, assigned_at) VALUES (?, ?, ?)",
                   (account, self.users[owner]["id"], assigned_at))
        if event_date:
            db.execute("UPDATE accounts SET next_event_date = ?, facts_as_of = ? WHERE id = ?",
                       (event_date, TODAY, account))
        return account

    def contact_for(self, db, account, name, status="not_contacted"):
        return db.execute("INSERT INTO people(account_id, name, outreach_status) VALUES (?, ?, ?)",
                          (account, name, status)).lastrowid

    def seed_sections(self, db):
        reply_account = self.account_for(db, "Zulu Replies")
        person = self.contact_for(db, reply_account, "Reply Contact", "replied")
        db.execute("""INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, occurred_at)
                          VALUES (?, ?, ?, 'email', 'replied', 'inbound', ?)""",
                   (reply_account, person, self.users["riya"]["id"], timestamp(OBSERVED)))
        tasks = self.account_for(db, "Yankee Tasks")
        self.insert_task(db, tasks, "riya", "Priority task", TODAY)
        self.account_for(db, "Alpha Timing", event_date="2027-05-01")
        self.account_for(db, "Beta Assignment", assigned_at=timestamp(OBSERVED))
        return tasks

    def assert_order(self, response, fragments):
        self.assertEqual(response.status_code, 200)
        positions = []
        for fragment in fragments:
            self.assertIn(fragment, response.data)
            positions.append(response.data.index(fragment))
        self.assertEqual(positions, sorted(positions))

    def test_r2051_and_r2055_personal_landing_and_empty_states(self):
        fresh = self.riya.get("/today")
        self.assertEqual(fresh.status_code, 200)
        self.assertIn(b"Ask your manager to assign your first account.", fresh.data)
        for label in ("Touches today", "Replies this week", "Positives this month"):
            self.assertIn(f"<dt>{label}</dt><dd>0</dd>".encode(), fresh.data)
        with closing(connect(self.database)) as db, transaction(db):
            self.account_for(db, "Owned With Nothing Due")
            peer = self.account_for(db, "Peer Company", owner="jordan")
            self.insert_task(db, peer, "jordan", "Peer private follow-up", TODAY)
        clear = self.riya.get("/today")
        self.assertIn(b"No items match this queue.", clear.data)
        self.assertNotIn(b"Peer private follow-up", clear.data)
        filtered = self.riya.get("/today?search=nonexistent")
        self.assertEqual(filtered.status_code, 200)
        self.assertIn(b"No items match this queue.", filtered.data)

    def test_r2052_populated_sections_follow_spec_for_each_sort(self):
        with closing(connect(self.database)) as db, transaction(db):
            self.seed_sections(db)
        for sort in ("priority", "account", "due"):
            with self.subTest(sort=sort):
                self.assert_order(self.riya.get(f"/today?sort={sort}"), (
                    HEADINGS[0], b"Replied from Reply Contact", HEADINGS[1], b"Priority task",
                    HEADINGS[2], b"Review upcoming event", HEADINGS[3], b"Review account evidence",
                ))

    def test_r2052_coverage_shows_work_without_claiming_permanent_assignment(self):
        assigned_at = timestamp(OBSERVED - timedelta(minutes=20))
        with closing(connect(self.database)) as db, transaction(db):
            self.account_for(db, "My recent assignment", assigned_at=assigned_at)
            covered = self.account_for(db, "Temporarily covered company", owner="jordan", assigned_at=assigned_at)
            person = self.contact_for(db, covered, "Cover reply contact", "replied")
            db.execute("""
                INSERT INTO coverages(account_id, owner_id, rep_id, starts_at, ends_at, created_by)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (covered, self.users["jordan"]["id"], self.users["riya"]["id"],
                  timestamp(OBSERVED - timedelta(hours=1)), timestamp(OBSERVED + timedelta(hours=1)),
                  self.users["manager"]["id"]))
            db.execute("""
                INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, occurred_at)
                VALUES (?, ?, ?, 'email', 'replied', 'inbound', ?)
            """, (covered, person, self.users["jordan"]["id"], timestamp(OBSERVED - timedelta(minutes=30))))
            self.insert_task(db, covered, "jordan", "Covered follow-up", "2026-11-30", person_id=person)
        page = self.riya.get("/today")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Replied from Cover reply contact", page.data)
        self.assertIn(b"Covered follow-up", page.data)
        assigned_section = page.data.split(b'aria-labelledby="today-assignments"', 1)[1].split(b"</section>", 1)[0]
        self.assertIn(b"My recent assignment", assigned_section)
        self.assertFalse(b"Temporarily covered company" in assigned_section,
                         "Temporary coverage appeared as a permanent assignment")

    def test_r2052_one_pagination_keeps_group_priority_over_account_sort(self):
        with closing(connect(self.database)) as db, transaction(db):
            tasks = self.seed_sections(db)
            for number in range(25):
                self.insert_task(db, tasks, "riya", f"Other task {number:02d}", TODAY)
        first = self.riya.get("/today?sort=account&page_size=25")
        self.assert_order(first, HEADINGS[:2])
        self.assertNotIn(HEADINGS[2], first.data)
        self.assertNotIn(HEADINGS[3], first.data)
        self.assertIn(b"sort=account&amp;page_size=25&amp;page=2", first.data)

        second = self.riya.get("/today?sort=account&page_size=25&page=2")
        self.assert_order(second, HEADINGS[1:])
        self.assertNotIn(HEADINGS[0], second.data)
        self.assertEqual(first.data.count(b'class="workflow-row"'), 25)
        self.assertEqual(second.data.count(b'class="workflow-row"'), 4)

    def test_r2053_person_context_search_and_quick_task_actions(self):
        with closing(connect(self.database)) as db, transaction(db):
            account = self.account_for(db, "Fixture Company")
            contact = self.contact_for(db, account, "Queue Organizer")
            self.insert_task(db, account, "riya", "Prepare meeting", TODAY, person_id=contact)
            task = db.execute("SELECT id FROM tasks WHERE title = 'Prepare meeting'").fetchone()[0]
        page = self.riya.get("/today?search=Queue%20Organizer")
        row = self.task_row(page, "Prepare meeting")
        for value in (
            b"Fixture Company", b"Queue Organizer", f'<time datetime="{TODAY}">'.encode(), b"Follow-up due",
            f'href="/accounts/{account}/contacts/{contact}"'.encode(), b"Log activity",
            b'name="snooze_days" value="1"', b'value="complete"',
        ):
            with self.subTest(value=value):
                self.assertIn(value, row)
        endpoint = f"/tasks/{task}"
        self.assertEqual(self.riya.post(endpoint, data={
            **self.form_data(page, endpoint), "action": "snooze", "snooze_days": "1",
        }).status_code, 303)
        self.assertNotIn(b"Prepare meeting", self.riya.get("/today").data)
        tomorrow = self.riya.get("/today?bucket=tomorrow")
        self.assertIn(b"Prepare meeting", tomorrow.data)
        self.assertNotIn(HEADINGS[1], tomorrow.data)
        self.assertEqual(self.riya.post(endpoint, data={
            **self.form_data(tomorrow, endpoint), "action": "complete",
        }).status_code, 303)
        self.assertNotIn(b"Prepare meeting", self.riya.get("/today?bucket=tomorrow").data)

    def test_r2053_delegated_rows_keep_contact_and_company_private(self):
        with closing(connect(self.database)) as db, transaction(db):
            account = self.account_for(db, "Peer Company", owner="jordan")
            contact = self.contact_for(db, account, "Private Contact")
            self.insert_task(db, account, "riya", "Delegated follow-up", "2026-11-30", person_id=contact)
            db.execute("UPDATE tasks SET note = 'Keep this note private' WHERE title = 'Delegated follow-up'")
        page = self.riya.get("/today")
        row = self.task_row(page, "Delegated follow-up")
        for value in (b"Peer Company", b'name="snooze_days"', b'value="complete"'):
            self.assertIn(value, row)
        for value in (b"Private Contact", b"Keep this note private", b"Log activity",
                      f'href="/accounts/{account}"'.encode()):
            self.assertNotIn(value, row)
        self.assertNotIn(b"Delegated follow-up", self.riya.get("/today?search=Private%20Contact").data)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresTodayUiTest(PostgresDatabase, TodayUiTest):
    pass
