"""R2-12.3 role and rendered audit-log acceptance checks."""

import json
import unittest
from contextlib import closing

import test_team_follow_up_queue as queue_tests
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


PAGE = "/audit-log"


class AuditLogUiTest(unittest.TestCase):
    fixture = queue_tests.TeamFollowUpQueueTest
    database_target = fixture.database_target
    add_account = fixture.add_account
    form_data = fixture.form_data
    login = fixture.login

    def setUp(self):
        self.fixture.setUp(self)
        self.admin = self.login("admin", "/sources")

    def test_r2123_admin_navigation_and_server_role_boundary(self):
        page = self.admin.get(PAGE)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'<h1>Audit log</h1>', page.data)
        self.assertIn(b'href="/audit-log"', self.admin.get("/sources").data)
        self.assertEqual(self.app.test_client().get(PAGE).location, "/login")
        for role, landing in (("manager", "/assignment"), ("riya", "/today"), ("ae", "/handoffs")):
            with self.subTest(role=role):
                client = self.login(role, landing)
                self.assertEqual(client.get(PAGE + "?action=account_deleted").status_code, 403)
                self.assertNotIn(b'href="/audit-log"', client.get(landing).data)

    def add_row(self, db, identifier, entity_id, at, *, actor="admin", action="account_deleted", before=None, after=None):
        before = json.dumps(before) if before is not None else None
        after = json.dumps(after) if after is not None else None
        db.execute("""
            INSERT INTO audit_log(id, user_id, action, entity, entity_id, "before", "after", at)
            VALUES (?, ?, ?, 'account', ?, ?, ?, ?)
        """, (identifier, self.users[actor]["id"], action, entity_id, before, after, at))

    def test_r2123_filters_by_user_action_and_inclusive_local_date(self):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET timezone = 'Asia/Kolkata' WHERE id = ?", (self.users["admin"]["id"],))
            self.add_row(db, 501, "out-before", "2026-12-01T18:29:59.999999+00:00")
            self.add_row(db, 502, "begin-day", "2026-12-01T18:30:00.000000+00:00",
                         before={"deleted": False}, after={"deleted": True})
            self.add_row(db, 503, "end-day", "2026-12-02T18:29:59.999999+00:00")
            self.add_row(db, 504, "out-next-day", "2026-12-02T18:30:00.000000+00:00")
            self.add_row(db, 505, "other-actor", "2026-12-02T09:00:00.000000+00:00", actor="manager")
            self.add_row(db, 506, "other-action", "2026-12-02T09:00:00.000000+00:00",
                         action="account_merge")

        filters = f"?user={self.users['admin']['id']}&action=account_deleted&from=2026-12-02&to=2026-12-02"
        page = self.admin.get(PAGE + filters)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Asia/Kolkata", page.data)
        for value in (b"begin-day", b"end-day", b"2026-12-02 00:00:00", b"2026-12-02 23:59:59",
                      b'"deleted": false', b'"deleted": true', b"Snapshot unavailable"):
            self.assertIn(value, page.data)
        for value in (b"out-before", b"out-next-day", b"other-actor", b"other-action"):
            self.assertNotIn(value, page.data)
        self.assertEqual(self.admin.get(PAGE + "?user=999999999999999999999").status_code, 400)
        self.assertEqual(self.admin.get(PAGE + "?from=2026-02-30").status_code, 400)
        self.assertEqual(self.admin.get(PAGE + "?from=2026-12-03&to=2026-12-02").status_code, 400)

    def test_r2123_search_pagination_sort_and_snapshot_escaping(self):
        with closing(connect(self.database)) as db, transaction(db):
            for number in range(27):
                self.add_row(db, 600 + number, f"result-{number:02}", "2026-12-02T12:00:00.000000+00:00")
            self.add_row(db, 700, "contains%value", "2026-12-02T12:00:00.000000+00:00",
                         after={"data": "<script>alert(1)</script>"})
        oldest = self.admin.get(PAGE + "?search=RESULT-&sort=oldest&page_size=25")
        self.assertEqual(oldest.status_code, 200)
        self.assertIn(b"result-00", oldest.data)
        self.assertNotIn(b"result-26", oldest.data)
        self.assertIn(b"Page 1 of 2", oldest.data)
        newest = self.admin.get(PAGE + "?search=result-&sort=newest&page_size=25")
        self.assertIn(b"result-26", newest.data)
        self.assertNotIn(b"result-00", newest.data)
        second = self.admin.get(PAGE + "?search=result-&sort=oldest&page_size=25&page=2")
        self.assertIn(b"result-26", second.data)
        self.assertNotIn(b"result-00", second.data)
        escaped = self.admin.get(PAGE + "?search=%25")
        self.assertIn(b"contains%value", escaped.data)
        self.assertNotIn(b"result-26", escaped.data)
        self.assertNotIn(b"<script>alert(1)</script>", escaped.data)
        self.assertIn(b"alert(1)", escaped.data)
        self.assertNotIn(b"contains%value", self.admin.get(PAGE + "?search=alert").data)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresAuditLogUiTest(PostgresDatabase, AuditLogUiTest):
    pass
