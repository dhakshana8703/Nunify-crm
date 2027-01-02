"""Focused regression tests for Batch 2 R1/R2 audit fixes (A-4, A-5, A-7)."""

import json
import re
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from app import create_app
from crm_core.growth import toggle_scoring
from crm_store import connect
from growth_store import SqlGrowthStore
from workflow_store import transaction


class Batch2SafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "batch2.sqlite3"
        self.app = create_app(self.db_path, demo=True)
        self.app.config["SECRET_KEY"] = "batch2-secret"
        self.now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        with closing(connect(self.db_path)) as db, db:
            self.admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            self.mgr_id = db.execute("SELECT id FROM users WHERE role='manager' ORDER BY id LIMIT 1").fetchone()[0]
            self.sdr_id = db.execute("SELECT id FROM users WHERE role='sdr' ORDER BY id LIMIT 1").fetchone()[0]
            self.acc_legacy = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('leg-pts', 'Legacy Points Org', 'legacy-pts.org', 'legacy-pts.org', 'Association')"
            ).lastrowid
            db.execute(
                "INSERT INTO qualifications(account_id, score, signals, breakdown_json, observed_at, rules_version) "
                "VALUES (?, 65, ?, ?, ?, 1)",
                (
                    self.acc_legacy,
                    json.dumps([{"label": "Has upcoming event", "reason": "Legacy row without points"}]),
                    json.dumps([{"label": "Has upcoming event", "reason": "Legacy row without points"}]),
                    "2026-10-01T00:00:00+00:00",
                ),
            )
            self.acc_disc = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('disc-rr', 'Discovered RR Org', 'disc-rr.org', 'disc-rr.org', 'Corporate')"
            ).lastrowid
            db.execute(
                "INSERT INTO account_work(account_id, stage, owner_id, revision) "
                "VALUES (?, 'discovered', NULL, 1)",
                (self.acc_disc,),
            )
            self.acc_qual = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('qual-enr', 'Qualified Enrich Org', 'qual-enr.org', 'qual-enr.org', 'Association')"
            ).lastrowid
            db.execute(
                "INSERT INTO account_work(account_id, stage, owner_id, revision) "
                "VALUES (?, 'qualified', NULL, 1)",
                (self.acc_qual,),
            )
            db.execute(
                "INSERT INTO qualifications(account_id, score, signals, observed_at, rules_version, override) "
                "VALUES (?, 72, '[]', '2027-01-02T00:00:00+00:00', 1, 1)",
                (self.acc_qual,),
            )

    def tearDown(self):
        self.tmp.cleanup()

    def _client(self, user_id):
        client = self.app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = user_id
        return client

    def _csrf(self, html):
        return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)

    def test_a4_legacy_qualification_breakdown_without_points_renders_200(self):
        client = self._client(self.admin_id)
        resp = client.get(f"/accounts/{self.acc_legacy}")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        self.assertIn("Has upcoming event", body)
        self.assertIn("Legacy row without points", body)
        self.assertNotIn("(+0)", body)

    def test_a5_round_robin_revalidates_scoring_policy_inside_transaction_and_rejects_stale_preview(self):
        mgr = self._client(self.mgr_id)
        # Ensure scoring starts OFF and preview a discovered account.
        page = mgr.get("/assignment?filter=unassigned")
        self.assertEqual(page.status_code, 200)
        token = self._csrf(page.get_data(as_text=True))
        preview = mgr.post("/assignment/round-robin", data={
            "csrf_token": token,
            "account": [f"{self.acc_disc}:1"],
            "rep_id": [str(self.sdr_id)],
            "cap": "5",
        })
        self.assertEqual(preview.status_code, 200)
        preview_html = preview.get_data(as_text=True)
        alloc_match = re.search(r'name="allocation" value="([^"]+)"', preview_html)
        self.assertIsNotNone(alloc_match)
        allocation = alloc_match.group(1)

        # Flip scoring OFF -> ON between preview and confirmation (simulating concurrent admin change).
        with closing(connect(self.db_path)) as db:
            store = SqlGrowthStore(db)
            with store.atomic():
                toggle_scoring(store, {"id": self.admin_id, "role": "admin"}, True, self.now)

        confirm = mgr.post("/assignment/round-robin", data={
            "csrf_token": self._csrf(preview_html),
            "allocation": allocation,
        }, follow_redirects=True)
        self.assertEqual(confirm.status_code, 409)
        self.assertIn("Scoring policy changed", confirm.get_data(as_text=True))
        with closing(connect(self.db_path)) as db:
            owner_id = db.execute("SELECT owner_id FROM account_work WHERE account_id = ?", (self.acc_disc,)).fetchone()[0]
        self.assertIsNone(owner_id)

    def test_a5_round_robin_serializes_against_concurrent_scoring_toggle(self):
        mgr = self._client(self.mgr_id)
        with closing(connect(self.db_path)) as db:
            store = SqlGrowthStore(db)
            with store.atomic():
                toggle_scoring(store, {"id": self.admin_id, "role": "admin"}, False, self.now)
        page = mgr.get("/assignment?filter=unassigned")
        token = self._csrf(page.get_data(as_text=True))
        preview = mgr.post("/assignment/round-robin", data={
            "csrf_token": token,
            "account": [f"{self.acc_disc}:1"],
            "rep_id": [str(self.sdr_id)],
            "cap": "5",
        })
        preview_html = preview.get_data(as_text=True)
        allocation = re.search(r'name="allocation" value="([^"]+)"', preview_html).group(1)

        with mgr.session_transaction() as mgr_sess:
            saved_sess = dict(mgr_sess)

        # Hold the writer lock while flipping OFF -> ON; confirm must wait and observe ON (never commit discovered).
        locked = threading.Event()
        release = threading.Event()
        results = {}

        def flipper():
            with closing(connect(self.db_path)) as db:
                with transaction(db):
                    store = SqlGrowthStore(db)
                    toggle_scoring(store, {"id": self.admin_id, "role": "admin"}, True, self.now)
                    locked.set()
                    release.wait(timeout=5)

        def confirmer():
            locked.wait(timeout=5)
            c = self.app.test_client()
            with c.session_transaction() as sess:
                sess.update(saved_sess)
            results["resp"] = c.post("/assignment/round-robin", data={
                "csrf_token": self._csrf(preview_html),
                "allocation": allocation,
            }, follow_redirects=True)

        t1 = threading.Thread(target=flipper)
        t2 = threading.Thread(target=confirmer)
        t1.start()
        t2.start()
        locked.wait(timeout=5)
        threading.Timer(0.25, release.set).start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        with closing(connect(self.db_path)) as db:
            owner_id = db.execute("SELECT owner_id FROM account_work WHERE account_id = ?", (self.acc_disc,)).fetchone()[0]
        self.assertIsNone(owner_id)
        self.assertEqual(results["resp"].status_code, 409)
        self.assertIn("Scoring policy changed", results["resp"].get_data(as_text=True))

    def test_a7_repeat_bulk_enrichment_does_not_double_count_already_queued(self):
        mgr = self._client(self.mgr_id)
        page = mgr.get("/assignment?filter=unassigned")
        token = self._csrf(page.get_data(as_text=True))
        first = mgr.post("/assignment/bulk-action", data={
            "csrf_token": token,
            "bulk_action": "enrich",
            "account": [f"{self.acc_qual}:1"],
        }, follow_redirects=True)
        self.assertIn("Queued contact search for 1 account.", first.get_data(as_text=True))
        second = mgr.post("/assignment/bulk-action", data={
            "csrf_token": self._csrf(first.get_data(as_text=True)),
            "bulk_action": "enrich",
            "account": [f"{self.acc_qual}:1"],
        }, follow_redirects=True)
        body2 = second.get_data(as_text=True)
        self.assertIn("Queued contact search for 0 accounts.", body2)
        self.assertIn("1 skipped", body2)


if __name__ == "__main__":
    unittest.main()
