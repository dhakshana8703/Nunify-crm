import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, transaction


class ContactDetailsTest(unittest.TestCase):
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r208-details-{uuid4().hex}"
        folder.mkdir(parents=True)
        self.addCleanup(folder.rmdir)
        path = folder / "crm.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            self.addCleanup(path.with_name(path.name + suffix).unlink, missing_ok=True)
        return path

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()
        login = RenderedForm("/login")
        login.feed(self.client.get("/login").get_data(as_text=True))
        self.assertEqual(self.client.post("/login", data={
            **login.hidden, "email": "riya@example.test", "password": DEMO_PASSWORD,
        }).status_code, 303)
        with closing(connect(self.database)) as db, transaction(db):
            self.account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain)
                VALUES ('contact-details', 'Contact Details Fixture', 'contact-details.example')
            """).lastrowid
            owner = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            db.execute("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'assigned')",
                       (self.account, owner))

    def add_saved_contact(self, name, *, email="", origin="manual", unlocked=False, verified=False, phone="",
                          linkedin=""):
        with closing(connect(self.database)) as db, transaction(db):
            return db.execute("""
                INSERT INTO people(account_id, name, email, origin, unlocked, email_verified, phone, linkedin_url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (self.account, name, email, origin, int(unlocked), int(verified), phone, linkedin)).lastrowid

    def render_contact(self, person, query=""):
        response = self.client.get(f"/accounts/{self.account}/contacts/{person}{query}")
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_r2081_contact_email_status_covers_absent_locked_and_verified(self):
        no_email = self.add_saved_contact("No Email Fixture")
        locked = self.add_saved_contact(
            "Locked Fixture", email="private@example.test", origin="apollo", phone="555-0109",
            linkedin="https://www.linkedin.com/in/private-fixture",
        )
        verified = self.add_saved_contact(
            "Verified Fixture", email="verified@example.test", origin="apollo", unlocked=True, verified=True,
        )
        self.assertIn("<dt>Email</dt><dd>No saved email</dd>", self.render_contact(no_email))
        locked_html = self.render_contact(locked)
        self.assertIn("<dt>Email</dt><dd>Locked</dd>", locked_html)
        for channel in ("private@example.test", "555-0109", "/in/private-fixture"):
            self.assertNotIn(channel, locked_html)
        self.assertIn("<dt>Email</dt><dd>verified@example.test · Verified</dd>", self.render_contact(verified))

    def test_r2081_saved_legacy_link_resolves_without_rewriting_and_lookalike_stays_unlinked(self):
        original = "http://uk.linkedin.com/in/Legacy-Profile/?trk=fixture#bio"
        legacy = self.add_saved_contact("Legacy Profile Fixture", linkedin=original)
        lookalike = "https://linkedin.com.example.test/in/lookalike"
        invalid = self.add_saved_contact("Untrusted Profile Fixture", linkedin=lookalike)

        rendered = self.render_contact(legacy)
        self.assertIn('href="https://www.linkedin.com/in/legacy-profile"', rendered)
        self.assertIn(f'value="{original}"', rendered)
        self.assertNotIn(f'href="{lookalike}"', self.render_contact(invalid))
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT linkedin_url FROM people WHERE id = ?", (legacy,)).fetchone()[0],
                             original)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresContactDetailsTest(PostgresDatabase, ContactDetailsTest):
    pass
