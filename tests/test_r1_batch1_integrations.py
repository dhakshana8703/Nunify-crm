"""End-to-end integration tests for Batch 1 real workflow connections (R1-04/07/09/10/11/12)."""

import json
import re
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from apollo_provider import ApolloProvider
from app import create_app
from crm_core.growth import enrich_next
from crm_core.source_worker import process_next
from crm_store import connect
from growth_store import SqlGrowthStore
from source_worker_store import SourceWorkerStore
from workflow_store import timestamp, utcnow


class _FakeHttpResponse:
    def __init__(self, body, status=200):
        self._buf = BytesIO(json.dumps(body).encode("utf-8"))
        self.status = status

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class R1Batch1IntegrationsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "b1.sqlite3"
        self.app = create_app(self.db_path, demo=True)
        self.app.config["SECRET_KEY"] = "b1-secret"
        self.now_iso = timestamp()
        with closing(connect(self.db_path)) as db, db:
            self.admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            self.riya_id = db.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            self.a_assoc = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, region, platform, suppressed) "
                "VALUES ('b1-assoc', 'Robotics Society', 'robotics.org', 'robotics.org', 'Association', 'US', 'cvent', 0)"
            ).lastrowid
            self.a_agency = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, suppressed) "
                "VALUES ('b1-agency', 'Apex Events Agency', 'apexevents.example', 'apexevents.example', 'Agency', 0)"
            ).lastrowid
            self.a_unk = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, suppressed) "
                "VALUES ('b1-unk', 'Mystery Org', 'mystery.example', 'mystery.example', 'Unknown', 0)"
            ).lastrowid
            self.a_supp = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, type_review_status, suppressed) "
                "VALUES ('b1-supp', 'Hidden Low Conf', 'hidden-lc.example', 'hidden-lc.example', 'Corporate', 'pending', 1)"
            ).lastrowid
            for aid in (self.a_assoc, self.a_agency, self.a_unk):
                db.execute("INSERT INTO account_work(account_id, stage, owner_id, revision) VALUES (?, 'qualified', ?, 0)", (aid, self.riya_id))
                db.execute("INSERT INTO qualifications(account_id, score, signals, observed_at, override, breakdown_json, rules_version) VALUES (?, 75, '[]', ?, 1, '[]', 1)", (aid, self.now_iso))
            # Save Apex Events Agency into R1-07 agency domain list
            from account_classification_store import SqlAccountClassificationStore
            cfg = SqlAccountClassificationStore(db).config()
            cfg["agency_domains"] = ["apexevents.example"]
            SqlAccountClassificationStore(db).save_config(cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def _login(self, client, email, next_page="/assignment"):
        html = client.get("/login").get_data(as_text=True)
        tok = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)
        client.post("/login", data={"email": email, "password": "nunify-demo", "csrf_token": tok})
        page = client.get(next_page).get_data(as_text=True)
        m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page)
        return m.group(1) if m else tok

    def test_r104_and_r109_external_intake_validates_stores_raw_pages_and_metrics(self):
        with closing(connect(self.db_path)) as db, db:
            db.execute("INSERT OR IGNORE INTO ingest_sources(slug, name, adapter) VALUES ('ext-ev', 'Ext Events', 'external')")
            rid = db.execute(
                "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at) "
                "VALUES ('ext-ev', 'batch1.json', 'api', 'queued', ?)", (self.now_iso,),
            ).lastrowid
            bad_future = (datetime.now(timezone.utc).date() + timedelta(days=1500)).isoformat()
            db.execute(
                "INSERT INTO source_run_rows(run_id, row_number, payload_json, result) VALUES (?, 1, ?, 'staged')",
                (rid, json.dumps({
                    "name": "Future Gala Org",
                    "domain": "futuregala.example",
                    "source_url": "https://futuregala.example/2031",
                    "organizer_company": "Future Gala Org",
                    "start_date": bad_future,
                })),
            )
            db.execute(
                "INSERT INTO source_run_rows(run_id, row_number, payload_json, result) VALUES (?, 2, ?, 'staged')",
                (rid, json.dumps({
                    "name": "Clean Intake Corp",
                    "domain": "cleanintake.example",
                    "source_url": "https://cleanintake.example/about",
                })),
            )
        with closing(connect(self.db_path)) as db:
            process_next(SourceWorkerStore(db), {}, utcnow)
            r1 = db.execute("SELECT result, validation_flags FROM source_run_rows WHERE run_id=? AND row_number=1", (rid,)).fetchone()
            r2 = db.execute("SELECT result FROM source_run_rows WHERE run_id=? AND row_number=2", (rid,)).fetchone()
            pages = db.execute("SELECT url FROM raw_pages WHERE run_id=? ORDER BY url", (rid,)).fetchall()
            metrics = db.execute("SELECT pages_fetched, accounts_new, errors FROM source_runs WHERE id=?", (rid,)).fetchone()
        self.assertEqual(r1["result"], "review")
        self.assertIn("event_future_date", r1["validation_flags"])
        self.assertEqual(r2["result"], "imported")
        self.assertEqual([p["url"] for p in pages], ["https://cleanintake.example/about", "https://futuregala.example/2031"])
        self.assertEqual((metrics["pages_fetched"], metrics["accounts_new"], metrics["errors"]), (2, 1, 1))

    def test_r107_suppressed_hidden_from_classification_review_by_default(self):
        with self.app.test_client() as client:
            self._login(client, "admin@example.test", "/account-classification")
            html = client.get("/account-classification").get_data(as_text=True)
            self.assertNotIn("Hidden Low Conf", html)

    def test_r110_event_role_detector_wired_into_crawl_persistence(self):
        with closing(connect(self.db_path)) as db, db:
            gstore = SqlGrowthStore(db)
            ev_id = gstore.save_account_crawl_outcome(self.a_assoc, {
                "status": "ok",
                "signals": [],
                "event": {
                    "name": "Robotics Summit",
                    "start_date": "2027-07-01",
                    "url": "https://robotics.org/summit",
                    "organizer_name": "Apex Events Agency",
                    "organizer_email": "team@apexevents.example",
                    "brand_domain": "robotics.org",
                    "page_text": "Annual summit produced by Apex Events Agency and sponsored by Unknown Sponsor LLC.",
                    "venue_name": "Denver Convention Center",
                },
            }, utcnow())
            roles = {
                (r["account_id"], r["role"])
                for r in db.execute("SELECT account_id, role FROM event_orgs").fetchall()
            }
            ambig = db.execute("SELECT detail_json FROM account_signals WHERE account_id=? AND signal_type='event_role_review'", (self.a_assoc,)).fetchone()
            venue_acc = db.execute("SELECT COUNT(*) FROM accounts WHERE LOWER(name) LIKE '%denver convention%'").fetchone()[0]
            sponsor_acc = db.execute("SELECT COUNT(*) FROM accounts WHERE LOWER(name) LIKE '%unknown sponsor%'").fetchone()[0]
        self.assertIn((self.a_agency, "producer"), roles)
        self.assertIn((self.a_assoc, "client"), roles)
        self.assertEqual(venue_acc, 0)
        self.assertEqual(sponsor_acc, 0)
        self.assertIsNotNone(ambig)
        self.assertIn("Unknown Sponsor LLC", ambig["detail_json"])

    def test_r111_saved_view_persists_and_restores_all_filters(self):
        with self.app.test_client() as client:
            tok = self._login(client, "manager@example.test", "/assignment")
            resp = client.post("/campaigns/views", data={
                "csrf_token": tok,
                "return_to": "assignment",
                "name": "US Cvent High Fit",
                "organization_type": "Association",
                "platform": "cvent",
                "view_filter": "assigned",
                "view_source": "all",
                "view_owner": str(self.riya_id),
                "view_stage": "qualified",
                "view_org_type": "Association",
                "view_region": "US",
                "view_platform": "cvent",
                "view_scoring_filter": "",
                "view_score_min": "60",
                "view_score_max": "100",
                "view_sort": "fit_score",
            })
            self.assertEqual(resp.status_code, 303)
            self.assertIn("/assignment?view=", resp.headers["Location"])
            restored = client.get(resp.headers["Location"]).get_data(as_text=True)
            self.assertIn("Robotics Society", restored)
            self.assertNotIn("Mystery Org", restored)
            self.assertIn("US Cvent High Fit", restored)

    def test_r112_active_personas_drive_apollo_search_payload_including_unknown_fallback(self):
        captured = []

        def fake_transport(request, timeout=15):
            parsed = urlparse(request.full_url)
            captured.append(parse_qs(parsed.query))
            return _FakeHttpResponse({"people": [
                {"id": "ap-1", "name": "Jane Exec", "title": "Executive Director",
                 "organization": {"primary_domain": "robotics.org"}},
            ]})

        provider = ApolloProvider("offline-key", transport=fake_transport)
        with closing(connect(self.db_path)) as db, db:
            j_assoc = db.execute(
                "INSERT INTO credit_jobs(account_id, actor_id, action, state, on_day, budget_day, request_key, created_at) "
                "VALUES (?, ?, 'people_search', 'queued', '2026-12-31', '2026-12-31', 'k-assoc', ?)",
                (self.a_assoc, self.riya_id, self.now_iso),
            ).lastrowid
            j_unk = db.execute(
                "INSERT INTO credit_jobs(account_id, actor_id, action, state, on_day, budget_day, request_key, created_at) "
                "VALUES (?, ?, 'people_search', 'queued', '2026-12-31', '2026-12-31', 'k-unk', ?)",
                (self.a_unk, self.riya_id, self.now_iso),
            ).lastrowid
        with closing(connect(self.db_path)) as db:
            enrich_next(SqlGrowthStore(db), provider, clock=utcnow, job_id=j_assoc)
            enrich_next(SqlGrowthStore(db), provider, clock=utcnow, job_id=j_unk)
        self.assertEqual(len(captured), 2)
        assoc_q, unk_q = captured[0], captured[1]
        self.assertIn("Executive Director", assoc_q["person_titles[]"])
        self.assertIn("c_suite", assoc_q["person_seniorities[]"])
        self.assertIn("education", assoc_q["person_departments[]"])
        # Unknown must fall back to Corporate titles, seniorities, and departments
        self.assertIn("CMO", unk_q["person_titles[]"])
        self.assertIn("c_suite", unk_q["person_seniorities[]"])
        self.assertIn("marketing", unk_q["person_departments[]"])
