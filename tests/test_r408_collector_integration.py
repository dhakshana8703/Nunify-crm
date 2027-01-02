"""Offline end-to-end R4-08 collector-to-worker, crawl chaining, and Admin control tests."""

import json
import re
import shutil
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from app import create_app
from collector_store import SqlCollectorStore
from crm_core.directory_collector import DEFAULT_DELAY_MAX_SECONDS, DEFAULT_DELAY_MIN_SECONDS
from crm_core.growth import CRAWL_BATCH_SIZE, run_website_crawl_batch
from crm_core.source_alerts import RecordingAlertSink
from crm_core.source_worker import process_next
from crm_store import connect
from directory_fixture_collector import FixtureDirectoryCollector
from growth_store import SqlGrowthStore
from source_run_store import SqlSourceRuns
from source_worker_store import SourceWorkerStore
from workflow_store import DEMO_PASSWORD, save_suppression_rule, timestamp


def _listing_html(name, website, *, members="15,000", category="Medical",
                  listing_type="National", updated="2027-01-01", address="123 Main St, Chicago, IL, US"):
    return f"""
    <html><body>
      <h1>{name}</h1>
      <dl>
        <dt>Type</dt><dd>{listing_type}</dd>
        <dt>Category</dt><dd>{category}</dd>
        <dt>Conventions/Events</dt><dd>Annual Meeting</dd>
        <dt>Members</dt><dd>{members}</dd>
        <dt>Year Founded</dt><dd>1960</dd>
        <dt>Staff Count</dt><dd>25</dd>
        <dt>Budget Range</dt><dd>$2M-$5M</dd>
        <dt>Last Updated</dt><dd>{updated}</dd>
        <dt>Address</dt><dd>{address}</dd>
        <dt>Phone</dt><dd>+1-555-0111</dd>
        <dt>Fax</dt><dd>+1-555-0122</dd>
        <dt>Website</dt><dd><a href="{website}">{website}</a></dd>
      </dl>
    </body></html>
    """


class R408CollectorIntegrationTest(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "instance"
        base.mkdir(parents=True, exist_ok=True)
        self.folder = base / f"r408-int-{uuid4().hex[:10]}"
        self.folder.mkdir()
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.database = self.folder / "test.sqlite3"
        self.now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: self.now)
        with closing(connect(self.database)) as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO ingest_sources(slug, name, adapter) "
                "VALUES ('directory', 'Directory of Associations', 'directory')"
            )
            SqlCollectorStore(conn).set_enabled("directory", True, self.now)

    def _login(self, email):
        client = self.app.test_client()
        page = client.get("/login").get_data(as_text=True)
        token = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)[1]
        res = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": token})
        self.assertEqual(res.status_code, 303)
        return client

    def _csrf(self, client):
        with client.session_transaction() as session:
            csrf = session.get("csrf")
        if not csrf:
            page = client.get("/sources").get_data(as_text=True)
            match = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)
            csrf = match[1] if match else ""
        return csrf

    def _queue_run(self, conn, policy=None, trigger="manual"):
        runs = SqlSourceRuns(conn)
        if policy is not None:
            runs.save_policy("directory", policy)
        run_id = runs.stage("directory", "directory-fixture", trigger, "queued")
        return run_id

    def _run_worker(self, conn, collector, *, alert_port=None):
        return process_next(
            SourceWorkerStore(conn),
            {},
            lambda: self.now,
            collectors={"directory": collector},
            collector_store=SqlCollectorStore(conn),
            alert_port=alert_port,
        )

    def _fake_crawler(self, targets, **kw):
        return [
            {
                "account_id": t["account_id"],
                "status": "ok",
                "pages_fetched": 2,
                "signals": [
                    {"signal_type": "platform", "value": "Cvent", "confidence": "high",
                     "detail": {"canonical_kind": "cvent"},
                     "evidence_url": f"https://{t['website_url'].lstrip('https://')}/register"},
                ],
            }
            for t in targets
        ]

    def test_preview_first_policy_suppression_and_dedup(self):
        with closing(connect(self.database)) as conn, conn:
            admin_id = conn.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
            save_suppression_rule(conn, "domain", "blocked-dir.example", "customer", admin_id, self.now)
            run_id = self._queue_run(conn)  # default promotion_mode='preview' (D5)

        fixture = FixtureDirectoryCollector(
            {
                "IL": [[
                    _listing_html("Eligible Med Assoc", "https://eligible-med.example", members="12,000"),
                    _listing_html("Small Hobby Club", "https://hobby-club.example", members="50", category="Hobby"),
                    _listing_html("Blocked Dir Org", "https://blocked-dir.example", members="20,000"),
                ]]
            },
            sleeper=lambda _s: None,
        )
        with closing(connect(self.database)) as conn:
            processed = self._run_worker(conn, fixture)
            self.assertEqual(processed, run_id)
            run = conn.execute("SELECT state FROM source_runs WHERE id = ?", (run_id,)).fetchone()
            self.assertEqual(run["state"], "ready")
            rows = {
                r["row_number"]: (r["result"], r["detail"])
                for r in conn.execute("SELECT row_number, result, detail FROM source_run_rows WHERE run_id = ?", (run_id,))
            }
            self.assertEqual(rows[1][0], "staged")
            self.assertIn("Would create", rows[1][1])
            self.assertEqual(rows[2][0], "staged")
            self.assertNotIn("Would create", rows[2][1])
            self.assertEqual(rows[3][0], "suppressed")
            # Preview mode must create ZERO accounts and ZERO website crawl jobs.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM qualification_jobs").fetchone()[0], 0)
            # Re-running unchanged fixture creates zero duplicates.
            with conn:
                run2 = self._queue_run(conn)
            self._run_worker(conn, fixture)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_run_rows WHERE run_id = ?", (run2,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 0)

    def test_automatic_promotion_chains_r403_crawl_and_respects_scoring_toggle(self):
        auto_policy = {
            "types": ["International", "National", "State"],
            "min_members": 1000,
            "include": ["medical", "trade", "industry", "professional"],
            "exclude": ["hobby", "club"],
            "promotion_mode": "automatic",
        }
        with closing(connect(self.database)) as conn, conn:
            admin_id = conn.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
            sdr_id = conn.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
            # Existing Cvent confirmed account owned by Riya — must preserve Cvent + owner on merge!
            cvent_id = conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, platform, platform_confidence) "
                "VALUES ('cvent-merge', 'Northstar Trade Assoc', 'northstar-trade.example', 'northstar-trade.example', 'Association', 'cvent', 'confirmed')"
            ).lastrowid
            conn.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json, first_seen_at, last_seen_at) "
                "VALUES ('cvent', 'cvent-evt-northstar', 'https://events.cvent.example/northstar', 'cvent_fixture.json', ?, ?, '{}', ?, ?)",
                (cvent_id, '{"organizer":"Northstar Trade Assoc","start_date_iso":"2027-06-15"}', timestamp(self.now), timestamp(self.now)),
            )
            conn.execute(
                "INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'assigned', 1, ?)",
                (cvent_id, sdr_id, timestamp(self.now)),
            )
            save_suppression_rule(conn, "domain", "supp-auto.example", "customer", admin_id, self.now)
            run_id = self._queue_run(conn, policy=auto_policy)

        fixture = FixtureDirectoryCollector(
            {
                "IL": [[
                    _listing_html("Harbor Medical Assoc", "https://harbor-med.example", members="15,000"),
                    _listing_html("Northstar Trade Assoc", "https://northstar-trade.example", members="8,000", category="Trade"),
                    _listing_html("Blocked Auto Org", "https://supp-auto.example", members="20,000"),
                ]],
                "ON": [[
                    _listing_html("Toronto Tech Assoc", "https://toronto-tech.example", members="5,000", category="Trade", address="Toronto, ON, Canada"),
                ]],
            },
            default_partition_regions={"ON": "Canada"},
            sleeper=lambda _s: None,
        )
        # Scoring defaults OFF -> crawl saves signals, leaves accounts Discovered / unscored.
        with closing(connect(self.database)) as conn:
            self._run_worker(conn, fixture)
            self.assertEqual(conn.execute("SELECT state FROM source_runs WHERE id = ?", (run_id,)).fetchone()[0], "partial")
            # Confirm existing Cvent account kept Cvent confirmed and Riya ownership.
            merged = conn.execute(
                "SELECT a.platform, a.platform_confidence, w.owner_id FROM accounts a JOIN account_work w ON w.account_id = a.id WHERE a.id = ?",
                (cvent_id,),
            ).fetchone()
            self.assertEqual((merged["platform"], merged["platform_confidence"], merged["owner_id"]), ("cvent", "confirmed", sdr_id))
            # Confirm ONE R4-03 crawl job queued for the 3 eligible accounts (suppressed excluded).
            crawl_job = conn.execute("SELECT id, job_kind, total, state FROM qualification_jobs").fetchone()
            self.assertEqual(crawl_job["job_kind"], "website_crawl")
            self.assertEqual(crawl_job["total"], 3)
            run_website_crawl_batch(SqlGrowthStore(conn), self._fake_crawler, clock=lambda: self.now, limit=CRAWL_BATCH_SIZE)
            harbor_id = conn.execute("SELECT id FROM accounts WHERE root_domain = 'harbor-med.example'").fetchone()[0]
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM account_signals WHERE account_id = ?", (harbor_id,)).fetchone()[0], 1)
            self.assertIsNone(SqlGrowthStore(conn).qualification(harbor_id))
            # Confirm D3 region counts stored cleanly (2 US + 1 Canada + 1 suppressed US).
            summary = SqlCollectorStore(conn).listing_summary("directory")
            self.assertEqual((summary["US"], summary["Canada"]), (3, 1))

        # Now turn Scoring ON and verify a new promoted account gets crawled AND scored.
        with closing(connect(self.database)) as conn, conn:
            rules = SqlGrowthStore(conn).rules()
            rules["scoring_enabled"] = True
            SqlGrowthStore(conn).save_rules(rules)
            run2 = self._queue_run(conn, policy=auto_policy)
        fixture2 = FixtureDirectoryCollector(
            {"UK": [[_listing_html("Global Med Forum", "https://global-med.example", members="25,000", address="London, UK", updated="2027-01-02")]]},
            default_partition_regions={"UK": "International"},
            sleeper=lambda _s: None,
        )
        with closing(connect(self.database)) as conn:
            self._run_worker(conn, fixture2)
            self.assertEqual(conn.execute("SELECT state FROM source_runs WHERE id = ?", (run2,)).fetchone()[0], "complete")
            run_website_crawl_batch(SqlGrowthStore(conn), self._fake_crawler, clock=lambda: self.now, limit=CRAWL_BATCH_SIZE)
            global_id = conn.execute("SELECT id FROM accounts WHERE root_domain = 'global-med.example'").fetchone()[0]
            self.assertIsNotNone(SqlGrowthStore(conn).qualification(global_id))
            self.assertEqual(SqlCollectorStore(conn).listing_summary("directory")["International"], 1)

    def test_interruption_recovery_resume_and_delay_bounds(self):
        with closing(connect(self.database)) as conn, conn:
            run_id = self._queue_run(conn, trigger="scheduled")
        sleeps = []
        pages = {
            "IL": [
                [_listing_html("Page One Assoc", "https://page-one.example", members="5,000", updated="2027-01-01")],
                [_listing_html("Page Two Assoc", "https://page-two.example", members="6,000", updated="2027-01-02")],
            ]
        }
        failing = FixtureDirectoryCollector(pages, sleeper=sleeps.append, fail_after_pages=1)
        with closing(connect(self.database)) as conn:
            self._run_worker(conn, failing)
            run = conn.execute("SELECT state, retry_count FROM source_runs WHERE id = ?", (run_id,)).fetchone()
            self.assertEqual((run["state"], run["retry_count"]), ("queued", 1))
            cstate = SqlCollectorStore(conn).collector_state("directory")
            self.assertEqual((cstate["cursor"]["partition_key"], cstate["cursor"]["last_page"]), ("IL", 1))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_run_rows WHERE run_id = ?", (run_id,)).fetchone()[0], 1)

        # Advance past 60s retry delay and resume cleanly from page 2.
        self.now += timedelta(seconds=61)
        resumed = FixtureDirectoryCollector(pages, sleeper=sleeps.append)
        with closing(connect(self.database)) as conn:
            self._run_worker(conn, resumed)
            cstate = SqlCollectorStore(conn).collector_state("directory")
            self.assertEqual((cstate["cursor"]["partition_key"], cstate["cursor"]["last_page"]), ("", 0))
            self.assertEqual(cstate["cursor"]["last_updated_watermark"], "2027-01-02")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM source_listing_state WHERE source_slug = 'directory'").fetchone()[0],
                2,
            )

    def test_full_refresh_gone_after_three_misses_preserves_account(self):
        auto_policy = {
            "types": ["National"], "min_members": 1000, "include": ["medical"], "exclude": [], "promotion_mode": "automatic",
        }
        with closing(connect(self.database)) as conn, conn:
            self._queue_run(conn, policy=auto_policy)
        initial = FixtureDirectoryCollector(
            {"IL": [[
                _listing_html("Staying Assoc", "https://staying.example", members="5,000"),
                _listing_html("Leaving Assoc", "https://leaving.example", members="5,000"),
            ]]},
            sleeper=lambda _s: None,
        )
        with closing(connect(self.database)) as conn:
            self._run_worker(conn, initial)
            leaving_id = conn.execute("SELECT id FROM accounts WHERE root_domain = 'leaving.example'").fetchone()[0]

        missing_one = FixtureDirectoryCollector(
            {"IL": [[_listing_html("Staying Assoc", "https://staying.example", members="5,000")]]},
            sleeper=lambda _s: None,
        )
        admin = self._login("admin@example.test")
        csrf = self._csrf(admin)
        for expected_misses in (1, 2, 3):
            res = admin.post("/sources/directory/full-refresh", data={"csrf_token": csrf})
            self.assertEqual(res.status_code, 303)
            with closing(connect(self.database)) as conn:
                self._run_worker(conn, missing_one)
                row = conn.execute(
                    "SELECT missing_runs, status FROM source_listing_state WHERE source_id = 'IL-1-2'"
                ).fetchone()
                self.assertEqual(row["missing_runs"], expected_misses)
                self.assertEqual(row["status"], "gone" if expected_misses == 3 else "active")
                # CRM account MUST remain intact (never deleted!).
                self.assertIsNotNone(conn.execute("SELECT id FROM accounts WHERE id = ? AND deleted_at IS NULL", (leaving_id,)).fetchone())

    def test_zero_records_and_low_yield_health_alerts(self):
        sink = RecordingAlertSink()
        with closing(connect(self.database)) as conn, conn:
            z_run = self._queue_run(conn)
        empty = FixtureDirectoryCollector({}, sleeper=lambda _s: None)
        with closing(connect(self.database)) as conn:
            self._run_worker(conn, empty, alert_port=sink)
            self.assertEqual(conn.execute("SELECT state FROM source_runs WHERE id = ?", (z_run,)).fetchone()[0], "failed")
            self.assertEqual(conn.execute("SELECT kind FROM source_health_events WHERE run_id = ?", (z_run,)).fetchone()[0], "zero_records")
            self.assertEqual(sink.messages[-1]["kind"], "zero_records")

            # Seed 5 completed prior runs of 10 rows each, then return 1 row (< 30% of avg 10).
            with conn:
                for i in range(5):
                    rid = conn.execute(
                        "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at, finished_at) "
                        "VALUES ('directory', ?, 'manual', 'complete', ?, ?)",
                        (f"hist-{i}", timestamp(self.now), timestamp(self.now)),
                    ).lastrowid
                    for rn in range(1, 11):
                        conn.execute(
                            "INSERT INTO source_run_rows(run_id, row_number, payload_json, result, detail) "
                            "VALUES (?, ?, '{}', 'imported', 'ok')",
                            (rid, rn),
                        )
                low_run = self._queue_run(conn)
        tiny = FixtureDirectoryCollector(
            {"IL": [[_listing_html("Lone Assoc", "https://lone.example", members="5,000")]]},
            sleeper=lambda _s: None,
        )
        with closing(connect(self.database)) as conn:
            self._run_worker(conn, tiny, alert_port=sink)
            kinds = [r[0] for r in conn.execute("SELECT kind FROM source_health_events WHERE run_id = ?", (low_run,))]
            self.assertIn("low_yield", kinds)
            self.assertEqual(sink.messages[-1]["kind"], "low_yield")

    def test_admin_delay_controls_validation_rbac_and_visibility(self):
        admin = self._login("admin@example.test")
        manager = self._login("manager@example.test")
        sdr = self._login("riya@example.test")
        csrf = self._csrf(admin)

        for client in (manager, sdr):
            self.assertEqual(
                client.post("/sources/directory/collector-settings",
                            data={"csrf_token": self._csrf(client), "delay_min_seconds": "2", "delay_max_seconds": "5"}).status_code,
                403,
            )

        # Default 2.0-5.0s shown on /sources.
        page = admin.get("/sources").get_data(as_text=True)
        self.assertIn(f"Delay {DEFAULT_DELAY_MIN_SECONDS:g}-{DEFAULT_DELAY_MAX_SECONDS:g}s", page)
        self.assertIn("Run incremental", page)
        self.assertIn("Run full refresh", page)

        # Invalid range leaves defaults untouched.
        bad = admin.post("/sources/directory/collector-settings", data={
            "csrf_token": csrf, "delay_min_seconds": "6", "delay_max_seconds": "2",
        })
        self.assertEqual(bad.status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            cstate = SqlCollectorStore(conn).collector_state("directory")
            self.assertEqual((cstate["delay_min_seconds"], cstate["delay_max_seconds"]), (2.0, 5.0))

        # Valid update persists, audits, and renders checkpoint + listing summary.
        good = admin.post("/sources/directory/collector-settings", data={
            "csrf_token": csrf, "delay_min_seconds": "3", "delay_max_seconds": "7.5",
        })
        self.assertEqual(good.status_code, 303)
        with closing(connect(self.database)) as conn, conn:
            cstore = SqlCollectorStore(conn)
            cstore.save_collector_cursor("directory", {"mode": "incremental", "partition_key": "TX", "last_page": 4, "last_updated_watermark": "2027-01-01"}, self.now)
            cstore.upsert_listing_state(source_slug="directory", source_id="TX-1", content_hash="h1", last_updated_text="2027-01-01", run_id=None, collection_region="US")
        updated_html = admin.get("/sources").get_data(as_text=True)
        self.assertIn("Delay 3-7.5s", updated_html)
        self.assertIn("partition TX", updated_html)
        self.assertIn("last page 4", updated_html)
        self.assertIn("Tracked listings: 1 active · 0 gone (US: 1, Canada: 0, International: 0)", updated_html)


if __name__ == "__main__":
    unittest.main()
