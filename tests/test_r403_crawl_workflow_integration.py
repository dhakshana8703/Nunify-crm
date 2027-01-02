import json
import re
import shutil
import threading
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
from workflow_store import DEMO_PASSWORD, save_suppression_rule, timestamp, transaction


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
            from crm_core.growth import DEFAULT_RULES
            db.execute(
                "INSERT INTO workflow_settings(key, value) VALUES ('qualification', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps({**DEFAULT_RULES, "scoring_enabled": True}),),
            )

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
        self.assertIn(b'class="stage-pill role-pill is-role-host">Host</span>', acc_html)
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
        fail_once = {"flag": False}

        def fake_batch(targets, *, observed_at, config=None, max_workers=4, allow_private_hosts=False):
            results = []
            for item in targets:
                calls.append(item["website_url"])
                if fail_once["flag"]:
                    results.append({
                        "account_id": item["account_id"], "status": "failed", "retryable": True,
                        "error_code": "network_error", "error": "Temporary timeout.", "pages_fetched": 0,
                    })
                else:
                    ext = extract_website_evidence([CrawlPage("https://medassoc.example", """
                        <html><body><h1>2027 MedAssoc Forum</h1><p>Membership of 15,000.</p></body></html>
                    """)], website_url="https://medassoc.example", observed_at=observed_at, config=config)
                    results.append({"account_id": item["account_id"], "status": "ok", "pages_fetched": 1, "retryable": False, "error": "", **ext})
            return results

        # First manual crawl queues a genuine single-account job without making any HTTP call inside Flask.
        res1 = self.post(manager, f"/accounts/{self.dir_acc}/crawl")
        self.assertEqual(res1.status_code, 303)
        self.assertEqual(calls, [])
        self.assertIn(b"Website crawl is queued for background processing.", manager.get(f"/accounts/{self.dir_acc}").data)

        # Duplicate enqueue while queued is refused cleanly without adding a second job.
        busy = self.post(manager, f"/accounts/{self.cvent_acc}/crawl")
        self.assertEqual(busy.status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM qualification_jobs").fetchone()[0], 1)
            job = conn.execute(
                "SELECT state, total, target_account_id, force_recrawl FROM qualification_jobs WHERE id = 1",
            ).fetchone()
            self.assertEqual(tuple(job), ("queued", 1, self.dir_acc, 0))

        # Operations distinguishes single-account crawl from batch "All sources" jobs.
        ops_html = manager.get("/operations").data
        self.assertIn(b"Single-account crawl:", ops_html)
        self.assertIn(b"MedAssoc Group", ops_html)
        self.assertIn(b"No website crawl jobs yet.", ops_html)

        # Worker executes the queued single-account crawl outside DB locks and audits completion.
        with closing(connect(self.database)) as conn, patch("worker.workflow_store.utcnow", return_value=self.now):
            _, _, _, job_id = worker.run_pass(conn, Path("."), Path("."), crawler=fake_batch)
            self.assertEqual(job_id, 1)
        self.assertEqual(calls, ["medassoc.example"])
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM audit_events WHERE account_id = ? AND action IN ('website_crawl_queued', 'website_crawl')",
                             (self.dir_acc,)).fetchone()[0],
                2,
            )
            self.assertEqual(
                conn.execute("SELECT members, website_crawl_status FROM accounts WHERE id = ?", (self.dir_acc,)).fetchone()["members"],
                15000,
            )

        # Immediate repeat without force_recrawl respects 90-day freshness window and skips enqueueing.
        res2 = self.post(manager, f"/accounts/{self.dir_acc}/crawl")
        self.assertEqual(res2.status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM qualification_jobs").fetchone()[0], 1)

        # With force_recrawl=1, queues job #2, simulate failure, retry via Operations, then succeed.
        fail_once["flag"] = True
        res3 = self.post(manager, f"/accounts/{self.dir_acc}/crawl", force_recrawl="1")
        self.assertEqual(res3.status_code, 303)
        with closing(connect(self.database)) as conn:
            self.assertEqual(crawl_batch(conn, clock=lambda: self.now, crawler=fake_batch), 2)
        self.assertEqual(len(calls), 2)
        fail_once["flag"] = False
        self.assertEqual(self.post(manager, "/operations/crawl-jobs/2/retry").status_code, 303)
        with closing(connect(self.database)) as conn:
            self.assertEqual(crawl_batch(conn, clock=lambda: self.now, crawler=fake_batch), 2)
        self.assertEqual(len(calls), 3)

        # Suppressed account blocked with 409 before enqueueing.
        res4 = self.post(manager, f"/accounts/{self.blocked_acc}/crawl")
        self.assertEqual(res4.status_code, 409)
        self.assertEqual(len(calls), 3)

    def test_deleted_and_merged_pending_crawl_targets_complete_cleanly(self):
        manager = self.login("manager@example.test", "/operations")
        self.assertEqual(self.post(manager, "/operations/crawl-jobs", scope="directory").status_code, 303)
        with closing(connect(self.database)) as conn, transaction(conn):
            loser = conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, organization_type) VALUES ('merge:l', 'Loser Assoc', 'loser.example', 'Association')",
            ).lastrowid
            # Keep only the soft-deleted target and merged loser target on this job for a deterministic check.
            conn.execute("DELETE FROM qualification_job_accounts WHERE job_id = 1 AND account_id != ?", (self.dir_acc,))
            conn.execute("UPDATE accounts SET deleted_at = ? WHERE id = ?", (timestamp(self.now), self.dir_acc))
            conn.execute("INSERT INTO account_merges(from_id, to_id, merged_at) VALUES (?, ?, ?)", (loser, self.cvent_acc, timestamp(self.now)))
            conn.execute("INSERT INTO qualification_job_accounts(job_id, account_id) VALUES (1, ?)", (loser,))
            conn.execute("UPDATE qualification_jobs SET total = (SELECT COUNT(*) FROM qualification_job_accounts WHERE job_id = 1) WHERE id = 1")

        def should_not_fetch(targets, **_kwargs):
            raise AssertionError(f"Unavailable targets must not be fetched: {targets}")

        with closing(connect(self.database)) as conn:
            self.assertEqual(crawl_batch(conn, clock=lambda: self.now, crawler=should_not_fetch), 1)
        with closing(connect(self.database, read_only=True)) as conn:
            job = conn.execute("SELECT state, processed, total, skipped, lease_until, lease_token FROM qualification_jobs WHERE id = 1").fetchone()
            self.assertEqual((job["state"], job["processed"], job["total"], job["skipped"]), ("done", 2, 2, 2))
            self.assertIsNone(job["lease_until"])
            self.assertIsNone(job["lease_token"])
            statuses = {
                row["account_id"]: (row["status"], row["error_code"])
                for row in conn.execute("SELECT account_id, status, error_code FROM qualification_job_accounts WHERE job_id = 1").fetchall()
            }
            self.assertEqual(statuses[self.dir_acc], ("skipped", "account_unavailable"))
            self.assertEqual(statuses[loser], ("skipped", "account_unavailable"))

    def test_concurrent_workers_claim_crawl_job_once_and_recover_expired_lease(self):
        manager = self.login("manager@example.test", "/operations")
        self.assertEqual(self.post(manager, f"/accounts/{self.dir_acc}/crawl").status_code, 303)

        entered = threading.Event()
        release = threading.Event()
        fetch_calls = []
        call_lock = threading.Lock()
        results = []

        def blocking_crawler(targets, **_kwargs):
            with call_lock:
                fetch_calls.append([t["account_id"] for t in targets])
            entered.set()
            release.wait(timeout=5)
            return [{
                "account_id": t["account_id"], "status": "ok", "pages_fetched": 1,
                "retryable": False, "error": "", "signals": [], "events": [],
            } for t in targets]

        def run_worker(name):
            with closing(connect(self.database)) as conn:
                results.append((name, crawl_batch(conn, clock=lambda: self.now, crawler=blocking_crawler)))

        w1 = threading.Thread(target=run_worker, args=("W1",))
        w1.start()
        self.assertTrue(entered.wait(timeout=5))
        # While W1 holds the lease mid-fetch, W2 cannot claim or fetch the same account.
        w2 = threading.Thread(target=run_worker, args=("W2",))
        w2.start()
        w2.join(timeout=5)
        release.set()
        w1.join(timeout=5)

        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual(dict(results), {"W1": 1, "W2": None})
        with closing(connect(self.database, read_only=True)) as conn:
            job = conn.execute("SELECT state, lease_until, lease_token FROM qualification_jobs WHERE id = 1").fetchone()
            self.assertEqual((job["state"], job["lease_until"], job["lease_token"]), ("done", None, None))
            qja = conn.execute("SELECT status, attempts FROM qualification_job_accounts WHERE job_id = 1").fetchone()
            self.assertEqual((qja["status"], qja["attempts"]), ("ok", 1))
            audits = conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'website_crawl'").fetchone()[0]
            self.assertEqual(audits, 1)

        # Simulate an abandoned running lease past expiry and verify the next worker reclaims and finishes it.
        self.assertEqual(self.post(manager, f"/accounts/{self.dir_acc}/crawl", force_recrawl="1").status_code, 303)
        with closing(connect(self.database)) as conn, transaction(conn):
            conn.execute(
                "UPDATE qualification_jobs SET state = 'running', lease_until = ?, lease_token = 'crashed' WHERE id = 2",
                (timestamp(self.now - timedelta(minutes=6)),),
            )
        recovered_calls = []

        def recover_crawler(targets, **_kwargs):
            recovered_calls.append([t["account_id"] for t in targets])
            return [{
                "account_id": t["account_id"], "status": "ok", "pages_fetched": 1,
                "retryable": False, "error": "", "signals": [], "events": [],
            } for t in targets]

        with closing(connect(self.database)) as conn:
            self.assertEqual(crawl_batch(conn, clock=lambda: self.now, crawler=recover_crawler), 2)
        self.assertEqual(recovered_calls, [[self.dir_acc]])

    def test_unexpected_crawler_exception_marks_job_failed_and_allows_retry(self):
        manager = self.login("manager@example.test", "/operations")
        self.assertEqual(self.post(manager, f"/accounts/{self.dir_acc}/crawl").status_code, 303)
        threads_before = {t.ident for t in threading.enumerate()}

        def exploding_crawler(_targets, **_kwargs):
            raise RuntimeError("boom")

        with closing(connect(self.database)) as conn:
            self.assertEqual(crawl_batch(conn, clock=lambda: self.now, crawler=exploding_crawler), 1)
        threads_after = {t.ident for t in threading.enumerate()}
        self.assertEqual(threads_after - threads_before, set())
        with closing(connect(self.database, read_only=True)) as conn:
            failed = conn.execute(
                "SELECT state, error, lease_until, lease_token FROM qualification_jobs WHERE id = 1",
            ).fetchone()
            self.assertEqual(failed["state"], "failed")
            self.assertIn("RuntimeError", failed["error"])
            self.assertIsNone(failed["lease_until"])
            self.assertIsNone(failed["lease_token"])

        # Existing retry flow re-queues and finishes cleanly.
        self.assertEqual(self.post(manager, "/operations/crawl-jobs/1/retry").status_code, 303)
        with closing(connect(self.database)) as conn:
            self.assertEqual(
                crawl_batch(
                    conn,
                    clock=lambda: self.now,
                    crawler=lambda targets, **_kw: [{
                        "account_id": t["account_id"], "status": "ok", "pages_fetched": 1,
                        "retryable": False, "error": "", "signals": [], "events": [],
                    } for t in targets],
                ),
                1,
            )
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertEqual(conn.execute("SELECT state FROM qualification_jobs WHERE id = 1").fetchone()[0], "done")

    def test_account_merge_repoints_single_crawl_target_account_id(self):
        from account_merge_store import SqlAccountMergeStore
        from crm_core.account_merge import plan_merge

        manager = self.login("manager@example.test", "/operations")
        with closing(connect(self.database)) as conn, transaction(conn):
            admin_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            loser = conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, organization_type) VALUES ('dup:cvent', 'Dup Assoc', 'cventassoc.example', 'Association')",
            ).lastrowid
        self.assertEqual(self.post(manager, f"/accounts/{loser}/crawl").status_code, 303)
        with closing(connect(self.database)) as conn:
            crawl_batch(conn, clock=lambda: self.now, crawler=lambda targets, **_kw: [{
                "account_id": t["account_id"], "status": "ok", "pages_fetched": 1,
                "retryable": False, "error": "", "signals": [], "events": [],
            } for t in targets])
        with closing(connect(self.database)) as conn, transaction(conn):
            store = SqlAccountMergeStore(conn)
            plan = plan_merge(store, [self.cvent_acc, loser])
            store.merge(plan, actor_id=admin_id, observed=self.now)
            target = conn.execute("SELECT target_account_id FROM qualification_jobs WHERE id = 1").fetchone()[0]
            self.assertEqual(target, self.cvent_acc)

    def test_long_running_crawl_renews_lease_and_blocks_reclaim(self):
        manager = self.login("manager@example.test", "/operations")
        self.assertEqual(self.post(manager, f"/accounts/{self.dir_acc}/crawl").status_code, 303)

        started = threading.Event()
        release = threading.Event()
        calls = []

        def slow_crawler(targets, **_kwargs):
            calls.append([t["account_id"] for t in targets])
            started.set()
            release.wait(timeout=5)
            return [{
                "account_id": t["account_id"], "status": "ok", "pages_fetched": 1,
                "retryable": False, "error": "", "signals": [], "events": [],
            } for t in targets]

        worker_result = []
        lease_duration = timedelta(milliseconds=350)
        heartbeat_interval = timedelta(milliseconds=70)
        real_clock = lambda: datetime.now(timezone.utc)

        def run_worker_a():
            with closing(connect(self.database)) as conn:
                worker_result.append(
                    crawl_batch(
                        conn,
                        clock=real_clock,
                        crawler=slow_crawler,
                        lease_duration=lease_duration,
                        heartbeat_interval=heartbeat_interval,
                    )
                )

        t_a = threading.Thread(target=run_worker_a)
        t_a.start()
        self.assertTrue(started.wait(timeout=5))

        with closing(connect(self.database, read_only=True)) as conn:
            initial = conn.execute(
                "SELECT state, lease_until, lease_token FROM qualification_jobs WHERE id = 1",
            ).fetchone()
            self.assertEqual(initial["state"], "running")
            initial_until = datetime.fromisoformat(initial["lease_until"])
            initial_token = initial["lease_token"]

        # Wait strictly past the original lease expiry while Worker A's heartbeat keeps renewing.
        deadline = initial_until + timedelta(milliseconds=120)
        while datetime.now(timezone.utc) < deadline:
            threading.Event().wait(0.03)

        with closing(connect(self.database, read_only=True)) as conn:
            renewed = conn.execute(
                "SELECT state, lease_until, lease_token FROM qualification_jobs WHERE id = 1",
            ).fetchone()
            self.assertEqual(renewed["state"], "running")
            self.assertEqual(renewed["lease_token"], initial_token)
            self.assertGreater(datetime.fromisoformat(renewed["lease_until"]), initial_until)

        # Worker B cannot reclaim while Worker A is healthy and renewing past the original expiry.
        with closing(connect(self.database)) as conn:
            self.assertIsNone(
                crawl_batch(
                    conn,
                    clock=real_clock,
                    crawler=lambda _targets, **_kw: (_ for _ in ()).throw(AssertionError("Worker B must not crawl")),
                    lease_duration=lease_duration,
                    heartbeat_interval=heartbeat_interval,
                )
            )

        release.set()
        t_a.join(timeout=5)
        self.assertFalse(t_a.is_alive())
        self.assertEqual(worker_result, [1])
        self.assertEqual(calls, [[self.dir_acc]])
        with closing(connect(self.database, read_only=True)) as conn:
            done = conn.execute(
                "SELECT state, lease_until, lease_token FROM qualification_jobs WHERE id = 1",
            ).fetchone()
            self.assertEqual((done["state"], done["lease_until"], done["lease_token"]), ("done", None, None))

    def test_expired_and_stale_lease_token_cannot_renew_or_persist(self):
        from growth_store import SqlGrowthStore

        manager = self.login("manager@example.test", "/operations")
        self.assertEqual(self.post(manager, f"/accounts/{self.dir_acc}/crawl").status_code, 303)

        # 1. Expired lease cannot be revived by its previous owner even before another worker reclaims.
        t0 = self.now
        with closing(connect(self.database)) as conn, transaction(conn):
            store = SqlGrowthStore(conn)
            claimed_a = store.claim_crawl_job("token-a", t0, t0 + timedelta(seconds=10))
            self.assertIsNotNone(claimed_a)
            self.assertFalse(store.renew_crawl_job(1, "token-a", t0 + timedelta(seconds=11), t0 + timedelta(seconds=21)))
            self.assertFalse(store.owns_crawl_job(1, "token-a", observed_at=t0 + timedelta(seconds=11)))

            # 2. Worker B reclaims the expired job with token-b; Worker A cannot renew or recompute progress.
            claimed_b = store.claim_crawl_job("token-b", t0 + timedelta(seconds=11), t0 + timedelta(seconds=21))
            self.assertIsNotNone(claimed_b)
            self.assertEqual(claimed_b["lease_token"], "token-b")
            self.assertFalse(store.renew_crawl_job(1, "token-a", t0 + timedelta(seconds=12), t0 + timedelta(seconds=22)))
            self.assertFalse(store.owns_crawl_job(1, "token-a", observed_at=t0 + timedelta(seconds=12)))
            self.assertFalse(store.recompute_crawl_job_progress(1, cursor=self.dir_acc, finished_at=t0 + timedelta(seconds=12), lease_token="token-a"))
            store.fail_crawl_job(1, "token-a", "stale failure", finished_at=t0 + timedelta(seconds=12))

            row = conn.execute("SELECT state, lease_token, error FROM qualification_jobs WHERE id = 1").fetchone()
            self.assertEqual((row["state"], row["lease_token"], row["error"]), ("running", "token-b", None))

        # 3. End-to-end: Worker A loses ownership mid-crawl; heartbeat stops further crawling and A writes nothing.
        with closing(connect(self.database)) as conn, transaction(conn):
            conn.execute("UPDATE qualification_jobs SET state = 'queued', lease_until = NULL, lease_token = NULL WHERE id = 1")

        entered = threading.Event()
        release = threading.Event()
        stop_observed = threading.Event()

        def stale_crawler(targets, *, stop_event, **_kwargs):
            entered.set()
            if stop_event.wait(timeout=5):
                stop_observed.set()
            release.wait(timeout=5)
            ext = extract_website_evidence([CrawlPage("https://medassoc.example", """
                <html><body><h1>Stale Forum</h1><p>Membership of 99,999.</p></body></html>
            """)], website_url="https://medassoc.example", observed_at=t0)
            return [{"account_id": t["account_id"], "status": "ok", "pages_fetched": 1, "retryable": False, "error": "", **ext} for t in targets]

        with closing(connect(self.database, read_only=True)) as conn:
            members_before = conn.execute("SELECT members FROM accounts WHERE id = ?", (self.dir_acc,)).fetchone()[0]
            audits_before = conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'website_crawl'").fetchone()[0]

        def run_stale_a():
            with closing(connect(self.database)) as conn:
                crawl_batch(
                    conn,
                    clock=lambda: datetime.now(timezone.utc),
                    crawler=stale_crawler,
                    lease_duration=timedelta(milliseconds=250),
                    heartbeat_interval=timedelta(milliseconds=60),
                )

        t_a = threading.Thread(target=run_stale_a)
        t_a.start()
        self.assertTrue(entered.wait(timeout=5))

        # Simulate Worker B stealing ownership with token-b before Worker A's next heartbeat.
        with closing(connect(self.database)) as conn, transaction(conn):
            future_iso = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="microseconds")
            conn.execute(
                "UPDATE qualification_jobs SET state = 'running', lease_until = ?, lease_token = 'token-b' WHERE id = 1",
                (future_iso,),
            )

        self.assertTrue(stop_observed.wait(timeout=5))
        release.set()
        t_a.join(timeout=5)
        self.assertFalse(t_a.is_alive())

        with closing(connect(self.database, read_only=True)) as conn:
            job = conn.execute("SELECT state, lease_token FROM qualification_jobs WHERE id = 1").fetchone()
            self.assertEqual((job["state"], job["lease_token"]), ("running", "token-b"))
            members_after = conn.execute("SELECT members FROM accounts WHERE id = ?", (self.dir_acc,)).fetchone()[0]
            audits_after = conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'website_crawl'").fetchone()[0]
            self.assertEqual(members_after, members_before)
            self.assertEqual(audits_after, audits_before)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL R4-03 workflow tests.")
class PostgresR403WorkflowTest(PostgresDatabase, CrawlWorkflowIntegrationTest):
    pass


if __name__ == "__main__":
    unittest.main()
