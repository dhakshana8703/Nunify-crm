"""R2-06.4 request submission and staff inbox through the normal screens."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from flask import request

import test_team_follow_up_queue as queue_tests
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


POST = "/my-accounts/requests"
INBOX = "/assignment/requests"
POOL = "/my-accounts?filter=pool"
ACTION = "more_accounts_requested"


class AccountRequestsTest(unittest.TestCase):
    fixture = queue_tests.TeamFollowUpQueueTest
    database_target = fixture.database_target
    add_account = fixture.add_account
    form_data = fixture.form_data
    login = fixture.login

    def setUp(self):
        self.fixture.setUp(self)
        self.revoke_on_post = False

        @self.app.before_request
        def revoke_after_initial_authentication():
            if self.revoke_on_post and request.method == "POST" and request.path == POST:
                with closing(connect(self.database)) as db, transaction(db):
                    db.execute("UPDATE users SET active = 0 WHERE id = ?", (self.users["riya"]["id"],))

        self.riya = self.login("riya", "/today")

    def send(self, client, key, note=""):
        fields = self.form_data(client.get("/my-accounts"), "/logout")
        return client.post(POST, data={**fields, "action_key": key, "note": note})

    def request_rows(self):
        with closing(connect(self.database, read_only=True)) as db:
            return [tuple(row) for row in db.execute("""
                SELECT actor_id, account_id, details, created_at FROM audit_events WHERE action = ? ORDER BY id
            """, (ACTION,))]

    def ownership(self):
        with closing(connect(self.database, read_only=True)) as db:
            return [tuple(row) for row in db.execute("SELECT * FROM account_work ORDER BY account_id")]

    def test_r2064_sdr_can_send_from_both_views_and_staff_can_find_request(self):
        before = self.ownership()
        form = self.form_data(self.riya.get("/my-accounts"), POST)
        self.assertTrue(form.get("action_key"))
        pool_form = self.form_data(self.riya.get(POOL), POST)
        self.assertTrue(pool_form.get("action_key"))
        sent = self.riya.post(POST, data={**pool_form, "note": "  More event organizations please.  "})
        self.assertEqual((sent.status_code, sent.location), (303, POOL))
        self.assertIn(b"Account request sent.", self.riya.get(sent.location).data)
        self.assertEqual(self.ownership(), before)

        for user, landing in (("manager", "/assignment"), ("admin", "/sources")):
            with self.subTest(user=user):
                staff = self.login(user, landing)
                assignments = staff.get("/assignment")
                self.assertIn(b'href="/assignment/requests"', assignments.data)
                self.assertIn(b"Account requests (1)", assignments.data)
                inbox = staff.get(INBOX)
                self.assertEqual(inbox.status_code, 200)
                self.assertIn(b"Riya Rao", inbox.data)
                self.assertIn(b"More event organizations please.", inbox.data)
                self.assertIn(b'<time datetime="', inbox.data)
                self.assertIn(b"More event organizations please.", staff.get(INBOX).data)
        self.assertEqual(self.request_rows()[0][:2], (self.users["riya"]["id"], None))

    def test_r2064_optional_note_validation_and_replay(self):
        self.assertEqual(self.send(self.riya, "blank", " \n ").status_code, 303)
        self.assertEqual(self.send(self.riya, "blank").status_code, 303)
        self.assertEqual(self.send(self.riya, "blank", "Different note").status_code, 409)
        self.assertEqual(self.send(self.riya, "oversized", "n" * 2001).status_code, 400)
        self.assertEqual(self.send(self.riya, "").status_code, 400)
        jordan = self.login("jordan", "/today")
        self.assertEqual(self.send(jordan, "blank", "Another SDR's request").status_code, 303)
        self.assertEqual(len(self.request_rows()), 2)

        page = self.login("manager", "/assignment").get(INBOX)
        self.assertIn(b"No note provided.", page.data)
        self.assertIn(b"Another SDR", page.data)

    def test_r2064_permissions_csrf_and_current_role(self):
        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get(INBOX).location, "/login")
        self.assertEqual(anonymous.post(POST).location, "/login")
        self.assertEqual(self.riya.get(INBOX).status_code, 403)
        self.assertEqual(self.riya.post(POST, data={"action_key": "no-csrf"}).status_code, 400)
        for user, landing in (("manager", "/assignment"), ("admin", "/sources"), ("ae", "/handoffs")):
            with self.subTest(user=user):
                client = self.login(user, landing)
                fields = self.form_data(client.get(landing), "/logout")
                self.assertEqual(client.post(POST, data={**fields, "action_key": "bad-role"}).status_code, 403)
                if user == "ae":
                    self.assertEqual(client.get(INBOX).status_code, 403)
                else:
                    self.assertNotIn(b"Request more accounts", client.get("/my-accounts").data)

        self.revoke_on_post = True
        self.assertEqual(self.send(self.riya, "revoked").status_code, 403)
        self.assertEqual(self.request_rows(), [])

    def test_r2064_simultaneous_submission_creates_one_request(self):
        second_session = self.login("riya", "/today")
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.send, self.riya, "same-form", "Sales requests")
            second = workers.submit(self.send, second_session, "same-form", "Sales requests")
            self.assertEqual([first.result().status_code, second.result().status_code], [303, 303])
        self.assertEqual(len(self.request_rows()), 1)

    def test_r2064_inbox_search_paging_and_safe_notes(self):
        for number in range(25):
            self.assertEqual(self.send(self.riya, f"request-{number}", f"Outbound team {number:02d}").status_code, 303)
        self.assertEqual(self.send(self.riya, "escaped", "<script>Directory</script>").status_code, 303)
        staff = self.login("manager", "/assignment")
        first = staff.get(INBOX)
        second = staff.get(f"{INBOX}?page=2")
        self.assertNotIn(b"Outbound team 00", first.data)
        self.assertIn(b"Outbound team 00", second.data)
        self.assertIn(b"Page 2 of 2", second.data)
        filtered = staff.get(f"{INBOX}?search=diRECTory")
        self.assertIn(b"&lt;script&gt;Directory&lt;/script&gt;", filtered.data)
        self.assertNotIn(b"<script>Directory</script>", filtered.data)
        self.assertNotIn(b"Outbound team", filtered.data)
        self.assertIn(b"No account requests match.", staff.get(f"{INBOX}?search=unmatched").data)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresAccountRequestsTest(PostgresDatabase, AccountRequestsTest):
    pass
