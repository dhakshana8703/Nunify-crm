"""End-to-end acceptance tests (R1-07.1..R1-07.7) across SQLite and disposable PostgreSQL."""

import io
import json
import shutil
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import backfill_account_types
from account_classification_store import SqlAccountClassificationStore
from app import create_app
from crm_core.account_classification import DEFAULT_CLASSIFICATION_CONFIG, classify_account
from crm_store import connect
from ingest_store import SourceStore
from crm_core.ingest import evaluate_intake
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import DEMO_PASSWORD, transaction


OBSERVED = datetime(2026, 4, 20, 14, 0, tzinfo=timezone.utc)


class R107ClassificationTest(unittest.TestCase):
    """Verify every R1-07 requirement through Flask UI, audit log, and CLI."""

    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r107-e2e-{uuid4().hex[:10]}"
        folder.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, folder, True)
        return str(folder / "r107.sqlite3")

    def _login(self, client, email):
        self.assertEqual(client.get("/login").status_code, 200)
        with client.session_transaction() as session:
            csrf = session["csrf"]
        response = client.post(
            "/login",
            data={"email": email, "password": DEMO_PASSWORD, "csrf_token": csrf},
        )
        self.assertEqual(response.status_code, 303)
        return client

    @staticmethod
    def _csrf(client):
        with client.session_transaction() as session:
            return session["csrf"]

    def test_r107_1_core_classifier_exists_and_applies_ordered_rules(self):
        edu = classify_account({"name": "North State", "domain": "northstate.edu"}, {}, DEFAULT_CLASSIFICATION_CONFIG)
        self.assertEqual((edu["organization_type"], edu["type_rule"], edu["type_confidence"]),
                         ("University", "tld:university", "high"))

    def test_r107_3_accounts_schema_has_classification_columns(self):
        target = self.database_target()
        create_app(target, demo=True)
        with closing(connect(target, read_only=True)) as connection:
            cols = {row[1] for row in connection.execute("PRAGMA table_info(accounts)")}
        self.assertTrue({"type_rule", "type_confidence", "type_review_status", "apollo_industry"} <= cols)

    def test_r107_4_5_6_7_admin_ui_review_queue_manual_lock_cli_and_audit(self):
        target = self.database_target()
        app = create_app(target, demo=True)
        app.config.update(TESTING=True)

        with closing(connect(target)) as conn, transaction(conn):
            conn.execute("INSERT INTO ingest_sources(slug, name, adapter) VALUES ('upload_feed', 'Upload Feed', 'upload')")
            ingest = SourceStore(conn)
            evaluate_intake(ingest, "upload_feed", {"name": "Manual Agency", "domain": "manualco.com", "source_id": "m1"})
            evaluate_intake(ingest, "upload_feed", {"name": "NorthHelpers", "domain": "northhelpers.org", "source_id": "m2"})
            evaluate_intake(ingest, "upload_feed", {"name": "Custom Firm", "domain": "customagency.io", "source_id": "m3"})
            evaluate_intake(ingest, "upload_feed", {"name": "Plain Biz", "domain": "plainbiz.com", "source_id": "m4"})
            manual_id = conn.execute("SELECT id FROM accounts WHERE domain = 'manualco.com'").fetchone()["id"]
            org_id = conn.execute("SELECT id FROM accounts WHERE domain = 'northhelpers.org'").fetchone()["id"]
            custom_id = conn.execute("SELECT id FROM accounts WHERE domain = 'customagency.io'").fetchone()["id"]
            plain_id = conn.execute("SELECT id FROM accounts WHERE domain = 'plainbiz.com'").fetchone()["id"]

        admin = self._login(app.test_client(), "admin@example.test")
        manager = self._login(app.test_client(), "manager@example.test")
        sdr = self._login(app.test_client(), "riya@example.test")

        # R1-07.5 Role scoping: Manager can view /account-classification; SDR gets 403; Manager gets 403 on mutations.
        self.assertEqual(admin.get("/account-classification").status_code, 200)
        self.assertEqual(manager.get("/account-classification").status_code, 200)
        self.assertEqual(sdr.get("/account-classification").status_code, 403)
        self.assertEqual(
            manager.post("/account-classification/rerun", data={"csrf_token": self._csrf(manager)}).status_code,
            403,
        )
        self.assertEqual(
            manager.post(f"/account-classification/{org_id}/confirm", data={"csrf_token": self._csrf(manager)}).status_code,
            403,
        )

        # Manual Admin edit on manualco.com (initially Agency via keyword rule) locks type_rule='manual'
        resp = admin.post(
            f"/accounts/{manual_id}/organization-type",
            data={"csrf_token": self._csrf(admin), "previous_type": "Agency", "organization_type": "Association"},
        )
        self.assertEqual(resp.status_code, 303)

        # Admin edits known agency domains list (adds customagency.io) and runs Re-run classification
        cfg_resp = admin.post(
            "/account-classification/settings",
            data={
                "csrf_token": self._csrf(admin),
                "agency_domains": "customagency.io\nmanualco.com",
                "organizer_domains": "",
                "association_keywords": ", ".join(DEFAULT_CLASSIFICATION_CONFIG["association_keywords"]),
                "agency_keywords": ", ".join(DEFAULT_CLASSIFICATION_CONFIG["agency_keywords"]),
                "organizer_keywords": ", ".join(DEFAULT_CLASSIFICATION_CONFIG["organizer_keywords"]),
                "industry_rules": "\n".join(f"{k} = {v}" for k, v in DEFAULT_CLASSIFICATION_CONFIG["industry_rules"].items()),
            },
        )
        self.assertEqual(cfg_resp.status_code, 303)

        rerun_resp = admin.post(
            "/account-classification/rerun",
            data={"csrf_token": self._csrf(admin)},
            follow_redirects=True,
        )
        self.assertEqual(rerun_resp.status_code, 200)
        page = rerun_resp.get_data(as_text=True)
        self.assertIn("Updated 1 accounts", page)

        with closing(connect(target, read_only=True)) as conn:
            store = SqlAccountClassificationStore(conn)
            self.assertEqual((store.account(manual_id)["organization_type"], store.account(manual_id)["type_rule"]),
                             ("Association", "manual"))
            self.assertEqual((store.account(custom_id)["organization_type"], store.account(custom_id)["type_rule"]),
                             ("Agency", "domain_list:agency"))

        # Low-confidence accounts (.org and Corporate fallback) appear in review queue; Admin confirms .org from queue and Corporate on detail page
        queue_html = admin.get("/account-classification").get_data(as_text=True)
        self.assertIn("NorthHelpers", queue_html)
        self.assertIn("Plain Biz", queue_html)
        self.assertNotIn("Custom Firm", queue_html)

        self.assertEqual(
            admin.post(f"/account-classification/{org_id}/confirm", data={"csrf_token": self._csrf(admin)}).status_code,
            303,
        )
        self.assertEqual(
            admin.post(
                f"/account-classification/{plain_id}/confirm",
                data={"csrf_token": self._csrf(admin), "next": "account"},
            ).status_code,
            303,
        )
        detail_html = admin.get(f"/accounts/{plain_id}").get_data(as_text=True)
        self.assertIn("Default corporate fallback", detail_html)
        self.assertNotIn("needs review", detail_html)

        # CLI dry-run + stale-fingerprint rejection + apply when adding another unclassified account
        with closing(connect(target)) as conn, transaction(conn):
            conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, organization_type, root_domain) VALUES (?, ?, ?, 'Unknown', ?)",
                ("cli-u", "Tech University", "techuniv.edu", "techuniv.edu"),
            )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = backfill_account_types.main(["--db", target, "--dry-run"])
        self.assertEqual(rc, 0)
        dry_report = json.loads(buf.getvalue())
        self.assertEqual(dry_report["summary"]["updated"], 1)

        with patch("backfill_account_types.getpass.getpass", return_value=DEMO_PASSWORD):
            self.assertEqual(
                backfill_account_types.main([
                    "--db", target, "--apply", "--expect", "bad-fingerprint", "--admin-email", "admin@example.test"
                ]),
                1,
            )
            self.assertEqual(
                backfill_account_types.main([
                    "--db", target, "--apply", "--expect", dry_report["fingerprint"], "--admin-email", "manager@example.test"
                ]),
                1,
            )
            applied_out = io.StringIO()
            with redirect_stdout(applied_out):
                self.assertEqual(
                    backfill_account_types.main([
                        "--db", target, "--apply", "--expect", dry_report["fingerprint"], "--admin-email", "admin@example.test"
                    ]),
                    0,
                )

        with closing(connect(target, read_only=True)) as conn:
            cli_acc = conn.execute("SELECT organization_type, type_rule FROM accounts WHERE domain = 'techuniv.edu'").fetchone()
            self.assertEqual((cli_acc["organization_type"], cli_acc["type_rule"]), ("University", "tld:university"))
            actions = {row["action"] for row in conn.execute("SELECT action FROM audit_log")}
        self.assertTrue({
            "classification_settings_saved",
            "classification_backfill_run",
            "classification_confirmed",
            "organization_type_changed",
        } <= actions)

        # Admin /audit-log renders the summarized entries cleanly
        audit_html = admin.get("/audit-log").get_data(as_text=True)
        self.assertIn("Saved the account classification rules.", audit_html)
        self.assertIn("Confirmed organization type as Association.", audit_html)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresR107ClassificationTest(PostgresDatabase, R107ClassificationTest):
    pass


if __name__ == "__main__":
    unittest.main()
