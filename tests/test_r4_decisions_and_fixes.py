"""Focused regressions for R4-01..R4-08 decisions and Category B defect fixes."""

import json
import re
import shutil
import unittest
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from app import create_app
from crm_core.audit_history import project_event
from crm_core.file_uploads import preview_rows
from crm_core.fit_scoring import FitEvidence, evaluate_account_fit
from crm_core.growth import DEFAULT_RULES, enrich_next, merged_qualification_rules, score_qualification
from crm_core.source_runs import connector_available
from crm_core.website_crawl import CrawlPage, extract_website_evidence
from crm_store import connect
from directory_source import RAW_FIELDS
from growth_store import SqlGrowthStore
from source_run_store import SqlSourceRuns
from workflow_store import DEMO_PASSWORD, save_suppression_rule, timestamp, transaction


class R4DecisionsAndFixesTest(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "instance"
        base.mkdir(parents=True, exist_ok=True)
        self.directory = base / f"r4-fixes-{uuid4().hex[:10]}"
        self.directory.mkdir()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.database = self.directory / "test.sqlite3"
        self.now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.app.config["CRM_CLOCK"] = lambda: self.now

    def login(self, email, landing="/operations"):
        client = self.app.test_client()
        page = client.get("/login")
        csrf = re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data)[1].decode()
        res = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": csrf})
        self.assertEqual(res.status_code, 303)
        self.assertEqual(client.get(landing).status_code, 200)
        return client

    def post(self, client, url, data=None):
        with client.session_transaction() as session:
            csrf = session["csrf"]
        return client.post(url, data={"csrf_token": csrf, **(data or {})})

    def test_scoring_defaults_off_and_leaves_accounts_discovered(self):
        self.assertIn("scoring_enabled", DEFAULT_RULES)
        self.assertIs(DEFAULT_RULES["scoring_enabled"], False)
        with closing(connect(self.database)) as conn, transaction(conn):
            acc_id = conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('k:off', 'Off Test Assoc', 'offtest.example', 'offtest.example', 'Association')",
            ).lastrowid
            store = SqlGrowthStore(conn)
            res = score_qualification(store, {"id": acc_id}, observed=self.now, config=store.rules())
            self.assertIsNone(res)
            self.assertIsNone(store.qualification(acc_id))
            work = conn.execute("SELECT stage FROM account_work WHERE account_id = ?", (acc_id,)).fetchone()
            self.assertIsNone(work)

    def test_unrecognized_vendor_scores_zero_and_known_vendor_scores_fifteen(self):
        from crm_core.fit_scoring import is_unrecognized_platform
        domains = {"cvent.com": "Cvent", "swoogo.com": "Swoogo", "eventbrite.com": "Eventbrite"}
        self.assertTrue(is_unrecognized_platform("other_detected", "custom-reg-vendor.example", domains))
        self.assertFalse(is_unrecognized_platform("other_detected", "Swoogo", domains))
        self.assertFalse(is_unrecognized_platform("cvent", None, domains))

        cfg = merged_qualification_rules({**DEFAULT_RULES, "scoring_enabled": True, "platform_domains": domains})
        ev_unknown = FitEvidence(platform="other_detected", platform_confidence="detected",
                                 platform_detail="custom-reg-vendor.example")
        res_unknown = evaluate_account_fit(ev_unknown, observed_on=date(2026, 12, 30), config=cfg)
        self.assertEqual(res_unknown["score"], 0)

        ev_known = FitEvidence(platform="other_detected", platform_confidence="detected", platform_detail="Swoogo")
        res_known = evaluate_account_fit(ev_known, observed_on=date(2026, 12, 30), config=cfg)
        self.assertEqual(res_known["score"], 15)

    def test_northstar_event_name_pairs_with_dated_page(self):
        pages = [
            CrawlPage(
                url="https://northstar.example/",
                final_url="https://northstar.example/",
                html="<html><body><a href='/summit'>Summit</a><a href='/annual-conference'>Annual Conference</a></body></html>",
            ),
            CrawlPage(
                url="https://northstar.example/summit",
                final_url="https://northstar.example/summit",
                html="<html><body><h1>Leadership Summit</h1><p>Details coming soon.</p></body></html>",
            ),
            CrawlPage(
                url="https://northstar.example/annual-conference",
                final_url="https://northstar.example/annual-conference",
                html="<html><body><h1>Northstar Annual Conference 2027</h1><p>March 3-5, 2027 · McCormick Place, Chicago, IL</p></body></html>",
            ),
        ]
        extracted = extract_website_evidence(pages, website_url="https://northstar.example/", observed_at=self.now)
        self.assertEqual(extracted["summary"]["next_event_date"], "2027-03-03")
        self.assertEqual(extracted["summary"]["event_name"], "Northstar Annual Conference 2027")

    def test_directory_raw_fields_include_all_17_scraper_fields(self):
        expected_17 = {
            "state_code", "name", "type", "category", "conventions_events", "member_count",
            "year_founded", "staff_count", "budget_range", "last_updated", "address",
            "contact_person", "contact_title", "phone", "fax", "website", "source_url",
        }
        self.assertTrue(expected_17.issubset(set(RAW_FIELDS)), f"Missing: {expected_17 - set(RAW_FIELDS)}")

    def test_manual_upload_available_when_connector_disconnected(self):
        run = {"adapter": "directory", "source_slug": "directory", "trigger": "upload"}
        self.assertTrue(connector_available(run, {}))

    def test_error_export_audit_keeps_source_slug(self):
        entity, entity_id, _before, _after = project_event(
            "source_upload_error_export",
            None,
            {"run_id": 2, "source_slug": "directory", "row_count": 16},
            5,
            timestamp(self.now),
        )
        self.assertEqual((entity, entity_id), ("source", "directory"))

    def test_preview_flags_within_file_subdomain_conflict_as_review(self):
        rows = [
            (2, {"name": "Prairie Finance Institute", "website": "https://prairie-fin.example"}),
            (3, {"name": "Prairie Finance Events", "website": "https://events.prairie-fin.example"}),
        ]
        mapping = {"name": "name", "domain": "website"}
        result = preview_rows(rows, mapping, {}, (), [], lambda _p: ("imported", "Would create an account."))
        self.assertEqual(result["rows"][2][0], "new")
        self.assertEqual(result["rows"][3][0], "review")
        self.assertIn("shared with a differently named", result["rows"][3][1])
        # With a Directory promotion policy active, review rows stay unselected.
        pol_result = preview_rows(
            rows, mapping, {}, (), [], lambda _p: ("imported", "Would create an account."),
            policy_reason=lambda _raw, _p: "",
        )
        self.assertEqual(pol_result["rows"][3][0], "review")
        self.assertFalse(pol_result["rows"][3][2])

    def test_people_search_does_not_consume_daily_unlock_quota(self):
        with closing(connect(self.database)) as conn, transaction(conn):
            sdr_id = conn.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            acc_id = conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('k:quota', 'Quota Assoc', 'quota.example', 'quota.example', 'Association')",
            ).lastrowid
            conn.execute(
                "INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) "
                "VALUES (?, ?, 'qualified', 1, ?)",
                (acc_id, sdr_id, timestamp(self.now)),
            )
            conn.execute(
                "INSERT INTO credit_jobs(account_id, person_id, actor_id, action, state, on_day, budget_day, request_key, created_at) "
                "VALUES (?, NULL, ?, 'people_search', 'queued', '2026-12-30', '2026-12-30', 'q-search-1', ?)",
                (acc_id, sdr_id, timestamp(self.now)),
            )
            store = SqlGrowthStore(conn)
            self.assertEqual(store.credit_usage(sdr_id, "2026-12-30"), 0)

        # Offline people_search must write zero credit_ledger charge rows.
        class OfflineDouble:
            requires_confirmation = False
            def __call__(self, job, *, idempotency_key):
                return {"candidates": [{"apollo_person_id": "p-1", "name": "Demo Lead", "title": "Executive Director"}]}

        with closing(connect(self.database)) as conn:
            enrich_next(SqlGrowthStore(conn), OfflineDouble(), clock=lambda: self.now)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)

    def test_operations_inverted_threshold_copy_and_assignment_dropdown_and_toggle(self):
        admin = self.login("admin@example.test", "/operations")
        # Default scoring state is OFF (Paused).
        ops_html = admin.get("/operations").get_data(as_text=True)
        self.assertIn("Paused", ops_html)
        # Raise threshold to 70 and verify no broken "70-59" string appears.
        res = self.post(admin, "/operations/qualification-settings", {
            "terms": "conference, annual meeting",
            "platform_domains": "cvent.com=Cvent\nswoogo.com=Swoogo",
            "qualified_at": "70",
            "daily_auto_budget": "5",
            **{f"weight_{k}": str(v) for k, v in DEFAULT_RULES["scoring_weights"].items()},
        })
        self.assertEqual(res.status_code, 303)
        ops_html2 = admin.get("/operations").get_data(as_text=True)
        self.assertNotIn("70-59", ops_html2)

        # Toggle scoring ON and back OFF cleanly.
        self.assertEqual(self.post(admin, "/operations/scoring-toggle", {"scoring_enabled": "1"}).status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertIs(SqlGrowthStore(conn).rules()["scoring_enabled"], True)
        self.assertEqual(self.post(admin, "/operations/scoring-toggle", {"scoring_enabled": "0"}).status_code, 303)
        with closing(connect(self.database, read_only=True)) as conn:
            self.assertIs(SqlGrowthStore(conn).rules()["scoring_enabled"], False)

        # Verify Assignment dropdown filter options and unrecognized badge.
        with closing(connect(self.database)) as conn, transaction(conn):
            conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, platform, platform_confidence, platform_detail) "
                "VALUES ('k:unk', 'Unknown Vendor Assoc', 'unk.example', 'unk.example', 'Association', 'other_detected', 'detected', 'custom-reg-vendor.example')",
            )
            conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, platform, platform_confidence, platform_detail) "
                "VALUES ('k:sw', 'Swoogo Assoc', 'sw.example', 'sw.example', 'Association', 'other_detected', 'detected', 'Swoogo')",
            )
            scored_id = conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                "VALUES ('k:sc', 'Scored Assoc', 'sc.example', 'sc.example', 'Association')",
            ).lastrowid
            conn.execute(
                "INSERT INTO qualifications(account_id, score, signals, breakdown_json, rules_version, observed_at) "
                "VALUES (?, 50, '[]', '[]', 1, ?)",
                (scored_id, timestamp(self.now)),
            )

        html_all = admin.get("/assignment?filter=all").get_data(as_text=True)
        self.assertIn("With scoring criteria", html_all)
        self.assertIn("Without scoring criteria", html_all)
        self.assertIn("Unrecognized registrations", html_all)
        self.assertIn("Unrecognized vendor", html_all)

        html_unk = admin.get("/assignment?filter=all&scoring_filter=unrecognized_platform").get_data(as_text=True)
        self.assertIn("Unknown Vendor Assoc", html_unk)
        self.assertNotIn("Swoogo Assoc", html_unk)

        html_scored = admin.get("/assignment?filter=all&scoring_filter=scored").get_data(as_text=True)
        self.assertIn("Scored Assoc", html_scored)
        self.assertNotIn("Unknown Vendor Assoc", html_scored)

        html_unscored = admin.get("/assignment?filter=all&scoring_filter=unscored").get_data(as_text=True)
        self.assertIn("Unknown Vendor Assoc", html_unscored)
        self.assertNotIn("Scored Assoc", html_unscored)

    def test_pre_promotion_sources_summary_counts_suppressed_row(self):
        with closing(connect(self.database)) as conn, transaction(conn):
            admin_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            save_suppression_rule(conn, "domain", "blocked.example", "customer", admin_id, self.now,
                                  reason_note="Customer")
            runs = SqlSourceRuns(conn)
            conn.execute(
                "INSERT INTO ingest_sources(slug, name, adapter) VALUES ('ext-feed', 'External Feed', 'external')",
            )
            run_id = runs.stage("ext-feed", "Feed 1", "api", "ready")
            conn.execute(
                "INSERT INTO source_run_rows(run_id, row_number, payload_json, result) VALUES (?, 1, ?, 'staged')",
                (run_id, json.dumps({"name": "Blocked Org", "domain": "blocked.example"})),
            )
            conn.execute(
                "INSERT INTO source_run_rows(run_id, row_number, payload_json, result) VALUES (?, 2, ?, 'staged')",
                (run_id, json.dumps({"name": "Good Org", "domain": "good.example"})),
            )
            summary = runs.latest_source_run_summary("ext-feed")
            self.assertEqual(summary["suppressed"], 1)
            self.assertEqual(summary["awaiting"], 1)


if __name__ == "__main__":
    unittest.main()
