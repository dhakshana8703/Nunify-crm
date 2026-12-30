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
from account_merge_store import SqlAccountMergeStore
from app import create_app
from crm_core.account_merge import apply_merge, plan_merge
from crm_core.ingest import evaluate_intake
from crm_core.website_crawl import CrawlPage, extract_website_evidence
from crm_store import connect
from growth_ops import qualify as qualify_account_score, rules as qualification_rules
from growth_store import SqlGrowthStore
from ingest_store import SourceStore
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import DEMO_PASSWORD, transaction


class R404WorkflowTest(unittest.TestCase):
    def setUp(self):
        base = (Path(__file__).resolve().parents[1] / "instance").resolve()
        self.directory = base / f"r404-workflow-{uuid4().hex[:10]}"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.database = self.database_target()
        self.now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

    def database_target(self):
        return self.directory / "r404.sqlite3"

    def _score_account(self, account_id):
        with closing(connect(self.database)) as db, transaction(db):
            account = db.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            return qualify_account_score(db, dict(account), observed=self.now, config=qualification_rules(db))

    def _start_app(self):
        app = create_app(self.database, demo=True)
        app.testing = True
        app.config["CRM_CLOCK"] = lambda: self.now
        from crm_core.growth import DEFAULT_RULES
        with closing(connect(self.database)) as db, transaction(db):
            db.execute(
                "INSERT INTO workflow_settings(key, value) VALUES ('qualification', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps({**DEFAULT_RULES, "scoring_enabled": True}),),
            )
        return app

    @staticmethod
    def _login(app, email, landing="/today"):
        client = app.test_client()
        page = client.get("/login")
        csrf = re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data)[1].decode()
        res = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": csrf})
        assert res.status_code in (302, 303), res.status_code
        assert client.get(landing).status_code == 200
        return client

    @staticmethod
    def _post(client, url, **data):
        with client.session_transaction() as sess:
            csrf = sess["csrf"]
        return client.post(url, data={"csrf_token": csrf, **data})

    def test_additive_r404_migration_preserves_existing_records(self):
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
            """)
            with transaction(db):
                aid = db.execute("""
                    INSERT INTO accounts(identity_key, name, domain, organization_type)
                    VALUES ('dir:old', 'Legacy Assoc', 'legacyassoc.org', 'Association')
                """).lastrowid
                db.execute("""
                    INSERT INTO qualifications(account_id, score, signals, observed_at, override)
                    VALUES (?, 55, '[{"label":"Legacy","points":55}]', '2026-11-01T00:00:00+00:00', 1)
                """, (aid,))
                db.execute("""
                    INSERT INTO account_work(account_id, stage, revision)
                    VALUES (?, 'qualified', 2)
                """, (aid,))

        create_app(self.database, demo=True)
        create_app(self.database, demo=False)

        with closing(connect(self.database, read_only=True)) as db:
            qual_cols = {row["name"] for row in db.execute("PRAGMA table_info(qualifications)")}
            work_cols = {row["name"] for row in db.execute("PRAGMA table_info(account_work)")}
            self.assertTrue({"breakdown_json", "rules_version"} <= qual_cols)
            self.assertIn("disqualification_reason", work_cols)
            qual = db.execute(
                "SELECT score, override, rules_version FROM qualifications WHERE account_id = ?",
                (aid,),
            ).fetchone()
            self.assertEqual(tuple(qual), (55, 1, 1))
            work = db.execute("SELECT stage, revision FROM account_work WHERE account_id = ?", (aid,)).fetchone()
            self.assertEqual(tuple(work), ("qualified", 2))

    def test_signal_changes_recalculate_stages_reasons_and_protect_owned_work(self):
        app = self._start_app()
        with closing(connect(self.database)) as db, transaction(db):
            riya_id = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            # 1. Unassigned Directory association with 5,000 members -> initial score 8 (<40 -> Disqualified: Low fit)
            assoc_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:med', 'MedSociety', 'medsoc.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'd-med', 'https://dir.test/med', 'dir.json', ?, '{"members":"5,000"}', '{}')
            """, (assoc_id,))

            # 2. Owned working account -> signal change must update score without changing stage or owner
            owned_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:owned', 'Owned Assoc', 'ownedassoc.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'working', 4, '2026-12-01T00:00:00+00:00')
            """, (owned_id, riya_id))

            # 3. Organization for type-change recalculation (Unknown -> Agency)
            agency_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type, type_rule)
                VALUES ('cvent:ag', 'Acme Prod', 'acmeprod.com', 'Unknown', 'manual')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('cvent', 'cv-ag-1', 'https://web.cvent.com/event/ag1', 'cvent.json', ?,
                        '{"event_name":"Annual Expo","start_date_iso":"2027-05-10"}', '{}')
            """, (agency_id,))

            from account_facts_store import refresh_account_facts
            refresh_account_facts(db, (assoc_id, owned_id, agency_id), observed=self.now)

        manager = self._login(app, "manager@example.test", "/operations")
        admin = self._login(app, "admin@example.test", "/operations")

        # Initial scoring on unassigned assoc_id gives 8 points -> Disqualified (Low fit)
        self._score_account(assoc_id)
        self._score_account(owned_id)
        self._score_account(agency_id)

        page_low = manager.get(f"/accounts/{assoc_id}").data
        self.assertIn(b"8 points", page_low)
        self.assertIn(b"Disqualification reason: Low fit", page_low)
        self.assertIn(b"Association members (1,000-9,999)", page_low)

        # Now website crawl adds Swoogo (+15), conference (+20), 2027-05-15 event (+20) -> 8+15+20+20 = 63!
        with closing(connect(self.database)) as db, transaction(db):
            store = SqlGrowthStore(db)
            assoc_ext = extract_website_evidence([CrawlPage("https://medsoc.org/conf", """
                <html><body>
                  <h1>2027 MedSociety Annual Conference</h1>
                  <p>May 15-17, 2027 · Austin, TX</p>
                  <a href="https://events.swoogo.com/med27">Register</a>
                </body></html>
            """)], website_url="https://medsoc.org", observed_at=self.now)
            store.save_account_crawl_outcome(assoc_id, {"status": "ok", "pages_fetched": 1, **assoc_ext}, self.now)

            owned_ext = extract_website_evidence([CrawlPage("https://ownedassoc.org/conf", """
                <html><body>
                  <h1>2027 Owned Annual Summit</h1>
                  <p>June 10-12, 2027</p>
                  <a href="https://events.swoogo.com/owned27">Register</a>
                </body></html>
            """)], website_url="https://ownedassoc.org", observed_at=self.now)
            store.save_account_crawl_outcome(owned_id, {"status": "ok", "pages_fetched": 1, **owned_ext}, self.now)

        page_high = manager.get(f"/accounts/{assoc_id}").data
        self.assertIn(b"63 points", page_high)
        self.assertNotIn(b"Disqualification reason: Low fit", page_high)
        self.assertIn(b"Qualified", page_high)

        # Verify DB stage promotion and breakdown reconciliation; owned working stage untouched
        with closing(connect(self.database, read_only=True)) as db:
            w_assoc = db.execute(
                "SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (assoc_id,)
            ).fetchone()
            self.assertEqual(tuple(w_assoc), ("qualified", None))
            q_assoc = db.execute(
                "SELECT score, breakdown_json FROM qualifications WHERE account_id = ?", (assoc_id,)
            ).fetchone()
            breakdown = json.loads(q_assoc["breakdown_json"])
            self.assertEqual(q_assoc["score"], 63)
            self.assertEqual(sum(row["points"] for row in breakdown), 63)

            w_owned = db.execute(
                "SELECT owner_id, stage, revision FROM account_work WHERE account_id = ?", (owned_id,)
            ).fetchone()
            self.assertEqual(tuple(w_owned), (riya_id, "working", 4))
            q_owned = db.execute("SELECT score FROM qualifications WHERE account_id = ?", (owned_id,)).fetchone()
            self.assertEqual(q_owned["score"], 55)  # 15 Swoogo + 20 conf + 20 4-9m

            # Admin changing type Unknown -> Agency immediately adds +10 Agency points (70 -> 80)
            q_ag_before = db.execute("SELECT score FROM qualifications WHERE account_id = ?", (agency_id,)).fetchone()
            self.assertEqual(q_ag_before["score"], 70)

        self.assertEqual(self._post(
            admin, f"/accounts/{agency_id}/organization-type", previous_type="Unknown", organization_type="Agency",
        ).status_code, 303)
        with closing(connect(self.database, read_only=True)) as db:
            q_ag_after = db.execute("SELECT score FROM qualifications WHERE account_id = ?", (agency_id,)).fetchone()
            self.assertEqual(q_ag_after["score"], 80)

        # Merging a duplicate Cvent source into assoc_id adds Cvent confirmed (+15 delta) and 2+ sources (+10) -> 88
        with closing(connect(self.database)) as db, transaction(db):
            admin_id = db.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            dup_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('cv:meddup', 'MedSociety', 'medsoc.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('cvent', 'cv-med-dup', 'https://web.cvent.com/event/meddup', 'cvent.json', ?,
                        '{"event_name":"Annual Expo","start_date_iso":"2027-05-15"}', '{}')
            """, (dup_id,))
            merge_store = SqlAccountMergeStore(db)
            plan = plan_merge(merge_store, [assoc_id, dup_id], observed=self.now)
            apply_merge(merge_store, plan, actor_id=admin_id, observed=self.now)

        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT score FROM qualifications WHERE account_id = ?", (assoc_id,)).fetchone()[0], 88)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)

    def test_nightly_recalculation_updates_time_sensitive_bands(self):
        app = self._start_app()
        # Observed = 2026-12-18
        # Target event = 2027-05-01 (4-9m -> +20) + Swoogo (+15) + 5,000 members (+8) = 43 (>= 40 Qualified)
        with closing(connect(self.database)) as db, transaction(db):
            acc_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:time', 'Timing Assoc', 'timingassoc.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'd-time', 'https://dir.test/time', 'dir.json', ?, '{"members":"5,000"}', '{}')
            """, (acc_id,))
            store = SqlGrowthStore(db)
            ext = extract_website_evidence([CrawlPage("https://timingassoc.org", """
                <html><body>
                  <p>Over 5,000 members.</p>
                  <a href="https://events.swoogo.com/timing">Register</a>
                </body></html>
            """)], website_url="https://timingassoc.org", observed_at=self.now)
            # Inject an event row without conference title so exact points are 15 + 8 + 20 = 43
            ext["signals"] = [s for s in ext["signals"] if s["signal_type"] != "runs_conference"]
            ext["event"] = {"name": "Spring Retreat", "start_date": "2027-05-01", "url": "https://timingassoc.org"}
            store.save_account_crawl_outcome(acc_id, {"status": "ok", "pages_fetched": 1, **ext}, self.now)

        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT score FROM qualifications WHERE account_id = ?", (acc_id,)).fetchone()[0], 43)
            self.assertEqual(db.execute("SELECT stage FROM account_work WHERE account_id = ?", (acc_id,)).fetchone()[0], "qualified")

        # First worker pass on 2026-12-18 completes nightly mark; repeat pass on same day skips
        with closing(connect(self.database)) as db, patch("worker.workflow_store.utcnow", return_value=self.now):
            worker.run_pass(db, Path("."), Path("."))
            first_state = SqlGrowthStore(db).nightly_recalculation_state()
            self.assertEqual(first_state["done_day"], "2026-12-18")
            worker.run_pass(db, Path("."), Path("."))

        # Advance 60 days to 2027-02-16: 2027-05-01 enters 1-3 month window (+5 instead of +20) -> 28 -> Disqualified: Low fit!
        self.now = self.now + timedelta(days=60)
        with closing(connect(self.database)) as db, patch("worker.workflow_store.utcnow", return_value=self.now):
            worker.run_pass(db, Path("."), Path("."))

        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT score FROM qualifications WHERE account_id = ?", (acc_id,)).fetchone()[0], 28)
            work = db.execute("SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (acc_id,)).fetchone()
            self.assertEqual(tuple(work), ("disqualified", "low_fit"))

        manager = self._login(app, "manager@example.test", "/operations")
        ops_html = manager.get("/operations").data
        self.assertIn(b"Last nightly fit recalculation:", ops_html)
        self.assertIn(b"2027-02-16", ops_html)

    def test_manager_override_protection_account_ui_and_permissions(self):
        app = self._start_app()
        with closing(connect(self.database)) as db, transaction(db):
            riya_id = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            unassigned_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:ov', 'Override Assoc', 'ovassoc.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'd-ov', 'https://dir.test/ov', 'dir.json', ?, '{"members":"2,000"}', '{}')
            """, (unassigned_id,))
            owned_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('cv:owned2', 'Owned View Assoc', 'ownedview.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'assigned', 1, '2026-12-01T00:00:00+00:00')
            """, (owned_id, riya_id))

            from account_facts_store import refresh_account_facts
            refresh_account_facts(db, (unassigned_id, owned_id), observed=self.now)

        manager = self._login(app, "manager@example.test", "/operations")
        riya = self._login(app, "riya@example.test", "/my-accounts")
        jordan = self._login(app, "jordan@example.test", "/my-accounts")
        ae = self._login(app, "ae@example.test", "/handoffs")

        # Score unassigned account (<40 -> Disqualified low_fit)
        self._score_account(unassigned_id)
        self._score_account(owned_id)

        # Permissions: SDR and AE cannot override fit or view other reps' accounts; legacy /qualify route is gone
        self.assertEqual(self._post(riya, f"/accounts/{owned_id}/qualification-override", decision="qualified").status_code, 403)
        self.assertEqual(self._post(ae, f"/accounts/{owned_id}/qualification-override", decision="qualified").status_code, 403)
        self.assertEqual(self._post(manager, f"/accounts/{owned_id}/qualify").status_code, 404)
        self.assertEqual(riya.get(f"/accounts/{owned_id}").status_code, 200)
        self.assertEqual(jordan.get(f"/accounts/{owned_id}").status_code, 403)

        # Manager overrides score=8 account to Qualified; persists even after crawl recalculation & nightly pass!
        self.assertEqual(self._post(manager, f"/accounts/{unassigned_id}/qualification-override", decision="qualified").status_code, 303)
        with closing(connect(self.database)) as db, transaction(db):
            store = SqlGrowthStore(db)
            ext = extract_website_evidence([CrawlPage("https://ovassoc.org", """
                <html><body><p>Small workshop, 2,000 members.</p></body></html>
            """)], website_url="https://ovassoc.org", observed_at=self.now)
            store.save_account_crawl_outcome(unassigned_id, {"status": "ok", "pages_fetched": 1, **ext}, self.now)

        self.now = self.now + timedelta(days=1)
        with closing(connect(self.database)) as db, patch("worker.workflow_store.utcnow", return_value=self.now):
            worker.run_pass(db, Path("."), Path("."))

        with closing(connect(self.database, read_only=True)) as db:
            q_row = db.execute("SELECT score, override FROM qualifications WHERE account_id = ?", (unassigned_id,)).fetchone()
            self.assertEqual(tuple(q_row), (8, 1))
            w_row = db.execute("SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (unassigned_id,)).fetchone()
            self.assertEqual(tuple(w_row), ("qualified", None))

        # Restoring automatic stage applies score < 40 -> Disqualified: Low fit cleanly
        self.assertEqual(self._post(manager, f"/accounts/{unassigned_id}/qualification-override", decision="auto").status_code, 303)
        with closing(connect(self.database, read_only=True)) as db:
            q_auto = db.execute("SELECT override FROM qualifications WHERE account_id = ?", (unassigned_id,)).fetchone()
            self.assertIsNone(q_auto["override"])
            w_auto = db.execute("SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (unassigned_id,)).fetchone()
            self.assertEqual(tuple(w_auto), ("disqualified", "low_fit"))

        # Override to Disqualified even on high-score evidence records manager_override and preserves stage
        with closing(connect(self.database)) as db, transaction(db):
            SqlGrowthStore(db).save_account_crawl_outcome(unassigned_id, {
                "status": "ok", "pages_fetched": 1,
                **extract_website_evidence([CrawlPage("https://ovassoc.org/conf", """
                    <html><body>
                      <h1>2027 Override Annual Conference</h1>
                      <p>July 10-12, 2027</p>
                      <a href="https://events.swoogo.com/ov27">Register</a>
                    </body></html>
                """)], website_url="https://ovassoc.org", observed_at=self.now),
            }, self.now)
        self.assertEqual(self._post(manager, f"/accounts/{unassigned_id}/qualification-override", decision="disqualified").status_code, 303)
        page_ov = manager.get(f"/accounts/{unassigned_id}").data
        self.assertIn(b"Manual override: Disqualified", page_ov)
        self.assertIn(b"Disqualification reason: Manager override", page_ov)

    def test_admin_weight_editing_validation_permissions_and_recalc(self):
        app = self._start_app()
        with closing(connect(self.database)) as db, transaction(db):
            agency_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type, type_rule)
                VALUES ('ag:cfg', 'Cfg Agency', 'cfgagency.com', 'Agency', 'manual')
            """).lastrowid

        admin = self._login(app, "admin@example.test", "/operations")
        manager = self._login(app, "manager@example.test", "/operations")
        self._score_account(agency_id)

        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT score FROM qualifications WHERE account_id = ?", (agency_id,)).fetchone()[0], 10)
            self.assertEqual(db.execute("SELECT stage FROM account_work WHERE account_id = ?", (agency_id,)).fetchone()[0], "disqualified")

        base_payload = {
            "terms": "conference, annual meeting, summit, convention, expo, symposium",
            "platform_domains": "cvent.com=Cvent\ncventevents.com=Cvent\nswoogo.com=Swoogo\neventbrite.com=Eventbrite\nwhova.com=Whova",
            "qualified_at": "40",
            "weight_platform_cvent_confirmed": "30",
            "weight_platform_paid_detected": "15",
            "weight_runs_conference": "20",
            "weight_next_event_planning": "20",
            "weight_next_event_followup": "5",
            "weight_events_per_year_5_plus": "10",
            "weight_members_10000_plus": "15",
            "weight_members_1000_to_9999": "8",
            "weight_agency_multiplier": "45",
            "weight_multi_source": "10",
            "daily_auto_budget": "10",
        }

        # Manager forbidden from editing Admin weights
        self.assertEqual(self._post(manager, "/operations/qualification-settings", **base_payload).status_code, 403)
        # Negative weight or invalid threshold rejected with 400 cleanly
        bad_payload = dict(base_payload, weight_agency_multiplier="-1")
        self.assertEqual(self._post(admin, "/operations/qualification-settings", **bad_payload).status_code, 400)
        bad_threshold = dict(base_payload, qualified_at="999")
        self.assertEqual(self._post(admin, "/operations/qualification-settings", **bad_threshold).status_code, 400)

        # Valid Admin update raises agency weight to 45 -> recalculates scored agency 10 -> 45 and promotes stage!
        res = self._post(admin, "/operations/qualification-settings", **base_payload)
        self.assertEqual(res.status_code, 303)
        with closing(connect(self.database, read_only=True)) as db:
            q_row = db.execute(
                "SELECT score, rules_version FROM qualifications WHERE account_id = ?", (agency_id,)
            ).fetchone()
            self.assertEqual(tuple(q_row), (45, 2))
            w_row = db.execute(
                "SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (agency_id,)
            ).fetchone()
            self.assertEqual(tuple(w_row), ("qualified", None))

        audit_html = admin.get("/audit-log").data
        self.assertIn(b"Changed the fit scoring weights", audit_html)
        self.assertEqual(self._check_zero_credits(), (0, 0))

    def _check_zero_credits(self):
        with closing(connect(self.database, read_only=True)) as db:
            return (
                db.execute("SELECT COUNT(*) FROM credit_jobs").fetchone()[0],
                db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0],
            )

    def test_suppression_separation_override_blocking_and_removal_recalculation(self):
        app = self._start_app()
        with closing(connect(self.database)) as db, transaction(db):
            riya_id = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            # 1. Unassigned low-fit association (members=2000 -> score 8) overridden to Qualified
            low_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:sup-low', 'Suppressed LowFit Assoc', 'suplow.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('directory', 'd-sup-low', 'https://dir.test/sl', 'dir.json', ?, '{"members":"2,000"}', '{}')
            """, (low_id,))

            # 2. Unassigned high-fit association (cvent conf 2027-05-01 -> score 70)
            high_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('cv:sup-high', 'Suppressed HighFit Assoc', 'suphigh.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('cvent', 'cv-sup-h', 'https://web.cvent.com/event/sh', 'cvent.json', ?,
                        '{"event_name":"Annual Expo","start_date_iso":"2027-05-01"}', '{}')
            """, (high_id,))

            # 3. Owned working account (should never change owner or stage)
            owned_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('cv:sup-own', 'Suppressed Owned Assoc', 'supowned.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES ('cvent', 'cv-sup-o', 'https://web.cvent.com/event/so', 'cvent.json', ?,
                        '{"event_name":"Annual Summit","start_date_iso":"2027-05-15"}', '{}')
            """, (owned_id,))
            db.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'working', 4, '2026-12-01T00:00:00+00:00')
            """, (owned_id, riya_id))

            # 4. Unscored unassigned account
            unscored_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('dir:sup-none', 'Unscored Suppressed Assoc', 'supnone.org', 'Association')
            """).lastrowid
            db.execute("""
                INSERT INTO account_work(account_id, stage, revision) VALUES (?, 'discovered', 0)
            """, (unscored_id,))

            from account_facts_store import refresh_account_facts
            refresh_account_facts(db, (low_id, high_id, owned_id), observed=self.now)

        manager = self._login(app, "manager@example.test", "/operations")
        admin = self._login(app, "admin@example.test", "/operations")

        # Score the 3 accounts and set an obsolete Manager override (Qualified) on the 8-point account.
        for acc_id in (low_id, high_id, owned_id):
            self._score_account(acc_id)
        self.assertEqual(self._post(manager, f"/accounts/{low_id}/qualification-override", decision="qualified").status_code, 303)

        # Suppress all 4 domains.
        for dom in ("suplow.org", "suphigh.org", "supowned.org", "supnone.org"):
            self.assertEqual(self._post(
                admin, "/suppression", kind="domain", value=dom, reason="customer", reason_note="Existing customer",
            ).status_code, 303)

        with closing(connect(self.database, read_only=True)) as db:
            # Genuine scores preserved; obsolete Manager overrides cleared; stages updated for unowned FIT_STAGES only.
            self.assertEqual(
                tuple(db.execute("SELECT score, override FROM qualifications WHERE account_id = ?", (low_id,)).fetchone()),
                (8, None),
            )
            self.assertEqual(
                tuple(db.execute("SELECT score, override FROM qualifications WHERE account_id = ?", (high_id,)).fetchone()),
                (70, None),
            )
            self.assertEqual(
                tuple(db.execute("SELECT owner_id, stage, disqualification_reason FROM account_work WHERE account_id = ?", (low_id,)).fetchone()),
                (None, "disqualified", "suppressed"),
            )
            self.assertEqual(
                tuple(db.execute("SELECT owner_id, stage, disqualification_reason FROM account_work WHERE account_id = ?", (high_id,)).fetchone()),
                (None, "disqualified", "suppressed"),
            )
            self.assertEqual(
                tuple(db.execute("SELECT owner_id, stage, revision, disqualification_reason FROM account_work WHERE account_id = ?", (owned_id,)).fetchone()),
                (riya_id, "working", 4, None),
            )
            self.assertEqual(
                tuple(db.execute("SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (unscored_id,)).fetchone()),
                ("disqualified", "suppressed"),
            )
            self.assertIsNone(db.execute("SELECT 1 FROM qualifications WHERE account_id = ?", (unscored_id,)).fetchone())

        # Manager override while suppressed returns 409 Conflict and cannot mutate override.
        self.assertEqual(
            self._post(manager, f"/accounts/{high_id}/qualification-override", decision="qualified").status_code, 409,
        )
        with closing(connect(self.database, read_only=True)) as db:
            self.assertIsNone(db.execute("SELECT override FROM qualifications WHERE account_id = ?", (high_id,)).fetchone()[0])

        # Nightly pass preserves genuine scores and suppressed exclusion without restoring overrides.
        with closing(connect(self.database)) as db, patch("worker.workflow_store.utcnow", return_value=self.now):
            worker.run_pass(db, Path("."), Path("."))
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(
                tuple(db.execute("SELECT score, override FROM qualifications WHERE account_id = ?", (high_id,)).fetchone()),
                (70, None),
            )

        # Account UI shows retained score + suppressed exclusion, never Qualified, and hides override/scoring controls.
        sup_html = manager.get(f"/accounts/{high_id}?show_suppressed=1").data
        self.assertIn(b"70 points", sup_html)
        self.assertIn(b"Suppressed - Excluded from qualification", sup_html)
        self.assertIn(b"Disqualification reason: Suppressed", sup_html)
        self.assertNotIn(b"Automatic stage: Qualified", sup_html)
        self.assertNotIn(b"Manual override: Qualified", sup_html)
        self.assertNotIn(b"Override: Qualified", sup_html)
        self.assertNotIn(b"Score account", sup_html)

        # Remove suppression for all 4 domains.
        with closing(connect(self.database, read_only=True)) as db:
            rule_ids = [
                row["id"] for row in db.execute(
                    "SELECT id FROM suppression WHERE removed_at IS NULL AND value IN ('suplow.org', 'suphigh.org', 'supowned.org', 'supnone.org')"
                )
            ]
        for rule_id in rule_ids:
            self.assertEqual(self._post(admin, f"/suppression/{rule_id}/remove").status_code, 303)

        with closing(connect(self.database, read_only=True)) as db:
            # Low-fit account recalculates to Disqualified (low_fit) and NEVER restores old override=1!
            self.assertEqual(
                tuple(db.execute("SELECT score, override FROM qualifications WHERE account_id = ?", (low_id,)).fetchone()),
                (8, None),
            )
            self.assertEqual(
                tuple(db.execute("SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (low_id,)).fetchone()),
                ("disqualified", "low_fit"),
            )
            # High-fit account recalculates to Qualified cleanly!
            self.assertEqual(
                tuple(db.execute("SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (high_id,)).fetchone()),
                ("qualified", None),
            )
            # Owned account remains Working!
            self.assertEqual(
                tuple(db.execute("SELECT owner_id, stage FROM account_work WHERE account_id = ?", (owned_id,)).fetchone()),
                (riya_id, "working"),
            )
            # Unscored account returns to Discovered without creating a qualification row!
            self.assertEqual(
                tuple(db.execute("SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?", (unscored_id,)).fetchone()),
                ("discovered", None),
            )
            self.assertIsNone(db.execute("SELECT 1 FROM qualifications WHERE account_id = ?", (unscored_id,)).fetchone())

    def test_upload_recalculation_runs_once_on_change_and_skips_unchanged_replay(self):
        app = self._start_app()
        run_ids = []
        with closing(connect(self.database)) as db, transaction(db):
            acc_id = db.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type, type_rule, root_domain)
                VALUES ('ag:up', 'Upload Society', 'uploadsoc.org', 'Association', 'manual', 'uploadsoc.org')
            """).lastrowid
            db.execute("INSERT INTO ingest_sources(slug, name, adapter) VALUES ('directory', 'Directory', 'directory') ON CONFLICT DO NOTHING")
            db.execute("""
                INSERT INTO qualifications(account_id, score, signals, observed_at)
                VALUES (?, 0, '[]', '2026-12-01T00:00:00+00:00')
            """, (acc_id,))
            admin_id = db.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            for name in ("u1.csv", "u2.csv", "u3.csv"):
                rid = db.execute("""
                    INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at)
                    VALUES ('directory', ?, 'upload', 'complete', '2026-12-18T12:00:00+00:00')
                """, (name,)).lastrowid
                db.execute("""
                    INSERT INTO file_upload_runs(run_id, uploader_id, content_sha256, sheet_name, headers_json, mapping_json, defaults_json, keep_columns_json, staged_count, updated_at)
                    VALUES (?, ?, ?, '', '[]', '{}', '{}', '[]', 1, '2026-12-18T12:00:00+00:00')
                """, (rid, admin_id, f"sha-{name}"))
                run_ids.append(rid)

        base_payload = {
            "name": "Upload Society",
            "domain": "uploadsoc.org",
            "website": "https://uploadsoc.org",
            "source_id": "DIR-UP-RECALC",
            "members": "12,000",
            "_file_upload": True,
            "_upload_source_slug": "directory",
            "_upload_row_number": 1,
            "_upload_mapping": {"name": "Name", "domain": "Website", "members": "Members", "city": "City"},
            "_upload_attributes": {"City": "Boston"},
        }

        calls = 0
        orig = SqlGrowthStore.recalculate_account_fit

        def tracked(store_self, *args, **kwargs):
            nonlocal calls
            calls += 1
            return orig(store_self, *args, **kwargs)

        with patch.object(SqlGrowthStore, "recalculate_account_fit", tracked):
            with closing(connect(self.database)) as db, transaction(db):
                store = SourceStore(db)
                # 1. Relevant upload (new Directory source + 12,000 members): must recalculate EXACTLY ONCE.
                status1, _ = evaluate_intake(store, "directory", {**base_payload, "_upload_run_id": run_ids[0]})
                self.assertEqual(status1, "imported")
                self.assertEqual(calls, 1)

            with closing(connect(self.database, read_only=True)) as db:
                qual1 = db.execute(
                    "SELECT score, observed_at FROM qualifications WHERE account_id = ?", (acc_id,),
                ).fetchone()
                self.assertEqual(qual1["score"], 15)
                first_observed = qual1["observed_at"]

            with closing(connect(self.database)) as db, transaction(db):
                store = SourceStore(db)
                # 2. Exact unchanged replay: 0 recalculations and observed_at preserved!
                status2, _ = evaluate_intake(store, "directory", {**base_payload, "_upload_run_id": run_ids[1]})
                self.assertEqual(status2, "unchanged")
                self.assertEqual(calls, 1)

                # 3. Non-scoring attribute change (City Boston -> Austin): 0 unnecessary recalculations!
                status3, _ = evaluate_intake(store, "directory", {
                    **base_payload, "_upload_run_id": run_ids[2], "_upload_attributes": {"City": "Austin"},
                })
                self.assertEqual(status3, "imported")
                self.assertEqual(calls, 1)

        with closing(connect(self.database, read_only=True)) as db:
            qual2 = db.execute(
                "SELECT score, observed_at FROM qualifications WHERE account_id = ?", (acc_id,),
            ).fetchone()
            self.assertEqual((qual2["score"], qual2["observed_at"]), (15, first_observed))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM account_sources WHERE account_id = ?", (acc_id,)).fetchone()[0], 3)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL R4-04 workflow tests.")
class PostgresR404WorkflowTest(PostgresDatabase, R404WorkflowTest):
    pass


if __name__ == "__main__":
    unittest.main()
