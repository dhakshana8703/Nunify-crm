import json
import re
import shutil
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import worker
from app import create_app
from crm_core.website_crawl import CrawlPage, extract_website_evidence
from crm_store import connect
from growth_ops import crawl_batch
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import DEMO_PASSWORD, save_suppression_rule, transaction


class CrawlWorkflowIntegrationTest(unittest.TestCase):
    def setUp(self):
        base = (Path(__file__).resolve().parents[1] / "instance").resolve()
        self.directory = base / f"r403-workflow-{uuid4().hex[:10]}"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.database = self.database_target()
        self.now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.app.config["CRM_CLOCK"] = lambda: self.now

        with closing(connect(self.database)) as db, transaction(db):
            self.admin_id = db.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            self.riya_id = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            self.jordan_id = db.execute("SELECT id FROM users WHERE email = 'jordan@example.test'").fetchone()[0]

            # Directory uploaded account (no source_records row!)
            self.dir_acc = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:med', 'MedAssoc Group', 'medassoc.example', 'Association')
            """).lastrowid
            db.execute("INSERT INTO ingest_sources(slug, name, adapter) VALUES ('directory', 'Directory', 'directory') ON CONFLICT DO NOTHING")
            db.execute("""
                INSERT INTO imported_source_evidence(source_slug, external_id, account_id, source_url, observed_at, payload_json)
                VALUES ('directory', 'DIR-MED-1', ?, 'https://directoryofassociations.com/view.cfm?di=10', '2026-12-01', ?)
            """, (self.dir_acc, json.dumps({"_file_upload": True, "_upload_source_slug": "directory", "country": "US"})))

            # Cvent sourced account missing members
            self.cvent_acc = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('cv:eng', 'EngSociety', 'engsociety.example', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('cvent', 'cv-eng-1', 'https://web.cvent.com/event/eng1', 'cvent.json', ?,
                        '{"event_name":"Eng Summit","start_date_iso":"2027-07-01"}', '{}')
            """, (self.cvent_acc,))
            db.execute("""
                INSERT INTO qualifications(account_id, score, signals, observed_at, override)
                VALUES (?, 65, '[{"label":"Initial","points":65}]', '2026-12-01T00:00:00+00:00', 1)
            """, (self.cvent_acc,))

            # Failing site account
            self.fail_acc = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:fail', 'DownSite Assoc', 'downsite.example', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'dir-fail-1', 'https://directoryofassociations.com/view.cfm?di=11', 'dir.json', ?, '{}', '{}')
            """, (self.fail_acc,))

            # Pre-suppressed account (excluded at queue time)
            self.blocked_acc = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:blocked', 'Blocked Assoc', 'blocked.example', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'dir-blocked-1', 'https://directoryofassociations.com/view.cfm?di=12', 'dir.json', ?, '{}', '{}')
            """, (self.blocked_acc,))
            save_suppression_rule(db, "domain", "blocked.example", "manual", None, self.now, reason_note="Do not touch")

            # Account suppressed AFTER queuing (must still be skipped before HTTP fetch)
            self.mid_blocked_acc = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:midblocked', 'MidBlocked Assoc', 'midblocked.example', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'dir-midblocked-1', 'https://directoryofassociations.com/view.cfm?di=13', 'dir.json', ?, '{}', '{}')
            """, (self.mid_blocked_acc,))

            # Assign medassoc to Riya so she can view it while Jordan cannot
            db.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'assigned', 1, '2026-12-01T00:00:00+00:00')
            """, (self.dir_acc, self.riya_id))

    def database_target(self):
        return self.directory / "crawl_workflow.sqlite3"

    def login(self, email, landing):
        client = self.app.test_client()
        page = client.get("/login")
        csrf = re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data)[1].decode()
        res = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": csrf})
        self.assertIn(res.status_code, (302, 303))
        self.assertEqual(client.get(landing).status_code, 200)
        return client

    def post(self, client, url, **data):
        with client.session_transaction() as sess:
            csrf = sess["csrf"]
        return client.post(url, data={"csrf_token": csrf, **data})

    def test_shared_batch_crawl_isolation_90day_freshness_retry_and_permissions(self):
        manager = self.login("manager@example.test", "/operations")
        admin = self.login("admin@example.test", "/operations")
        riya = self.login("riya@example.test", "/my-accounts")
        jordan = self.login("jordan@example.test", "/my-accounts")
        ae = self.login("ae@example.test", "/handoffs")

        # Role enforcement: SDR/AE cannot queue or retry crawls
        self.assertEqual(self.post(riya, "/operations/crawl-jobs", scope="all").status_code, 403)
        self.assertEqual(self.post(ae, "/operations/crawl-jobs", scope="all").status_code, 403)
        self.assertEqual(self.post(riya, f"/accounts/{self.dir_acc}/crawl").status_code, 403)

        # Queue batch crawl for ALL sources (pre-suppressed blocked_acc excluded cleanly)
        queued = self.post(manager, "/operations/crawl-jobs", scope="all")
        self.assertEqual(queued.status_code, 303)
        # Duplicate active job rejected cleanly
        second = self.post(admin, "/operations/crawl-jobs", scope="all")
        self.assertEqual(second.status_code, 303)
        # Suppress mid_blocked_acc AFTER queueing and verify worker still blocks before HTTP fetch
        self.assertEqual(self.post(admin, "/suppression", kind="domain", value="midblocked.example",
                                   reason="manual", reason_note="Added post-queue").status_code, 303)

        crawled_calls = []
        fail_first_time = {"fail": True}

        def stub_batch_crawler(targets, *, observed_at, config=None, max_workers=4, allow_private_hosts=False):
            # Critical DB lock safety: connection passed to batch runner must NOT have an open write transaction during HTTP fetch!
            results = []
            for item in targets:
                crawled_calls.append(item["account_id"])
                if item["account_id"] == self.dir_acc:
                    ext = extract_website_evidence([CrawlPage("https://medassoc.example/annual", """
                        <html><body>
                          <h1>2027 MedAssoc Annual Conference</h1>
                          <p>May 11-13, 2027 · Chicago, IL</p>
                          <p>Serving over 18,000 members.</p>
                          <a href="https://events.swoogo.com/med27">Register</a>
                          <a href="/sponsor">Become a Sponsor</a>
                        </body></html>
                    """)], website_url="https://medassoc.example", observed_at=observed_at, config=config)
                    results.append({"account_id": self.dir_acc, "status": "ok", "pages_fetched": 2, "retryable": False, "error": "", **ext})
                elif item["account_id"] == self.cvent_acc:
                    ext = extract_website_evidence([CrawlPage("https://engsociety.example/conf", """
                        <html><body>
                          <h1>2027 EngSociety Convention</h1>
                          <p>Membership of 9,500.</p>
                          <a href="https://events.bizzabo.com/eng27">Register</a>
                        </body></html>
                    """)], website_url="https://engsociety.example", observed_at=observed_at, config=config)
                    results.append({"account_id": self.cvent_acc, "status": "ok", "pages_fetched": 1, "retryable": False, "error": "", **ext})
                elif item["account_id"] == self.fail_acc:
                    if fail_first_time["fail"]:
                        results.append({
                            "account_id": self.fail_acc, "status": "failed", "retryable": True,
                            "error_code": "network_error", "error": "Request timed out.", "pages_fetched": 0,
                        })
                    else:
                        ext = extract_website_evidence([CrawlPage("https://downsite.example", """
                            <html><head><title>Plain Site</title></head><body>No events</body></html>
                        """)], website_url="https://downsite.example", observed_at=observed_at, config=config)
                        results.append({"account_id": self.fail_acc, "status": "ok", "pages_fetched": 1, "retryable": False, "error": "", **ext})
            return results

        # Assert no open transaction held during stub_batch_crawler execution!
        with closing(connect(self.database)) as conn:
            def tx_checked_crawler(targets, **kw):
                if getattr(conn, "in_transaction", False):
                    raise AssertionError("DB transaction must NOT be open while fetching HTTP websites!")
                return stub_batch_crawler(targets, **kw)

            with patch("worker.workflow_store.utcnow", return_value=self.now):
                _, _, _, job_id = worker.run_pass(conn, Path("."), Path("."), crawler=tx_checked_crawler)
                self.assertEqual(job_id, 1)

        # Verify blocked account was skipped and never hit network, while MedAssoc & EngSociety succeeded independently
        self.assertEqual(set(crawled_calls), {self.dir_acc, self.cvent_acc, self.fail_acc})
        with closing(connect(self.database)) as conn:
            job = conn.execute("SELECT state, total, processed, crawled, skipped, failed_accounts FROM qualification_jobs WHERE id = 1").fetchone()
            self.assertEqual(tuple(job), ("done", 4, 4, 2, 1, 1))
            # Cvent existing override preserved; score recalculated from crawl (30 + 20 + 20 + 8 = 78); platform confirmed untouched.
            cv = conn.execute("SELECT platform, platform_confidence, next_event_date, members FROM accounts WHERE id = ?",
                              (self.cvent_acc,)).fetchone()
            self.assertEqual(tuple(cv), ("cvent", "confirmed", "2027-07-01", 9500))
            qual = conn.execute("SELECT score, override FROM qualifications WHERE account_id = ?", (self.cvent_acc,)).fetchone()
            self.assertEqual(tuple(qual), (78, 1))
            # Directory uploaded account received Swoogo + 2027-05-11 + 18000 members + 1 event
            md = conn.execute("SELECT platform, platform_detail, platform_confidence, next_event_date, members FROM accounts WHERE id = ?",
                              (self.dir_acc,)).fetchone()
            self.assertEqual(tuple(md), ("other_detected", "Swoogo", "detected", "2027-05-11", 18000))
            # Failed site has no website_crawled_at set
            fs = conn.execute("SELECT website_crawled_at, website_crawl_status FROM accounts WHERE id = ?", (self.fail_acc,)).fetchone()
            self.assertEqual(tuple(fs), (None, "failed"))
            # Zero Apollo spend
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_jobs").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)

        # Operations UI shows failed outcome & retry button; Riya reads owned account evidence, Jordan gets 403
        ops_html = manager.get("/operations").data
        self.assertIn(b"DownSite Assoc", ops_html)
        self.assertIn(b"Retry failed websites", ops_html)

        acc_html = riya.get(f"/accounts/{self.dir_acc}").data
        self.assertIn(b"Detected by website crawl", acc_html)
        self.assertIn(b"2027 MedAssoc Annual Conference", acc_html)
        self.assertIn(b"Role: Host", acc_html)
        self.assertIn(b"Exhibitor sponsor", acc_html)
        self.assertEqual(jordan.get(f"/accounts/{self.dir_acc}").status_code, 403)

        # Retry failed websites: ONLY fail_acc runs; MedAssoc & EngSociety are NOT re-crawled!
        crawled_calls.clear()
        fail_first_time["fail"] = False
        self.assertEqual(self.post(manager, "/operations/crawl-jobs/1/retry").status_code, 303)
        with closing(connect(self.database)) as conn:
            self.assertEqual(crawl_batch(conn, clock=lambda: self.now, crawler=stub_batch_crawler), 1)
            self.assertEqual(crawled_calls, [self.fail_acc])
            job = conn.execute("SELECT state, processed, crawled, skipped, failed_accounts FROM qualification_jobs WHERE id = 1").fetchone()
            self.assertEqual(tuple(job), ("done", 4, 3, 1, 0))

        # Subsequent batch queue within 90 days skips all fresh sites!
        self.now += timedelta(days=30)
        self.assertEqual(self.post(manager, "/operations/crawl-jobs", scope="all").status_code, 303)
        with closing(connect(self.database)) as conn:
            fresh_job = conn.execute("SELECT total FROM qualification_jobs WHERE id = 2").fetchone()
            self.assertEqual(fresh_job["total"], 0)
            self.assertEqual(crawl_batch(conn, clock=lambda: self.now, crawler=stub_batch_crawler), 2)

        # Force re-crawl includes them even within 90 days; or 90 days later runs automatically
        self.assertEqual(self.post(manager, "/operations/crawl-jobs", scope="directory", force_recrawl="1").status_code, 303)
        with closing(connect(self.database)) as conn:
            forced_job = conn.execute("SELECT total, force_recrawl FROM qualification_jobs WHERE id = 3").fetchone()
            self.assertEqual((forced_job["total"], forced_job["force_recrawl"]), (2, 1))
            crawled_calls.clear()
            crawl_batch(conn, clock=lambda: self.now, crawler=stub_batch_crawler)
            self.assertEqual(set(crawled_calls), {self.dir_acc, self.fail_acc})

        # Advancing past 90 days makes fresh accounts eligible again without force_recrawl
        self.now += timedelta(days=91)
        self.assertEqual(self.post(manager, "/operations/crawl-jobs", scope="directory").status_code, 303)
        with closing(connect(self.database)) as conn:
            expired_job = conn.execute("SELECT total, force_recrawl FROM qualification_jobs WHERE id = 4").fetchone()
            self.assertEqual((expired_job["total"], expired_job["force_recrawl"]), (2, 0))

    def test_single_account_manual_crawl_freshness_force_and_suppression(self):
        manager = self.login("manager@example.test", "/operations")
        calls = []

        def fake_single(url, *, observed_at, config=None, allow_private_hosts=False):
            calls.append(url)
            ext = extract_website_evidence([CrawlPage("https://medassoc.example", """
                <html><body><h1>2027 MedAssoc Forum</h1><p>Membership of 15,000.</p></body></html>
            """)], website_url="https://medassoc.example", observed_at=observed_at, config=config)
            return {"status": "ok", "pages_fetched": 1, "retryable": False, "error": "", **ext}

        self.app.config["WEBSITE_CRAWLER"] = fake_single
        # First manual crawl succeeds
        res1 = self.post(manager, f"/accounts/{self.dir_acc}/crawl")
        self.assertEqual(res1.status_code, 303)
        self.assertEqual(len(calls), 1)
        # Immediate repeat without force_recrawl respects 90-day freshness window and skips HTTP fetch
        res2 = self.post(manager, f"/accounts/{self.dir_acc}/crawl")
        self.assertEqual(res2.status_code, 303)
        self.assertEqual(len(calls), 1)
        # With force_recrawl=1 runs cleanly
        res3 = self.post(manager, f"/accounts/{self.dir_acc}/crawl", force_recrawl="1")
        self.assertEqual(res3.status_code, 303)
        self.assertEqual(len(calls), 2)
        # Suppressed account blocked
        res4 = self.post(manager, f"/accounts/{self.blocked_acc}/crawl")
        self.assertEqual(res4.status_code, 409)
        self.assertEqual(len(calls), 2)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL R4-03 workflow tests.")
class PostgresR403WorkflowTest(PostgresDatabase, CrawlWorkflowIntegrationTest):
    pass


if __name__ == "__main__":
    unittest.main()
