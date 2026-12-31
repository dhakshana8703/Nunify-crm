"""Integration tests for Slices 2, 3, and 4: R1-09 raw_pages, R1-10 pills, R1-12 personas, R1-13 stop/alerts."""

import re
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from app import create_app
from crm_store import connect
from source_run_store import SqlSourceRuns
from workflow_store import timestamp, utcnow


class R1Slices234IntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "s234.sqlite3"
        self.app = create_app(self.db_path, demo=True)
        self.app.config["SECRET_KEY"] = "s234-secret"
        now_iso = timestamp()
        with closing(connect(self.db_path)) as db, db:
            self.acc_id = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('s234-1', 'Alpha Org', 'alpha.example', 'alpha.example', 'Association')"
            ).lastrowid
            self.ev_id = db.execute(
                "INSERT INTO events(identity_key, name, start_date, end_date, location, url, platform, source, observed_at) "
                "VALUES ('ev-s234', 'Alpha Summit', '2027-06-01', '2027-06-02', 'Austin', 'https://alpha.example', 'cvent', 'website_crawl', ?)",
                (now_iso,),
            ).lastrowid
            db.execute("INSERT INTO event_orgs(event_id, account_id, role) VALUES (?, ?, 'producer')", (self.ev_id, self.acc_id))
            self.run_id = db.execute(
                "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at) "
                "VALUES ('cvent', 'cvent.json', 'manual', 'queued', ?)", (now_iso,),
            ).lastrowid
            db.execute(
                "INSERT INTO source_health_events(source_slug, run_id, kind, message, occurred_at) "
                "VALUES ('cvent', ?, 'zero_records', 'Zero records returned.', ?)", (self.run_id, now_iso),
            )

    def tearDown(self):
        self.tmp.cleanup()

    def _login(self, client, email, next_page="/operations"):
        html = client.get("/login").get_data(as_text=True)
        tok = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)
        resp = client.post("/login", data={"email": email, "password": "nunify-demo", "csrf_token": tok})
        self.assertEqual(resp.status_code, 303)
        page = client.get(next_page).get_data(as_text=True)
        m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page)
        return m.group(1) if m else tok

    def test_r109_raw_pages_metrics_and_offline_reextract(self):
        with closing(connect(self.db_path)) as db, db:
            store = SqlSourceRuns(db)
            d1 = store.save_raw_page(self.run_id, "https://alpha.example/event", "<html>v1</html>", utcnow())
            d2 = store.save_raw_page(self.run_id, "https://alpha.example/event", "<html>v2</html>", utcnow())
            self.assertNotEqual(d1, d2)
            pages = store.raw_pages(self.run_id)
            self.assertEqual(len(pages), 1)
            reextracted = store.reextract_from_raw_pages(
                self.run_id, lambda url, html: [{"url": url, "has_v2": "v2" in html}],
            )
            self.assertTrue(reextracted[0]["records"][0]["has_v2"])
            store.record_run_metrics(self.run_id, pages_fetched=1, accounts_new=2, accounts_merged=1, errors=0)
            row = db.execute("SELECT pages_fetched, accounts_new, accounts_merged, errors FROM source_runs WHERE id=?", (self.run_id,)).fetchone()
            self.assertEqual((row["pages_fetched"], row["accounts_new"], row["accounts_merged"], row["errors"]), (1, 2, 1, 0))
            as_cols = {c[1] for c in db.execute("PRAGMA table_info(account_sources)").fetchall()}
            self.assertTrue({"source_record_url", "last_seen"}.issubset(as_cols))

    def test_r110_role_pill_renders_on_account(self):
        with self.app.test_client() as client:
            self._login(client, "admin@example.test", f"/accounts/{self.acc_id}")
            html = client.get(f"/accounts/{self.acc_id}").get_data(as_text=True)
            self.assertIn("role-pill is-role-producer", html)
            self.assertIn(">Producer</span>", html)

    def test_r112_personas_seeded_crud_and_rbac(self):
        with self.app.test_client() as client:
            tok = self._login(client, "admin@example.test", "/operations")
            ops = client.get("/operations").get_data(as_text=True)
            self.assertIn("Named personas", ops)
            self.assertIn("Association Executive Leadership", ops)
            r = client.post("/operations/personas", data={
                "csrf_token": tok, "org_type": "Association", "tier": "P1",
                "name": "Education Leaders", "title_keywords": "VP Education, Learning Head",
                "seniorities": "vp, director", "departments": "education",
            })
            self.assertEqual(r.status_code, 303)
            with closing(connect(self.db_path)) as db:
                pid = db.execute("SELECT id FROM personas WHERE name='Education Leaders'").fetchone()[0]
            rt = client.post(f"/operations/personas/{pid}/toggle", data={"csrf_token": tok})
            self.assertEqual(rt.status_code, 303)
            with closing(connect(self.db_path)) as db:
                active = db.execute("SELECT active FROM personas WHERE id=?", (pid,)).fetchone()[0]
            self.assertEqual(active, 0)

        with self.app.test_client() as mgr:
            mtok = self._login(mgr, "manager@example.test", "/operations")
            self.assertEqual(mgr.post("/operations/personas", data={
                "csrf_token": mtok, "org_type": "Corporate", "tier": "P1",
                "name": "Hack", "title_keywords": "CEO",
            }).status_code, 403)

    def test_r113_global_alert_badge_stop_run_and_cvent_summary(self):
        with self.app.test_client() as client:
            tok = self._login(client, "admin@example.test", "/sources")
            src = client.get("/sources").get_data(as_text=True)
            self.assertIn("Source health alerts requiring review", src)
            self.assertIn("cvent-latest-counts", src)
            self.assertIn(f"Stop run #{self.run_id}", src)
            stop_r = client.post("/sources/cvent/stop", data={"csrf_token": tok})
            self.assertEqual(stop_r.status_code, 303)
            with closing(connect(self.db_path)) as db:
                r = db.execute("SELECT state, error FROM source_runs WHERE id=?", (self.run_id,)).fetchone()
            self.assertEqual((r["state"], r["error"]), ("failed", "Stopped by Admin."))

        with self.app.test_client() as mgr:
            mtok = self._login(mgr, "manager@example.test", "/assignment")
            ass_html = mgr.get("/assignment").get_data(as_text=True)
            self.assertNotIn("Source health alerts requiring review", ass_html)
            self.assertEqual(mgr.post("/sources/cvent/stop", data={"csrf_token": mtok}).status_code, 403)
