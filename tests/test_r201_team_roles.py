import json
import os
import unittest
from contextlib import closing
from pathlib import Path
from secrets import token_urlsafe
from unittest.mock import patch
from uuid import uuid4

from app import create_app
from crm_store import connect, initialize
from pilot_web import configure_pilot_users
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, transaction
from workflow_store import initialize as initialize_workflow


class TeamRolesTest(unittest.TestCase):
    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True)
        self.users = self.saved_users()

    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"team-roles-{uuid4().hex}"
        folder.mkdir(parents=True)
        self.addCleanup(folder.rmdir)
        database = folder / "roles.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            self.addCleanup(database.with_name(database.name + suffix).unlink, missing_ok=True)
        return database

    def saved_users(self, domain="example.test"):
        with closing(connect(self.database, read_only=True)) as connection:
            return {row["email"].split("@")[0]: dict(row) for row in connection.execute(
                "SELECT * FROM users WHERE email LIKE ?", (f"%@{domain}",),
            )}

    def form(self, response, action):
        self.assertEqual(response.status_code, 200)
        parser = RenderedForm(action)
        parser.feed(response.get_data(as_text=True))
        self.assertTrue(parser.found, f"Missing form for {action}")
        self.assertTrue(parser.hidden.get("csrf_token"))
        return parser.hidden

    def login(self, name, password=DEMO_PASSWORD, *, app=None):
        client = (app or self.app).test_client()
        response = client.post("/login", data={
            **self.form(client.get("/login"), "/login"), "email": self.users[name]["email"], "password": password,
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(client.get(response.location).status_code, 200)
        return client

    def role_url(self, name):
        return f"/team/users/{self.users[name]['id']}/role"

    def change(self, client, name, role):
        url = self.role_url(name)
        data = self.form(client.get("/team"), url)
        return client.post(url, data={**data, "role": role})

    def audit(self):
        with closing(connect(self.database, read_only=True)) as connection:
            return [(row["actor_id"], json.loads(row["details"])) for row in connection.execute(
                "SELECT actor_id, details FROM audit_events WHERE action = 'user_role_changed' ORDER BY id",
            )]

    def test_admin_changes_and_audits_role_with_immediate_session_access(self):
        admin = self.login("admin")
        riya = self.login("riya")
        team = admin.get("/team")
        self.assertEqual(team.status_code, 200)
        self.assertIn(b"Riya Rao", team.data)
        self.assertEqual(riya.get("/assignment").status_code, 403)

        self.assertEqual(self.change(admin, "riya", "manager").status_code, 303)
        updated = self.saved_users()["riya"]
        self.assertEqual(updated["id"], self.users["riya"]["id"])
        self.assertEqual(updated["password_hash"], self.users["riya"]["password_hash"])
        self.assertEqual(updated["role"], "manager")
        self.assertEqual(riya.get("/assignment").status_code, 200)
        self.assertEqual(self.change(admin, "riya", "manager").status_code, 303)
        self.assertEqual(self.audit(), [(self.users["admin"]["id"], {
            "user_id": updated["id"], "before": {"role": "sdr"}, "after": {"role": "manager"},
        })])

    def test_only_admin_can_open_the_team_page_or_change_a_role(self):
        url = self.role_url("riya")
        for name in ("manager", "riya", "ae"):
            with self.subTest(name=name):
                client = self.login(name)
                with client.session_transaction() as session:
                    token = session["csrf"]
                self.assertEqual(client.get("/team").status_code, 403)
                self.assertEqual(client.post(url, data={"csrf_token": token, "role": "admin", "role_revision": 0})
                                 .status_code, 403)
        admin = self.login("admin")
        self.assertEqual(admin.post(url, data={"role": "admin", "role_revision": 0}).status_code, 400)
        self.assertEqual(self.change(admin, "riya", "viewer").status_code, 400)
        self.assertEqual(self.saved_users()["riya"]["role"], "sdr")
        self.assertEqual(self.audit(), [])

    def test_stale_forms_and_last_active_admin_are_rejected(self):
        admin = self.login("admin")
        riya = self.login("riya")
        self.assertEqual(self.change(admin, "admin", "sdr").status_code, 409)
        url = self.role_url("riya")
        stale = self.form(admin.get("/team"), url)
        self.assertEqual(self.change(admin, "riya", "admin").status_code, 303)
        self.assertEqual(admin.post(url, data={**stale, "role": "ae"}).status_code, 409)
        self.assertEqual(riya.get("/team").status_code, 200)
        demotion = self.change(admin, "admin", "sdr")
        self.assertEqual((demotion.status_code, demotion.location), (303, "/"))
        landing = admin.get(demotion.location, follow_redirects=True)
        self.assertEqual((landing.status_code, landing.request.path), (200, "/today"))
        self.assertEqual(admin.get("/team").status_code, 403)
        self.assertEqual(self.change(riya, "riya", "manager").status_code, 409)
        self.assertEqual(len(self.audit()), 2)

    def test_role_migration_preserves_existing_users_and_can_repeat(self):
        database = self.database_target()
        initialize(database)
        with closing(connect(database)) as connection:
            initialize_workflow(connection)
            with transaction(connection):
                connection.execute("""
                    INSERT INTO users(name, email, role, timezone, password_hash)
                    VALUES ('Existing manager', 'legacy@example.test', 'manager', 'UTC', 'fixture')
                """)
                user_id = connection.execute("SELECT id FROM users WHERE email = 'legacy@example.test'").fetchone()[0]
            self.assertNotIn("role_revision", {row[1] for row in connection.execute("PRAGMA table_info(users)")})

        create_app(database)
        create_app(database)
        with closing(connect(database, read_only=True)) as connection:
            user = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        self.assertEqual((user["email"], user["role"], user["password_hash"], user["role_revision"]),
                         ("legacy@example.test", "manager", "fixture", 0))

    def test_hosted_pilot_provisioning_preserves_changed_role_and_ownership(self):
        passwords = {f"CRM_{role}_PASSWORD": token_urlsafe(20) for role in ("ADMIN", "MANAGER", "SDR")}
        with patch.dict(os.environ, passwords, clear=True), closing(connect(self.database)) as connection:
            configure_pilot_users(connection)
        self.users = self.saved_users("nunify.com")
        riya_id = self.users["riya"]["id"]
        with closing(connect(self.database)) as connection, transaction(connection):
            account_id = connection.execute("""
                INSERT INTO accounts(identity_key, name, domain, root_domain) VALUES (?, ?, ?, ?)
            """, ("pilot-acct", "Pilot Company", "pilot-company.example", "pilot-company.example")).lastrowid
            connection.execute("INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)", (account_id, riya_id))

        admin = self.login("admin", passwords["CRM_ADMIN_PASSWORD"])
        self.assertEqual(self.change(admin, "riya", "manager").status_code, 303)
        restarted = create_app(self.database)
        with patch.dict(os.environ, passwords, clear=True), closing(connect(self.database)) as connection:
            configure_pilot_users(connection)
            owner = connection.execute("SELECT owner_id FROM account_work WHERE account_id = ?", (account_id,)).fetchone()
        self.assertEqual(owner[0], riya_id)
        self.assertEqual(self.saved_users("nunify.com")["riya"]["id"], riya_id)
        self.assertEqual(self.saved_users("nunify.com")["riya"]["role"], "manager")
        riya = self.login("riya", passwords["CRM_SDR_PASSWORD"], app=restarted)
        self.assertEqual(riya.get("/assignment").status_code, 200)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run the PostgreSQL rehearsal.")
class PostgresTeamRolesTest(PostgresDatabase, TeamRolesTest):
    pass
