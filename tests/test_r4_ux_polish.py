"""Regression tests for minor R4 UX polish items on crm-test."""

import json
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_store import connect
from growth_store import SqlGrowthStore
import stage_cvent_recovery
from workflow_store import DEMO_PASSWORD, timestamp


class R4UxPolishTest(unittest.TestCase):
    def setUp(self):
        instance = Path(__file__).resolve().parents[1] / "instance"
        self.folder = instance / f"r4-ux-polish-{uuid4().hex}"
        self.folder.mkdir(parents=True)
        self.addCleanup(self.clean)
        self.database = self.folder / "test.sqlite3"
        self.app = create_app(self.database, demo=True)
        self.app.testing = True

    def clean(self):
        for path in self.folder.iterdir():
            path.unlink()
        self.folder.rmdir()

    def token(self, client):
        with client.session_transaction() as session:
            return session["csrf"]

    def login(self, client, role="admin"):
        self.assertEqual(client.get("/login").status_code, 200)
        resp = client.post("/login", data={
            "email": f"{role}@example.test", "password": DEMO_PASSWORD, "csrf_token": self.token(client),
        }, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)

    def _set_scoring(self, enabled):
        with closing(connect(self.database)) as db, db:
            rules = SqlGrowthStore(db).rules()
            rules["scoring_enabled"] = enabled
            SqlGrowthStore(db).save_rules(rules)

    def test_assignment_default_filter_and_round_robin_follow_scoring_toggle(self):
        with closing(connect(self.database)) as db, db:
            aid = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('disc-1', 'Discovered Assoc', 'disc1.example', 'disc1.example', 'Association')"
            ).lastrowid
            rep_id = db.execute("SELECT id FROM users WHERE role = 'sdr' ORDER BY id LIMIT 1").fetchone()[0]

        admin = self.app.test_client()
        self.login(admin, "admin")

        # Scoring defaults OFF: /assignment defaults to Unassigned and shows Discovered Assoc
        off_resp = admin.get("/assignment")
        self.assertEqual(off_resp.status_code, 200)
        self.assertIn(b"Discovered Assoc", off_resp.data)
        self.assertIn(b'<option value="unassigned" selected>', off_resp.data)

        # Round-robin preview succeeds for Discovered account while scoring is OFF
        rr_off = admin.post("/assignment/round-robin", data={
            "csrf_token": self.token(admin),
            "account": f"{aid}:0",
            "rep_id": str(rep_id),
            "cap": "5",
        })
        self.assertEqual(rr_off.status_code, 200)
        self.assertIn(b"Discovered Assoc", rr_off.data)

        # Explicit ?filter=qualified_unassigned still works even while scoring is OFF
        explicit_resp = admin.get("/assignment?filter=qualified_unassigned")
        self.assertEqual(explicit_resp.status_code, 200)
        self.assertNotIn(b"Discovered Assoc", explicit_resp.data)

        # When scoring is ON: default filter returns to qualified_unassigned and round-robin blocks Discovered
        self._set_scoring(True)
        on_resp = admin.get("/assignment")
        self.assertEqual(on_resp.status_code, 200)
        self.assertIn(b'<option value="qualified_unassigned" selected>', on_resp.data)
        self.assertNotIn(b"Discovered Assoc", on_resp.data)

        rr_on = admin.post("/assignment/round-robin", data={
            "csrf_token": self.token(admin),
            "account": f"{aid}:0",
            "rep_id": str(rep_id),
            "cap": "5",
        })
        self.assertEqual(rr_on.status_code, 409)

    def test_account_profile_shows_unrecognized_badge_without_facts_as_of(self):
        with closing(connect(self.database)) as db, db:
            aid = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('unrec-nofacts', 'NoFacts Vendor Assoc', 'nofacts.example', 'nofacts.example', 'Association')"
            ).lastrowid
            db.execute(
                "INSERT INTO qualifications(account_id, score, signals, observed_at, override, breakdown_json, rules_version) "
                "VALUES (?, 0, ?, ?, NULL, '[]', 1)",
                (aid, json.dumps([{"label": "Registration platform - Other detected (custom-vendor.example)", "points": 0, "url": ""}]), timestamp()),
            )
            # Confirm facts_as_of is NULL to exercise fallback path
            self.assertIsNone(db.execute("SELECT facts_as_of FROM accounts WHERE id = ?", (aid,)).fetchone()[0])

        admin = self.app.test_client()
        self.login(admin, "admin")
        resp = admin.get(f"/accounts/{aid}")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Unrecognized vendor", resp.data)

    def test_api_run_detail_header_shows_live_suppressed_and_eligible_counts(self):
        import re

        admin = self.app.test_client()
        self.login(admin, "admin")
        with closing(connect(self.database)) as db, db:
            db.execute(
                "INSERT INTO suppression(kind, value, reason, source, created_at) "
                "VALUES ('domain', 'blocked-polish.example', 'customer', 'manual', ?)",
                (timestamp(),),
            )
        key_resp = admin.post("/sources/keys", data={
            "slug": "polish-api", "name": "Polish API", "csrf_token": self.token(admin),
        })
        key = re.search(rb"<code>([A-Za-z0-9_-]{43})</code>", key_resp.data)[1].decode()
        machine = self.app.test_client()
        headers = {"Authorization": f"Bearer {key}"}
        run = machine.post("/api/ingest/polish-api/runs", json={"idempotency_key": "r1"}, headers=headers)
        rid = run.json["run_id"]
        machine.post(f"/api/ingest/polish-api/runs/{rid}/records", json={
            "idempotency_key": "b1", "batch_number": 1, "records": [
                {"source_id": "s1", "name": "Blocked", "domain": "blocked-polish.example"},
                {"source_id": "s2", "name": "Eligible", "domain": "eligible-polish.example"},
            ],
        }, headers=headers)
        done = machine.post(f"/api/ingest/polish-api/runs/{rid}/complete", json={"expected_batches": 1}, headers=headers)
        srid = done.json["source_run_id"]

        detail = admin.get(f"/sources/runs/{srid}")
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"1 suppressed", detail.data)
        self.assertIn(b"1 awaiting confirmation", detail.data)

    def test_directory_merge_candidate_is_preselected_in_link_dropdown(self):
        with closing(connect(self.database)) as db, db:
            aid = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('acgme-polish', 'ACGME Full Name', 'acgme.org', 'acgme.org', 'Association')"
            ).lastrowid
            db.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                "VALUES ('directory', 'DIR-ACGME-P', 'https://directoryofassociations.com/view/?di=999', 'dir.json', ?, '{}', '{}')",
                (aid,),
            )
            export = self.folder / "cvent.json"
            ev = str(uuid4())
            export.write_text(json.dumps([{
                "event_uuid": ev,
                "cvent_url": f"https://web.cvent.com/event/{ev}/summary",
                "event_name": "ACGME Summit",
                "organizer": "ACGME",
                "client_domain": "web.cvent.com",
                "resolved_url": f"https://web.cvent.com/event/{ev}/summary",
                "start_date": "2027-06-01",
                "end_date": "2027-06-02",
                "contact_email": "info@acgme.org",
            }]), encoding="utf-8")
        with closing(connect(self.database)) as db:
            summary = stage_cvent_recovery.stage_recovery(db, export, apply=True)
            db.commit()

        admin = self.app.test_client()
        self.login(admin, "admin")
        resp = admin.get(f"/source-review/{summary['run_id']}/1")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(f'<option value="{aid}" selected>'.encode(), resp.data)
