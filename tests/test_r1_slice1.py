"""Focused regression checks for Slice 1: R1-11 Platform/bulk/save-view and R1-03 audit projection."""

import re
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app
from crm_store import connect
from workflow_store import timestamp


class Slice1WorkspaceAndAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "slice1.sqlite3"
        self.app = create_app(self.db_path, demo=True)
        self.app.config["SECRET_KEY"] = "slice1-secret"
        now_iso = timestamp()
        with closing(connect(self.db_path)) as db, db:
            self.riya_id = db.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            self.a_open = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, platform, platform_detail) "
                "VALUES ('s1-open', 'Open Assoc', 'open-assoc.example', 'open-assoc.example', 'Association', 'cvent', '')"
            ).lastrowid
            self.a_supp = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, platform) "
                "VALUES ('s1-supp', 'Blocked Assoc', 'blocked-assoc.example', 'blocked-assoc.example', 'Association', 'unknown')"
            ).lastrowid
            self.a_prot = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, platform) "
                "VALUES ('s1-prot', 'Won Assoc', 'won-assoc.example', 'won-assoc.example', 'Association', 'none')"
            ).lastrowid
            db.execute("INSERT INTO account_work(account_id, stage, owner_id, revision) VALUES (?, 'discovered', NULL, 0)", (self.a_open,))
            db.execute("INSERT INTO account_work(account_id, stage, owner_id, revision) VALUES (?, 'discovered', NULL, 0)", (self.a_supp,))
            db.execute("INSERT INTO account_work(account_id, stage, owner_id, revision) VALUES (?, 'won', ?, 0)", (self.a_prot, self.riya_id))
            db.execute("INSERT INTO suppression(kind, value, reason, source, created_at) VALUES ('domain', 'blocked-assoc.example', 'customer', 'manual', ?)", (now_iso,))
            db.execute("UPDATE accounts SET suppressed=1, suppress_reason='customer' WHERE id=?", (self.a_supp,))

    def tearDown(self):
        self.tmp.cleanup()

    def _login(self, client, email):
        html = client.get("/login").get_data(as_text=True)
        tok = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)
        resp = client.post("/login", data={"email": email, "password": "nunify-demo", "csrf_token": tok})
        self.assertEqual(resp.status_code, 303)
        page = client.get("/assignment").get_data(as_text=True)
        if 'name="csrf_token"' in page:
            return re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
        return tok

    def test_assignment_shows_platform_and_save_view(self):
        with self.app.test_client() as client:
            self._login(client, "admin@example.test")
            html = client.get("/assignment?filter=all&show_suppressed=1").get_data(as_text=True)
            self.assertIn("<dt>Platform</dt>", html)
            self.assertIn("Cvent", html)
            self.assertIn("Save current view", html)

    def test_bulk_disqualify_respects_suppression_and_protected_stage(self):
        with self.app.test_client() as client:
            tok = self._login(client, "manager@example.test")
            resp = client.post("/assignment/bulk-action", data={
                "csrf_token": tok,
                "bulk_action": "disqualified",
                "disqualification_reason": "wrong_fit",
                "account": [f"{self.a_open}:0", f"{self.a_supp}:0", f"{self.a_prot}:0"],
            })
            self.assertEqual(resp.status_code, 303)
            with closing(connect(self.db_path)) as db:
                stages = {r["id"]: r["stage"] for r in db.execute(
                    "SELECT a.id, w.stage FROM accounts a JOIN account_work w ON w.account_id=a.id"
                )}
            self.assertEqual(stages[self.a_open], "disqualified")
            self.assertEqual(stages[self.a_supp], "discovered")
            self.assertEqual(stages[self.a_prot], "won")

    def test_account_name_edit_projects_into_audit_log(self):
        with self.app.test_client() as client:
            tok = self._login(client, "admin@example.test")
            detail = client.get(f"/accounts/{self.a_open}").get_data(as_text=True)
            ver = re.search(r'name="version"[^>]*value="([^"]+)"', detail).group(1)
            r = client.post(f"/accounts/{self.a_open}/name", data={
                "csrf_token": tok, "decision": "manual", "version": ver,
                "name": "Renamed Cleanly Org", "reason": "Verified spelling",
            })
            self.assertEqual(r.status_code, 303)
            aud = client.get("/audit-log").get_data(as_text=True)
            self.assertIn("Changed account name from Open Assoc to Renamed Cleanly Org.", aud)

    def test_sdr_cannot_run_bulk_action(self):
        with self.app.test_client() as client:
            html = client.get("/login").get_data(as_text=True)
            tok = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)
            client.post("/login", data={"email": "riya@example.test", "password": "nunify-demo", "csrf_token": tok})
            today_html = client.get("/today").get_data(as_text=True)
            ptok = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', today_html).group(1)
            resp = client.post("/assignment/bulk-action", data={
                "csrf_token": ptok, "bulk_action": "nurture", "account": [f"{self.a_open}:0"],
            })
            self.assertEqual(resp.status_code, 403)
