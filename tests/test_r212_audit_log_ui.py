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
                self.assertEqual(client.get(PAGE, query_string={"search": "meeting-circle.example"}).status_code, 403)
                self.assertNotIn(b'href="/audit-log"', client.get(landing).data)

    def add_row(self, db, identifier, entity_id, at, *, actor="admin", action="account_deleted",
                entity="account", before=None, after=None):
        before = json.dumps(before) if before is not None else None
        after = json.dumps(after) if after is not None else None
        db.execute("""
            INSERT INTO audit_log(id, user_id, action, entity, entity_id, "before", "after", at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (identifier, self.users[actor]["id"], action, entity, entity_id, before, after, at))

    def test_company_name_and_domain_search_filter_and_paginate_the_same_account_entries(self):
        at = "2026-12-02T09:00:00.000000+00:00"
        with closing(connect(self.database)) as db, transaction(db):
            for number in range(26):
                self.add_row(db, 800 + number, str(self.company), at, action="assignment",
                             after={"owner_id": self.users["riya"]["id"]})
            self.add_row(db, 830, str(self.peer_company), at, action="assignment")
            self.add_row(db, 831, str(self.company), at, action="assignment", actor="manager")
            self.add_row(db, 832, str(self.company), at, action="account_deleted")
            self.add_row(db, 833, str(self.company), "2026-12-10T09:00:00.000000+00:00", action="assignment")
            db.execute("UPDATE accounts SET name = ? WHERE id = ?", ("Circle 50%_<North>", self.company))
            recorded = [tuple(row) for row in db.execute("SELECT * FROM audit_log ORDER BY id")]
        filters = {"user": self.users["admin"]["id"], "action": "assignment",
                   "from": "2026-12-02", "to": "2026-12-02", "page_size": 25}
        for search in ("CIRCLE 50%_<NORTH>", "TING-CIRCLE.EXA", "%_"):
            with self.subTest(search=search):
                page = self.admin.get(PAGE, query_string={**filters, "search": search})
                self.assertEqual(page.status_code, 200)
                self.assertIn(b"26 entries", page.data)
                self.assertIn(b"Page 1 of 2", page.data)
                last = self.admin.get(PAGE, query_string={**filters, "search": search, "page": 2})
                self.assertIn(b"Page 2 of 2", last.data)
                rows = last.get_data(as_text=True).split('<li class="workflow-row">')[1:]
                self.assertEqual(len(rows), 1)
                self.assertIn("Circle 50%_&lt;North&gt;", rows[0])
                self.assertIn("meeting-circle.example", rows[0])
                self.assertIn(f'href="/accounts/{self.company}"', rows[0])
                self.assertNotIn("<North>", rows[0])
        with closing(connect(self.database)) as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM audit_log ORDER BY id")], recorded)

    def test_historical_company_context_and_unrelated_matching_ids(self):
        at = "2026-12-02T09:00:00.000000+00:00"
        with closing(connect(self.database)) as db, transaction(db):
            retired = self.add_account(db, "retired-circle", "Retired Circle")
            db.execute("INSERT INTO account_merges(from_id, to_id, merged_at) VALUES (?, ?, ?)",
                       (retired, self.company, at))
            db.execute("UPDATE accounts SET deleted_at = ? WHERE id = ?", (at, self.peer_company))
            self.add_row(db, 850, str(retired), at)
            self.add_row(db, 851, str(self.peer_company), at)
            self.add_row(db, 852, str(self.company), at, action="user_role_changed", entity="user")
            invalid_id = f"{self.company}-legacy"
            self.add_row(db, 853, invalid_id, at)
        for account_id, name, domain, status in (
            (retired, "Retired Circle", "retired-circle.example", "merged"),
            (self.peer_company, "Planner Group", "planner-group.example", "archived"),
        ):
            with self.subTest(account_id=account_id):
                page = self.admin.get(PAGE, query_string={"search": domain})
                self.assertEqual(page.status_code, 200)
                self.assertIn(b"1 entry", page.data)
                row = page.get_data(as_text=True).split('<li class="workflow-row">')[1].split("</li>")[0]
                self.assertIn(name, row)
                self.assertIn(f"({status})", row)
                self.assertIn(f"Account {account_id}", row)
                self.assertNotIn("Meeting Circle", row)
                self.assertNotIn('href="/accounts/', row)
        for search in ("Meeting Circle", "meeting-circle.example"):
            with self.subTest(unrelated=search):
                self.assertIn(b"No audit entries match.", self.admin.get(PAGE, query_string={"search": search}).data)
        missing = self.admin.get(PAGE, query_string={"search": invalid_id})
        self.assertEqual(missing.status_code, 200)
        self.assertIn(f"Account {invalid_id}".encode(), missing.data)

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

    def test_actor_filter_distinguishes_duplicate_names_and_includes_inactive_actor(self):
        admin_id, manager_id = (self.users[role]["id"] for role in ("admin", "manager"))
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET name = 'Casey' WHERE id IN (?, ?)", (admin_id, manager_id))
            db.execute("UPDATE users SET active = 0 WHERE id = ?", (manager_id,))
            self.add_row(db, 701, "first-change", "2026-12-02T09:00:00.000000+00:00")
            self.add_row(db, 702, "second-change", "2026-12-02T10:00:00.000000+00:00", actor="manager")
        page = self.admin.get(PAGE, query_string={"user": f"0{manager_id}"})
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(b"first-change", page.data)
        self.assertIn(b"second-change", page.data)
        self.assertIn(f'value="{manager_id}" selected>Casey (#{manager_id})'.encode(), page.data)
        self.assertIn(f'value="{admin_id}">Casey (#{admin_id})'.encode(), page.data)
        self.assertIn(f"Casey (#{manager_id}) - Account".encode(), page.data)

    def test_manager_transfer_has_named_summary_above_unchanged_snapshots(self):
        manager = self.login("manager", "/assignment")
        self.fixture.assign(self, manager, self.company, "riya")
        self.fixture.assign(self, manager, self.company, "jordan")
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET name='Riya Rao', active=0 WHERE id=?", (self.users["riya"]["id"],))
            db.execute("UPDATE users SET name='Arjun Mehta' WHERE id=?", (self.users["jordan"]["id"],))
        response = self.admin.get(PAGE, query_string={"action": "assignment"})
        self.assertEqual(response.status_code, 200)
        heading, _, details = response.get_data(as_text=True).partition("<details")
        self.assertIn("Account owner changed from Riya Rao to Arjun Mehta.", heading)
        for role in ("riya", "jordan"):
            self.assertIn(f'"owner_id": {self.users[role]["id"]}', details)

    def test_owner_summary_distinguishes_duplicate_names_and_preserves_unknown_user_id(self):
        rep = self.users["riya"]["id"]
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET name='Casey <Test>' WHERE id IN (?, ?)", (rep, self.users["jordan"]["id"]))
            self.add_row(db, 701, "first-change", "2026-12-02T09:00:00.000000+00:00", action="assignment",
                         before={"owner_id": 99001}, after={"owner_id": rep})
        page = self.admin.get(PAGE, query_string={"action": "assignment"}).get_data(as_text=True)
        self.assertIn(f"Account owner changed from User #99001 to Casey &lt;Test&gt; (#{rep}).", page)
        self.assertNotIn("Casey <Test>", page)

    def test_r303_routing_and_reroute_summaries_resolve_ae_names(self):
        first, second = self.users["riya"]["id"], self.users["jordan"]["id"]
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET name='Neha Shah' WHERE id=?", (first,))
            db.execute("UPDATE users SET name='Jordan Lee' WHERE id=?", (second,))
            self.add_row(db, 720, "41", "2026-12-02T09:00:00.000000+00:00", action="handoff_created",
                         entity="handoff", after={"ae_id": first, "routing_reason": "region_round_robin",
                                                  "routing_region": "India"})
            self.add_row(db, 721, "41", "2026-12-02T10:00:00.000000+00:00", actor="manager", action="handoff_rerouted",
                         entity="handoff", before={"ae_id": first}, after={"ae_id": second, "method": "manual"})
            self.add_row(db, 722, "hubspot", "2026-12-02T11:00:00.000000+00:00", action="hubspot_default_ae_saved",
                         entity="config", after={"previous_ae_id": None, "ae_id": second, "revision": 2})
        page = self.admin.get(PAGE).get_data(as_text=True)
        self.assertIn("Marked positive and created a handoff for Neha Shah (India round robin).", page)
        self.assertIn("Rerouted handoff from Neha Shah to Jordan Lee.", page)
        self.assertIn("Set HubSpot default AE to Jordan Lee.", page)

    def test_unknown_actor_and_action_show_invalid_filter_error(self):
        for filters, message in (({"user": 999995}, "Choose a user"), ({"action": "unlisted"}, "Choose an action")):
            with self.subTest(filters=filters):
                response = self.admin.get(PAGE, query_string=filters)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message.encode(), response.data)

    def test_previous_admin_session_cannot_reopen_a_filtered_page_after_access_changes(self):
        actor = self.users["admin"]["id"]
        with closing(connect(self.database)) as db, transaction(db):
            self.add_row(db, 703, "admin-only-row", "2026-12-02T09:00:00.000000+00:00")
        url = PAGE + "?action=account_deleted"
        self.assertIn(b"admin-only-row", self.admin.get(url).data)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET role = 'manager' WHERE id = ?", (actor,))
        denied = self.admin.get(url)
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(b"admin-only-row", denied.data)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET active = 0 WHERE id = ?", (actor,))
        self.assertEqual(self.admin.get(url).location, "/login")

    def test_fall_back_day_shows_each_repeated_hour_with_its_offset(self):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET timezone = 'America/New_York' WHERE id = ?", (self.users["admin"]["id"],))
            self.add_row(db, 704, "first-hour", "2026-11-01T05:30:00.000000+00:00")
            self.add_row(db, 705, "second-hour", "2026-11-01T06:30:00.000000+00:00")
            self.add_row(db, 706, "next-midnight", "2026-11-02T05:00:00.000000+00:00")
        page = self.admin.get(PAGE + "?from=2026-11-01&to=2026-11-01&sort=oldest")
        self.assertLess(page.data.index(b"first-hour"), page.data.index(b"second-hour"))
        self.assertNotIn(b"next-midnight", page.data)
        self.assertIn(b"2026-11-01 01:30:00-04:00", page.data)
        self.assertIn(b"2026-11-01 01:30:00-05:00", page.data)

    def test_unverified_historical_time_has_a_label_and_is_outside_date_filters(self):
        with closing(connect(self.database)) as db, transaction(db):
            self.add_row(db, 707, "verified-entity", "2026-12-02T09:00:00.000000+00:00")
            self.add_row(db, 708, "unknown-entity", "2026-12-02 09:00")
            db.execute("UPDATE audit_log SET at_verified = 0 WHERE id = 708")
        for order in ("oldest", "newest"):
            with self.subTest(order=order):
                page = self.admin.get(PAGE + "?search=-entity&sort=" + order)
                self.assertLess(page.data.index(b"verified-entity"), page.data.index(b"unknown-entity"))
                self.assertIn(b"Time unverified", page.data)
                self.assertIn(b"2026-12-02 09:00", page.data)
                self.assertNotIn(b'datetime="2026-12-02 09:00"', page.data)
        filtered = self.admin.get(PAGE + "?from=2026-12-02&to=2026-12-02")
        self.assertIn(b"verified-entity", filtered.data)
        self.assertNotIn(b"unknown-entity", filtered.data)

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
