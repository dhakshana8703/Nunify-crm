"""R2-01.3 exports through real authenticated CRM forms."""

import csv
import io
import json
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, transaction


EXPORT = "/assignment/export"
MEMBERSHIPS = "/team/memberships"


class AccountExportsCases:
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"account-exports-{uuid4().hex}"
        folder.mkdir(parents=True)
        self.addCleanup(folder.rmdir)
        path = folder / "crm.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            self.addCleanup(path.with_name(path.name + suffix).unlink, missing_ok=True)
        return path

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True)
        with closing(connect(self.database)) as db, transaction(db):
            self.users = {row["email"].split("@")[0]: dict(row) for row in db.execute("SELECT * FROM users")}
            self.account_ids = {}
            for key, name, owner in (
                ("members-accounts", "=Team Association", "riya"),
                ("other-accounts", "Other Association", "jordan"),
                ("unassigned-accounts", "Unassigned Association", None),
            ):
                domain = f"{key}.example"
                account_id = db.execute("""
                    INSERT INTO accounts(identity_key, name, domain, root_domain)
                    VALUES (?, ?, ?, ?)
                """, (key, name, domain, domain)).lastrowid
                self.account_ids[key] = account_id
                if owner:
                    db.execute("INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)",
                               (account_id, self.users[owner]["id"]))

    def form(self, page, action):
        self.assertEqual(page.status_code, 200)
        form = RenderedForm(action)
        form.feed(page.get_data(as_text=True))
        self.assertTrue(form.found, f"Cannot find POST form for {action}")
        self.assertTrue(form.hidden.get("csrf_token"))
        return form.hidden

    def login(self, username):
        client = self.app.test_client()
        response = client.post("/login", data={
            **self.form(client.get("/login"), "/login"),
            "email": self.users[username]["email"], "password": DEMO_PASSWORD,
        })
        self.assertEqual(response.status_code, 303)
        client.get(response.location)
        return client

    def export(self, client):
        response = client.post(EXPORT, data=self.form(client.get("/assignment"), EXPORT))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/csv")
        self.assertIn("attachment", response.headers["Content-Disposition"])
        return list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))

    def test_r2013_manager_export_is_team_only_and_admin_export_is_audited(self):
        admin = self.login("admin")
        manager = self.login("manager")
        self.assertEqual(self.export(manager), [])
        edit = f"{MEMBERSHIPS}/{self.users['manager']['id']}"
        form = self.form(admin.get(MEMBERSHIPS), edit)
        self.assertEqual(admin.post(edit, data={**form, "sdr_id": str(self.users["riya"]["id"])}).status_code, 303)

        team = self.export(manager)
        self.assertEqual([row["Account ID"] for row in team], [str(self.account_ids["members-accounts"])])
        self.assertEqual(team[0]["Company"], "'=Team Association")
        self.assertEqual({int(row["Account ID"]) for row in self.export(admin)}, set(self.account_ids.values()))
        with closing(connect(self.database)) as db:
            exports = list(db.execute("""
                SELECT actor_id, account_id, details FROM audit_events WHERE action = 'account_csv_export' ORDER BY id
            """))
        self.assertEqual(
            [(row["actor_id"], row["account_id"], json.loads(row["details"])) for row in exports],
            [(self.users["manager"]["id"], None, {"scope": "team", "rows": 0}),
             (self.users["manager"]["id"], None, {"scope": "team", "rows": 1}),
             (self.users["admin"]["id"], None, {"scope": "all", "rows": 3})],
        )

    def test_r2013_unsafe_membership_edits_and_non_staff_exports_are_rejected(self):
        admin = self.login("admin")
        manager = self.login("manager")
        for username in ("riya", "ae"):
            rep = self.login(username)
            with rep.session_transaction() as session:
                token = session["csrf"]
            self.assertEqual(rep.post(EXPORT, data={"csrf_token": token}).status_code, 403)
        self.assertEqual(admin.post(EXPORT).status_code, 400)
        self.assertEqual(manager.get(MEMBERSHIPS).status_code, 403)
        edit = f"{MEMBERSHIPS}/{self.users['manager']['id']}"
        form = self.form(admin.get(MEMBERSHIPS), edit)
        self.assertEqual(admin.post(edit, data={**form, "sdr_id": self.users["ae"]["id"]}).status_code, 400)
        self.assertEqual(admin.post(edit, data={**form, "sdr_id": self.users["riya"]["id"]}).status_code, 303)
        self.assertEqual(admin.post(edit, data={**form, "sdr_id": self.users["jordan"]["id"]}).status_code, 409)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET active = 0 WHERE id = ?", (self.users["riya"]["id"],))
        self.assertEqual(self.export(manager), [])


class SQLiteAccountExportsTest(AccountExportsCases, unittest.TestCase):
    pass


@unittest.skipUnless(TEST_URL, "CRM_TEST_POSTGRES_URL is not set")
class PostgresAccountExportsTest(PostgresDatabase, AccountExportsCases, unittest.TestCase):
    pass
