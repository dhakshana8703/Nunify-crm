"""R2-02.5: outreach controls and badges shown on actual CRM routes."""

import re
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from workflow_store import DEMO_PASSWORD


class OutreachStatusUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(__file__).resolve().parents[1] / "instance" / f"r202-ui-{uuid4().hex}"
        cls.folder.mkdir(parents=True)
        cls.addClassCleanup(cls.remove_files)
        cls.database = cls.folder / "contacts.sqlite3"
        create_app(cls.database, demo=True)
        with closing(connect(cls.database)) as connection, connection:
            cls.has_outreach_status = any(row["name"] == "outreach_status" for row in connection.execute("PRAGMA table_info(people)"))
            ids = dict(connection.execute("SELECT email, id FROM users"))
            riya, jordan = ids["riya@example.test"], ids["jordan@example.test"]
            cls.account = cls.add_account(connection, "Zulu Group", "zulu.example", riya)
            alpha = cls.add_account(connection, "Alpha Group", "alpha.example", riya)
            other = cls.add_account(connection, "Peer Group", "peer.example", jordan)
            for number in range(1, 26):
                cls.add_contact(connection, cls.account, f"Cohort {number:02}", "replied")
            cls.add_contact(connection, alpha, "Cohort 99", "replied")
            cls.add_contact(connection, alpha, "Cohort Default", "not_contacted")
            cls.add_contact(connection, other, "Cohort Peer", "replied")
            cls.blocked = cls.add_contact(connection, cls.account, "Cohort Bounce", "bounced", blocked=True,
                                          email="restricted-channel@zulu.example", origin="apollo", unlocked=True)
            cls.opted_out = cls.add_contact(connection, cls.account, "Former Prospect", "opted_out", blocked=True)
            cls.locked = cls.add_contact(connection, cls.account, "Locked Prospect", "replied", origin="apollo",
                                         email="hidden-locked-channel@zulu.example")
            cls.unlocked = cls.add_contact(connection, cls.account, "Unlocked Prospect", "replied", origin="apollo",
                                           email="visible-unlocked-channel@zulu.example", unlocked=True)
            cls.manual_bounce = cls.add_contact(connection, cls.account, "Manual Bounce Prospect", "connected")
            cls.manual_opt_out = cls.add_contact(connection, cls.account, "Manual Opt-Out Prospect", "connected")
            cls.manual_hold = cls.add_contact(connection, cls.account, "Manual Hold Prospect", "connected")
        cls.app = create_app(cls.database, demo=True)
        cls.app.testing = True

    @classmethod
    def remove_files(cls):
        for path in cls.folder.iterdir():
            path.unlink()
        cls.folder.rmdir()

    @staticmethod
    def add_account(connection, name, domain, owner_id):
        account = connection.execute("""
            INSERT INTO accounts(identity_key, name, domain) VALUES (?, ?, ?) RETURNING id
        """, (domain, name, domain)).fetchone()[0]
        connection.execute("INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)", (account, owner_id))
        return account

    @classmethod
    def add_contact(cls, connection, account_id, name, status, *, blocked=False, email="", origin="manual", unlocked=False):
        person = connection.execute("""
            INSERT INTO people(account_id, name, status, do_not_contact, email, origin, unlocked)
            VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id
        """, (account_id, name, status, int(blocked), email, origin, int(unlocked))).fetchone()[0]
        if cls.has_outreach_status:
            connection.execute("UPDATE people SET outreach_status = ? WHERE id = ?", (status, person))
        return person

    def login(self, alias):
        client = self.app.test_client()
        self.assertEqual(client.get("/login").status_code, 200)
        result = client.post("/login", data={
            "email": f"{alias}@example.test", "password": DEMO_PASSWORD, "csrf_token": self.csrf(client),
        })
        self.assertEqual(result.status_code, 303)
        return client

    @staticmethod
    def csrf(client):
        with client.session_transaction() as session:
            return session["csrf"]

    def contact_url(self, person):
        return f"/accounts/{self.account}/contacts/{person}"

    def test_all_outreach_statuses_are_offered_and_invalid_filters_are_rejected(self):
        client = self.login("riya")
        page = client.get("/people")
        self.assertEqual(page.status_code, 200)
        select = re.search(rb'<select name="outreach_status">(.*?)</select>', page.data, re.S)
        self.assertIsNotNone(select)
        self.assertEqual(re.findall(rb'<option value="([^"]*)"', select[1]), [
            b"", b"not_contacted", b"in_sequence", b"replied", b"connected", b"positive", b"not_interested",
            b"wrong_person", b"bounced", b"opted_out", b"handed_off",
        ])
        empty = client.get("/people?outreach_status=in_sequence")
        self.assertEqual(empty.status_code, 200)
        self.assertIn(b'"in_sequence" selected', empty.data)
        self.assertIn(b"No contacts match these filters.", empty.data)
        self.assertEqual(client.get("/people?outreach_status=unlocked").status_code, 400)

    def test_filter_search_sort_and_pagination_work_together_without_peer_rows(self):
        client = self.login("riya")
        query = "/people?outreach_status=replied&search=Cohort&sort=account&page_size=25&show_suppressed=1"
        first = client.get(query)
        self.assertEqual(first.status_code, 200)
        self.assertIn(b'"replied" selected', first.data)
        self.assertIn(b"26 contacts", first.data)
        self.assertIn(b"Page 1 of 2", first.data)
        self.assertIn(b'class="workflow-badge">Replied</span>', first.data)
        self.assertLess(first.data.index(b"Cohort 99"), first.data.index(b"Cohort 01"))
        for excluded in (b"Cohort 25", b"Cohort Peer", b"Cohort Default", b"Cohort Bounce"):
            self.assertNotIn(excluded, first.data)
        next_page = re.search(rb'rel="next" href="([^"]+)"', first.data)[1].decode().replace("&amp;", "&")
        self.assertEqual(next_page, query + "&page=2")
        second = client.get(next_page)
        self.assertIn(b"Page 2 of 2", second.data)
        self.assertIn(b"Cohort 25", second.data)
        self.assertNotIn(b"Cohort 99", second.data)

    def test_locked_and_unlocked_apollo_contacts_share_outreach_status(self):
        client = self.login("riya")
        for target, apollo_label in ((self.locked, b"Locked candidate"), (self.unlocked, b"Previously unlocked")):
            detail = client.get(self.contact_url(target))
            self.assertEqual(detail.status_code, 200)
            self.assertIn(b'class="workflow-badge">Replied</span>', detail.data)
            self.assertIn(apollo_label, detail.data)
            self.assertIn(b'name="expected_status" value="replied"', detail.data)
        search = client.get("/people?search=hidden-locked-channel&outreach_status=replied")
        self.assertIn(b"No contacts match these filters.", search.data)
        self.assertIn(b"Unlocked Prospect", client.get("/people?search=visible-unlocked-channel").data)

    def test_show_suppressed_keeps_specific_badges_without_contact_channels(self):
        owner, peer = self.login("riya"), self.login("jordan")
        for status, target, name, badge in (
            ("bounced", self.blocked, b"Cohort Bounce", b"Bounced"),
            ("opted_out", self.opted_out, b"Former Prospect", b"Opted out"),
        ):
            with self.subTest(status=status):
                query = f"/people?outreach_status={status}"
                self.assertIn(b"No contacts match these filters.", owner.get(query).data)
                path = self.contact_url(target)
                self.assertEqual(owner.get(path).status_code, 404)
                audit_path = path + "?show_suppressed=1"
                self.assertEqual(peer.get(audit_path).status_code, 403)
                detail = owner.get(audit_path)
                self.assertEqual(detail.status_code, 200)
                self.assertIn(b"Suppressed contact", detail.data)
                listing = owner.get(query + "&show_suppressed=1").data
                self.assertIn(name, listing)
                for html in (detail.data, listing):
                    self.assertIn(b'class="workflow-badge">' + badge + b"</span>", html)
                    self.assertIn(b'class="workflow-badge is-blocked">Suppressed</span>', html)
                    self.assertNotIn(b"restricted-channel@zulu.example", html)
                self.assertIn(b"No contacts match these filters.", peer.get(query + "&show_suppressed=1").data)
        search = owner.get("/people?show_suppressed=1&outreach_status=bounced&search=restricted-channel")
        self.assertIn(b"No contacts match these filters.", search.data)

    def test_protective_status_actions_redirect_to_the_saved_outreach_badge(self):
        client = self.login("riya")
        for person, command, badge in (
            (self.manual_bounce, "bounced", b"Bounced"),
            (self.manual_opt_out, "opted_out", b"Opted out"),
            (self.manual_hold, "do_not_contact", b"Connected"),
        ):
            with self.subTest(command=command):
                path = self.contact_url(person)
                self.assertEqual(client.get(path).status_code, 200)
                response = client.post(path + "/status", data={
                    "csrf_token": self.csrf(client), "revision": 0, "details_revision": 0,
                    "expected_status": "connected", "status": command,
                })
                self.assertEqual((response.status_code, response.location), (303, path + "?show_suppressed=1"))
                page = client.get(response.location)
                self.assertIn(b'class="workflow-badge">' + badge + b"</span>", page.data)
                self.assertIn(b'class="workflow-badge is-blocked">Suppressed</span>', page.data)


if __name__ == "__main__":
    unittest.main()
