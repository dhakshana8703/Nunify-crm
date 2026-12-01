"""Manual contact identity checks through the account and contact forms."""

import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD


LEGACY_EMAIL = " Older@Example.Test "
LEGACY_LINKEDIN = "http://uk.linkedin.com/in/OLDER-PROFILE/?trk=saved"
EMAIL = "older@example.test"
LINKEDIN = "https://www.linkedin.com/in/older-profile"


class ContactDuplicateTest(unittest.TestCase):
    def database_target(self):
        directory = Path(__file__).resolve().parents[1] / "instance" / f"r208-contacts-{uuid4().hex}"
        directory.mkdir(parents=True)
        self.addCleanup(self.remove_fixture, directory)
        return directory / "contacts.sqlite3"

    @staticmethod
    def remove_fixture(directory):
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        with closing(connect(self.database)) as connection, connection:
            owner = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            self.account = self.create_account(connection, "example-team.test", owner)
            self.other_account = self.create_account(connection, "other-team.test", owner)
        self.rep = self.app.test_client()
        form = RenderedForm("/login")
        form.feed(self.rep.get("/login").get_data(as_text=True))
        self.assertEqual(self.rep.post("/login", data={
            "csrf_token": form.hidden["csrf_token"],
            "email": "riya@example.test", "password": DEMO_PASSWORD,
        }).status_code, 303)
        self.assertEqual(self.rep.get(f"/accounts/{self.account}").status_code, 200)
        self.contacts_path = f"/accounts/{self.account}/contacts"

    @staticmethod
    def create_account(connection, domain, owner):
        account = connection.execute("""
            INSERT INTO accounts(identity_key, name, domain) VALUES (?, ?, ?)
        """, (domain, domain, domain)).lastrowid
        connection.execute("INSERT INTO account_work(account_id, owner_id, revision) VALUES (?, ?, 1)",
                           (account, owner))
        return account

    def post(self, path, **fields):
        with self.rep.session_transaction() as session:
            csrf = session["csrf"]
        return self.rep.post(path, data={"csrf_token": csrf, "revision": 1, "details_revision": 0, **fields})

    def legacy_contact(self, *, archived=False):
        with closing(connect(self.database)) as connection, connection:
            return connection.execute("""
                INSERT INTO people(account_id, name, email, linkedin_url, deleted_at)
                VALUES (?, 'Saved legacy contact', ?, ?, ?)
            """, (self.account, LEGACY_EMAIL, LEGACY_LINKEDIN,
                  "2026-11-21T05:00:00+00:00" if archived else None)).lastrowid

    def assert_duplicate(self, response):
        self.assertEqual(response.status_code, 409)
        self.assertIn("already belongs to a contact on the account", response.get_data(as_text=True))
        self.assertNotIn("Saved legacy contact", response.get_data(as_text=True))

    def test_create_checks_normalized_legacy_email_and_linkedin(self):
        self.legacy_contact()
        for channel in ({"email": EMAIL}, {"linkedin_url": LINKEDIN}):
            with self.subTest(channel=channel):
                self.assert_duplicate(self.post(self.contacts_path, name="New contact", **channel))
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people").fetchone()[0], 1)

    def test_edit_checks_changed_identity_and_keeps_other_fields_editable(self):
        self.legacy_contact()
        for channel, value in (("email", EMAIL), ("linkedin_url", LINKEDIN)):
            with self.subTest(channel=channel):
                name = f"Manual contact for {channel}"
                email = f"{channel}@example.test"
                profile = f"https://www.linkedin.com/in/{channel}"
                self.assertEqual(self.post(self.contacts_path, name=name, email=email, linkedin_url=profile).status_code,
                                 303)
                with closing(connect(self.database, read_only=True)) as connection:
                    target = connection.execute("SELECT id FROM people WHERE name = ?", (name,)).fetchone()[0]
                path = f"{self.contacts_path}/{target}"
                self.assert_duplicate(self.post(path, **{channel: value}))
                self.assertEqual(self.post(path, title="Events", email=email, linkedin_url=profile).status_code, 303)
                with closing(connect(self.database, read_only=True)) as connection:
                    saved = connection.execute("""
                        SELECT email, linkedin_url, title, details_revision FROM people WHERE id = ?
                    """, (target,)).fetchone()
                self.assertEqual(tuple(saved), (email, profile, "Events", 1))

    def test_archived_identities_are_reserved_on_their_account_only(self):
        self.legacy_contact(archived=True)
        for channel in ({"email": EMAIL}, {"linkedin_url": LINKEDIN}):
            with self.subTest(channel=channel):
                self.assert_duplicate(self.post(self.contacts_path, name="New contact", **channel))
        self.assertEqual(self.post(f"/accounts/{self.other_account}/contacts", name="Other account contact",
                                   email=EMAIL, linkedin_url=LINKEDIN).status_code, 303)

    def test_absent_channels_and_unchanged_legacy_identity_can_save(self):
        contact = self.legacy_contact()
        with closing(connect(self.database)) as connection, connection:
            connection.execute("""
                INSERT INTO people(account_id, name, email, linkedin_url)
                VALUES (?, 'Previously duplicated row', ?, ?)
            """, (self.account, EMAIL, LINKEDIN))
        for title in ("First manual contact", "Second manual contact"):
            self.assertEqual(self.post(self.contacts_path, name=title).status_code, 303)
        self.assertEqual(self.post(f"{self.contacts_path}/{contact}", title="Current title", email=EMAIL,
                                   linkedin_url=LINKEDIN).status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            saved = connection.execute("""
                SELECT email, linkedin_url, title, origin FROM people WHERE id = ?
            """, (contact,)).fetchone()
        self.assertEqual(tuple(saved), (LEGACY_EMAIL, LEGACY_LINKEDIN, "Current title", "manual"))


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class PostgresContactDuplicateTest(PostgresDatabase, ContactDuplicateTest):
    pass
