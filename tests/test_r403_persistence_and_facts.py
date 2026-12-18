import json
import os
import shutil
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from account_facts_store import initialize_account_facts, refresh_daily_account_facts
from account_merge_store import SqlAccountMergeStore
from app import create_app
from crm_core.account_facts import derive_account_facts
from crm_core.account_merge import apply_merge, plan_merge
from crm_core.website_crawl import CrawlPage, extract_website_evidence
from crm_store import connect
from growth_store import SqlGrowthStore, initialize as initialize_growth
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


TODAY = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


class R403PersistenceAndFactsTest(unittest.TestCase):
    def setUp(self):
        base = (Path(__file__).resolve().parents[1] / "instance").resolve()
        self.directory = base / f"r403-persist-{uuid4().hex[:10]}"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.database = self.database_target()

    def database_target(self):
        return self.directory / "persist.sqlite3"

    def test_additive_upgrade_idempotent_and_preserves_preexisting_records(self):
        # Build a pre-R4-03 database with old schema tables (no account_signals/events or new columns).
        with closing(connect(self.database)) as db:
            db.executescript("""
                CREATE TABLE accounts (
                    id INTEGER PRIMARY KEY,
                    identity_key TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    organization_type TEXT NOT NULL DEFAULT 'Unknown',
                    owner TEXT,
                    deleted_at TEXT
                );
                CREATE TABLE source_records (
                    id INTEGER PRIMARY KEY,
                    source TEXT NOT NULL CHECK (source IN ('cvent', 'directory')),
                    source_id TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    account_id INTEGER REFERENCES accounts(id),
                    review_reason TEXT,
                    details_json TEXT NOT NULL,
                    raw_json TEXT NOT NULL,
                    UNIQUE (source, source_id)
                );
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    role TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    daily_unlock_quota INTEGER NOT NULL DEFAULT 25
                );
                CREATE TABLE people (
                    id INTEGER PRIMARY KEY,
                    account_id INTEGER NOT NULL REFERENCES accounts(id),
                    name TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
                    status TEXT NOT NULL DEFAULT 'not_contacted',
                    do_not_contact INTEGER NOT NULL DEFAULT 0,
                    persona TEXT NOT NULL DEFAULT '',
                    origin TEXT NOT NULL DEFAULT 'manual',
                    unlocked INTEGER NOT NULL DEFAULT 0,
                    email_verified INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE account_work (
                    account_id INTEGER PRIMARY KEY REFERENCES accounts(id),
                    owner_id INTEGER REFERENCES users(id),
                    stage TEXT NOT NULL DEFAULT 'discovered',
                    revision INTEGER NOT NULL DEFAULT 0,
                    assigned_at TEXT
                );
                CREATE TABLE qualifications (
                    account_id INTEGER PRIMARY KEY REFERENCES accounts(id),
                    score INTEGER NOT NULL,
                    signals TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    override INTEGER
                );
                CREATE TABLE qualification_jobs (
                    id INTEGER PRIMARY KEY,
                    requested_by INTEGER NOT NULL REFERENCES users(id),
                    scope TEXT NOT NULL CHECK (scope IN ('all', 'cvent', 'directory', 'both')),
                    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'failed', 'done')),
                    policy_json TEXT NOT NULL,
                    planning_start INTEGER NOT NULL,
                    planning_end INTEGER NOT NULL,
                    observed_at TEXT NOT NULL,
                    observed_day TEXT NOT NULL,
                    total INTEGER NOT NULL DEFAULT 0,
                    last_account_id INTEGER NOT NULL DEFAULT 0,
                    processed INTEGER NOT NULL DEFAULT 0,
                    scored INTEGER NOT NULL DEFAULT 0,
                    qualified INTEGER NOT NULL DEFAULT 0,
                    suppressed INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    finished_at TEXT
                );
                CREATE TABLE qualification_job_accounts (
                    job_id INTEGER NOT NULL REFERENCES qualification_jobs(id),
                    account_id INTEGER NOT NULL REFERENCES accounts(id),
                    PRIMARY KEY (job_id, account_id)
                );
            """)
            with transaction(db):
                db.execute("""
                    INSERT INTO users(name, email, role, timezone, password_hash)
                    VALUES ('Admin', 'admin@example.test', 'admin', 'UTC', 'hash')
                """)
                uid = db.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
                aid = db.execute("""
                    INSERT INTO accounts(identity_key, name, domain, organization_type)
                    VALUES ('dir:1', 'Old Assoc', 'oldassoc.org', 'Association')
                """).lastrowid
                db.execute("""
                    INSERT INTO qualifications(account_id, score, signals, observed_at, override)
                    VALUES (?, 55, '[{"label":"Manual","points":55}]', '2026-11-01T00:00:00+00:00', 1)
                """, (aid,))
                db.execute("""
                    INSERT INTO qualification_jobs(requested_by, scope, state, policy_json, planning_start, planning_end,
                                                   observed_at, observed_day, total, processed, scored)
                    VALUES (?, 'directory', 'done', '{}', 4, 9, '2026-11-01', '2026-11-01', 1, 1, 1)
                """, (uid,))

        # Run full app/store initialization twice to confirm idempotency.
        create_app(self.database, demo=True)
        create_app(self.database, demo=False)

        with closing(connect(self.database)) as db:
            acct = db.execute("SELECT name, domain, website_crawled_at, website_crawl_status FROM accounts WHERE identity_key = 'dir:1'").fetchone()
            self.assertEqual(tuple(acct), ("Old Assoc", "oldassoc.org", None, ""))
            qual = db.execute("SELECT score, override FROM qualifications WHERE account_id = (SELECT id FROM accounts WHERE identity_key = 'dir:1')").fetchone()
            self.assertEqual(tuple(qual), (55, 1))
            tables = {row[0] for row in db.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
                if getattr(db, "dialect", "sqlite") == "postgresql"
                else "SELECT name FROM sqlite_master WHERE type = 'table'"
            )}
            self.assertTrue({"account_signals", "events", "event_orgs"} <= tables)
            job_cols = {row["name"] for row in db.execute("PRAGMA table_info(qualification_jobs)")}
            self.assertTrue({"job_kind", "force_recrawl", "crawled", "skipped", "failed_accounts"} <= job_cols)

    def test_signals_event_dedup_precedence_overrides_and_uploaded_candidates(self):
        create_app(self.database, demo=True)
        with closing(connect(self.database)) as db, transaction(db):
            # 1. Cvent account with confirmed Cvent event date & score override
            cvent_acc = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('cv:1', 'Cvent Assoc', 'cventassoc.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('cvent', 'ev-cvent-1', 'https://web.cvent.com/event/1', 'cvent.json', ?,
                        '{"event_name":"Cvent Conf","start_date_iso":"2027-08-10"}', '{}')
            """, (cvent_acc,))
            db.execute("""
                INSERT INTO qualifications(account_id, score, signals, observed_at, override)
                VALUES (?, 80, '[{"label":"Existing score","points":80}]', '2026-12-01T00:00:00+00:00', 1)
            """, (cvent_acc,))

            # 2. Uploaded Directory-only account (no source_records row!) with member band 1,000-4,999
            dir_acc = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:up', 'Uploaded Assoc', 'uploadedassoc.org', 'Association')
            """).lastrowid
            db.execute("INSERT INTO ingest_sources(slug, name, adapter) VALUES ('directory', 'Directory', 'directory') ON CONFLICT DO NOTHING")
            db.execute("""
                INSERT INTO imported_source_evidence(source_slug, external_id, account_id, source_url, observed_at, payload_json)
                VALUES ('directory', 'DIR-UP-1', ?, 'https://directoryofassociations.com/view.cfm?di=1', '2026-12-01', ?)
            """, (dir_acc, json.dumps({
                "_file_upload": True,
                "_upload_source_slug": "directory",
                "members": "1,000-4,999",
                "country": "United States",
            })))

            # 3. Admin-overridden account (members + platform pinned manually)
            override_acc = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type, fact_overrides_json)
                VALUES ('ov:1', 'Pinned Assoc', 'pinnedassoc.org', 'Association', ?)
            """, (json.dumps({"members": 7777, "platform": "cvent"}),)).lastrowid
            db.execute("""
                INSERT INTO imported_source_evidence(source_slug, external_id, account_id, source_url, observed_at, payload_json)
                VALUES ('directory', 'DIR-OV-1', ?, 'https://directoryofassociations.com/view.cfm?di=2', '2026-12-01', ?)
            """, (override_acc, json.dumps({"_file_upload": True, "_upload_source_slug": "directory", "country": "US"})))

            store = SqlGrowthStore(db)
            candidates = {row["account_id"]: dict(row) for row in store.qualification_candidates()}
            self.assertIn(dir_acc, candidates)
            self.assertEqual(candidates[dir_acc]["has_directory"], 1)

            # Crawl Cvent account: page mentions Swoogo, later event, 25,000+ members -> Cvent wins platform/date, crawl fills members.
            cvent_extract = extract_website_evidence([CrawlPage("https://cventassoc.org/conf", """
                <html><body>
                  <h1>2027 Autumn Symposium</h1>
                  <p>November 4-6, 2027 · Miami, FL</p>
                  <p>Serving over 25,000 members.</p>
                  <a href="https://events.swoogo.com/autumn27">Register</a>
                </body></html>
            """)], website_url="https://cventassoc.org", observed_at=TODAY)
            store.save_account_crawl_outcome(cvent_acc, {"status": "ok", "pages_fetched": 1, **cvent_extract}, TODAY)

            # Crawl signal change recalculates score (30 Cvent + 20 conf + 20 4-9m + 15 25k+ members = 85) while preserving override.
            qual = db.execute("SELECT score, override FROM qualifications WHERE account_id = ?", (cvent_acc,)).fetchone()
            self.assertEqual(tuple(qual), (85, 1))
            # Crawl evidence still saved in account_signals + events/event_orgs.
            sigs = store.account_signals(cvent_acc)
            self.assertTrue(any(s["signal_type"] == "platform" and s["signal_value"] == "Swoogo" for s in sigs))
            evs = store.account_events(cvent_acc)
            self.assertEqual(len(evs), 1)
            self.assertEqual(evs[0]["start_date"], "2027-11-04")
            # Canonical Cvent facts remain authoritative; missing members gets filled.
            cvent_row = db.execute("""
                SELECT platform, platform_confidence, next_event_date, members, website_crawled_at, website_crawl_status
                FROM accounts WHERE id = ?
            """, (cvent_acc,)).fetchone()
            self.assertEqual((cvent_row["platform"], cvent_row["platform_confidence"], cvent_row["next_event_date"], cvent_row["members"]),
                             ("cvent", "confirmed", "2027-08-10", 25000))
            self.assertIsNotNone(cvent_row["website_crawled_at"])
            self.assertEqual(cvent_row["website_crawl_status"], "ok")

            # Failed re-crawl must preserve website_crawled_at, signals, and events.
            store.save_account_crawl_outcome(cvent_acc, {
                "status": "failed", "error_code": "network_error", "error": "Timeout", "pages_fetched": 0,
            }, TODAY)
            cvent_after_fail = db.execute("SELECT website_crawled_at, website_crawl_status, website_crawl_error FROM accounts WHERE id = ?",
                                          (cvent_acc,)).fetchone()
            self.assertEqual(cvent_after_fail["website_crawled_at"], cvent_row["website_crawled_at"])
            self.assertEqual(cvent_after_fail["website_crawl_status"], "failed")
            self.assertEqual(len(store.account_signals(cvent_acc)), len(sigs))

            # Crawl Uploaded Directory account: dateless event first -> later re-crawl discovers date -> single deduplicated event row!
            dir_extract1 = extract_website_evidence([
                CrawlPage("https://uploadedassoc.org", "<a href='/summit'>Summit</a>"),
                CrawlPage("https://uploadedassoc.org/summit", """
                    <html><body>
                      <h1>2027 Uploaded Leaders Summit</h1>
                      <a href="https://reg.customportal.io/summit">Register</a>
                    </body></html>
                """),
            ], website_url="https://uploadedassoc.org", observed_at=TODAY)
            store.save_account_crawl_outcome(dir_acc, {"status": "ok", "pages_fetched": 2, **dir_extract1}, TODAY)

            dir_extract2 = extract_website_evidence([
                CrawlPage("https://uploadedassoc.org", "<a href='/summit'>Summit</a>"),
                CrawlPage("https://uploadedassoc.org/summit", """
                    <html><body>
                      <h1>2027 Uploaded Leaders Summit</h1>
                      <p>May 14-16, 2027 · Denver, CO</p>
                      <p>Membership of 12,000.</p>
                      <a href="https://reg.customportal.io/summit">Register</a>
                    </body></html>
                """),
            ], website_url="https://uploadedassoc.org", observed_at=TODAY)
            store.save_account_crawl_outcome(dir_acc, {"status": "ok", "pages_fetched": 2, **dir_extract2}, TODAY)
            dir_events = store.account_events(dir_acc)
            self.assertEqual(len(dir_events), 1)
            self.assertEqual((dir_events[0]["start_date"], dir_events[0]["location"]), ("2027-05-14", "Denver, CO"))
            dir_row = db.execute("""
                SELECT platform, platform_detail, platform_confidence, next_event_date, members, country, region
                FROM accounts WHERE id = ?
            """, (dir_acc,)).fetchone()
            self.assertEqual(tuple(dir_row),
                             ("other_detected", "reg.customportal.io", "detected", "2027-05-14", 12000, "United States", "US"))

            # Admin manual overrides must remain protected across crawls and daily refresh.
            ov_extract = extract_website_evidence([CrawlPage("https://pinnedassoc.org/expo", """
                <html><body>
                  <h1>2027 Pinned Expo</h1>
                  <p>Membership of 99,000.</p>
                  <a href="https://events.swoogo.com/pinned">Register</a>
                </body></html>
            """)], website_url="https://pinnedassoc.org", observed_at=TODAY)
            store.save_account_crawl_outcome(override_acc, {"status": "ok", "pages_fetched": 1, **ov_extract}, TODAY)
        refresh_daily_account_facts(connect_and_keep := connect(self.database), TODAY)
        with closing(connect_and_keep) as db:
            ov_row = db.execute("SELECT platform, platform_confidence, members FROM accounts WHERE id = ?",
                                (override_acc,)).fetchone()
            self.assertEqual(tuple(ov_row), ("cvent", "confirmed", 7777))

    def test_merge_repoints_crawl_signals_events_and_freshness(self):
        create_app(self.database, demo=True)
        with closing(connect(self.database)) as db, transaction(db):
            admin_id = db.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            winner = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('merge:w', 'Alpha Assoc', 'alpha.org', 'Association')
            """).lastrowid
            loser = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('merge:l', 'Alpha Assoc', 'sub.alpha.org', 'Association')
            """).lastrowid
            store = SqlGrowthStore(db)
            extract = extract_website_evidence([CrawlPage("https://sub.alpha.org/conf", """
                <html><body>
                  <h1>Alpha 2027 Annual Conference</h1>
                  <p>July 12-14, 2027 · Austin, TX</p>
                  <a href="https://whova.com/portal/alpha">Register</a>
                </body></html>
            """)], website_url="https://sub.alpha.org", observed_at=TODAY)
            store.save_account_crawl_outcome(loser, {"status": "ok", "pages_fetched": 1, **extract}, TODAY)

            merge_store = SqlAccountMergeStore(db)
            plan = plan_merge(merge_store, [winner, loser], observed=TODAY)
            apply_merge(merge_store, plan, actor_id=admin_id, observed=TODAY)

            winner_row = db.execute("""
                SELECT platform, platform_detail, next_event_date, website_crawled_at
                FROM accounts WHERE id = ?
            """, (winner,)).fetchone()
            self.assertEqual((winner_row["platform"], winner_row["platform_detail"], winner_row["next_event_date"]),
                             ("other_detected", "Whova", "2027-07-12"))
            self.assertIsNotNone(winner_row["website_crawled_at"])
            self.assertEqual({s["signal_type"] for s in store.account_signals(winner)},
                             {"runs_conference", "next_event_date", "platform"})
            self.assertEqual(len(store.account_events(winner)), 1)
            self.assertEqual(store.account_signals(loser), [])
            self.assertEqual(store.account_events(loser), [])

    def test_legacy_directory_lower_bound_regression_preserved(self):
        # Pure policy check: legacy non-upload range still ignored while exact & crawl fill safely.
        legacy = derive_account_facts(
            observed_on=TODAY.date(),
            events=[],
            listings=[{"members": "1,000-4,999", "country": "US"}],
            crawl_signals=[{"signal_type": "member_count", "signal_value": "5500", "detail": {"count": 5500, "precision": "lower_bound"}}],
        )
        self.assertEqual(legacy["members"], 5500)
        legacy_no_crawl = derive_account_facts(
            observed_on=TODAY.date(),
            events=[],
            listings=[{"members": "1,000-4,999", "country": "US"}],
        )
        self.assertIsNone(legacy_no_crawl["members"])


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL R4-03 persistence tests.")
class PostgresR403PersistenceTest(PostgresDatabase, R403PersistenceAndFactsTest):
    pass


if __name__ == "__main__":
    unittest.main()
