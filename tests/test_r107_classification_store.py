"""Stage 2 SQLite and PostgreSQL persistence, migration, and manual-protection tests for R1-07."""

import json
import os
import shutil
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from account_classification_store import SqlAccountClassificationStore, initialize_classification
from account_store import SqlAccountProfile
from crm_core.account_classification import apply_classification_backfill, plan_classification_backfill
from crm_store import connect, initialize
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import DEMO_PASSWORD, audit, initialize as initialize_workflow, seed_demo_users, transaction


OBSERVED = datetime(2026, 4, 20, 10, 0, tzinfo=timezone.utc)


class ClassificationStoreTest(unittest.TestCase):
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r107-store-{uuid4().hex[:10]}"
        folder.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, folder, True)
        return str(folder / "store.sqlite3")

    def _open(self, target):
        initialize(target)
        conn = connect(target)
        initialize_workflow(conn)
        from growth_store import initialize as initialize_growth
        from source_run_store import initialize as initialize_sources
        initialize_sources(conn)
        initialize_growth(conn)
        seed_demo_users(conn)
        return conn

    def test_idempotent_migration_preserves_prior_manual_and_directory_rules(self):
        target = self.database_target()
        with closing(self._open(target)) as conn:
            with transaction(conn):
                admin_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()["id"]
                cur = conn.execute(
                    "INSERT INTO accounts(identity_key, name, domain, organization_type, root_domain) VALUES (?, ?, ?, ?, ?)",
                    ("dir:assoc-a", "Manual Override Association", "manualassoc.edu", "Agency", "manualassoc.edu"),
                )
                manual_id = cur.lastrowid
                audit(conn, admin_id, manual_id, "organization_type_changed",
                      {"previous": "Unknown", "type": "Agency"}, OBSERVED)

                cur = conn.execute(
                    "INSERT INTO accounts(identity_key, name, domain, organization_type, root_domain) VALUES (?, ?, ?, ?, ?)",
                    ("dir:dir-b", "Directory Member Group", "dirgroup.com", "Association", "dirgroup.com"),
                )
                dir_id = cur.lastrowid
                conn.execute("""
                    INSERT INTO source_records(source, source_id, source_url, source_file, account_id, review_reason, details_json, raw_json)
                    VALUES ('directory', 'dir-1', 'https://dir.test/1', 'dir.json', ?, NULL, '{}', '{}')
                """, (dir_id,))

                cur = conn.execute(
                    "INSERT INTO accounts(identity_key, name, domain, organization_type, root_domain) VALUES (?, ?, ?, ?, ?)",
                    ("dom:plain-c", "Acme Manufacturing", "acmemfg.com", "Unknown", "acmemfg.com"),
                )
                plain_id = cur.lastrowid

            # Run twice cleanly to verify idempotence.
            initialize_classification(conn)
            initialize_classification(conn)

            store = SqlAccountClassificationStore(conn)
            manual_acc = store.account(manual_id)
            dir_acc = store.account(dir_id)
            plain_acc = store.account(plain_id)

            self.assertEqual((manual_acc["organization_type"], manual_acc["type_rule"], manual_acc["type_confidence"],
                              manual_acc["type_review_status"]), ("Agency", "manual", "high", "confirmed"))
            self.assertEqual((dir_acc["organization_type"], dir_acc["type_rule"], dir_acc["type_confidence"],
                              dir_acc["type_review_status"]), ("Association", "source:directory", "high", "confirmed"))
            self.assertEqual((plain_acc["organization_type"], plain_acc["type_rule"]), ("Unknown", ""))

    def test_backfill_signals_manual_protection_and_confirm(self):
        target = self.database_target()
        with closing(self._open(target)) as conn:
            initialize_classification(conn)
            with transaction(conn):
                admin_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()["id"]
                sdr_id = conn.execute("SELECT id FROM users WHERE role = 'sdr' ORDER BY id LIMIT 1").fetchone()["id"]

                def add_account(key, name, domain):
                    return conn.execute(
                        "INSERT INTO accounts(identity_key, name, domain, organization_type, root_domain) VALUES (?, ?, ?, 'Unknown', ?)",
                        (key, name, domain, domain),
                    ).lastrowid

                manual_target = add_account("k1", "Midwest Trade Association", "midwest.org")
                SqlAccountProfile(conn).save_type(manual_target, admin_id, "Unknown", "Corporate", OBSERVED)

                media_with_events = add_account("k2", "Summit Media Group", "summitmedia.com")
                conn.execute("""
                    INSERT INTO source_records(source, source_id, source_url, source_file, account_id, review_reason, details_json, raw_json)
                    VALUES ('cvent', 'cv-1', 'https://cvent.test/1', 'cv.json', ?, NULL, '{"event_name":"Annual Expo"}', '{}')
                """, (media_with_events,))

                media_no_events = add_account("k3", "Quiet Media Group", "quietmedia.com")
                agency_title = add_account("k4", "Blue Ridge", "blueridge.com")
                conn.execute("""
                    INSERT INTO qualifications(account_id, score, signals, observed_at)
                    VALUES (?, 30, ?, ?)
                """, (media_no_events, json.dumps([{"label": "Other", "points": 10}]), OBSERVED.isoformat()))
                # Qualification event listing works via signals too, plus imported website_title for Blue Ridge
                conn.execute("""
                    INSERT INTO ingest_sources(slug, name, adapter) VALUES ('test_feed', 'Test Feed', 'upload')
                """)
                conn.execute("""
                    INSERT INTO imported_source_evidence(source_slug, external_id, account_id, source_url, observed_at, payload_json)
                    VALUES ('test_feed', 'ext-1', ?, 'https://blueridge.test', ?, ?)
                """, (agency_title, OBSERVED.isoformat(), json.dumps({"og:site_name": "Blue Ridge Experiential"})))

                org_fallback = add_account("k5", "Helpful Alliance Network", "helpful.org")
                org_only = add_account("k6", "Community Helpers", "communityhelpers.org")

            store = SqlAccountClassificationStore(conn)
            plan = plan_classification_backfill(store.accounts(), store.signals(), store.config())

            with self.assertRaises(PermissionError):
                with transaction(conn):
                    apply_classification_backfill(store, expected=plan["fingerprint"], actor_id=sdr_id, observed=OBSERVED)

            with self.assertRaises(ValueError):
                with transaction(conn):
                    apply_classification_backfill(store, expected="wrong-fingerprint", actor_id=admin_id, observed=OBSERVED)

            with transaction(conn):
                applied = apply_classification_backfill(store, expected=plan["fingerprint"], actor_id=admin_id, observed=OBSERVED)

            self.assertEqual(applied["summary"]["skipped_manual"], 1)
            self.assertEqual(store.account(manual_target)["organization_type"], "Corporate")
            self.assertEqual(store.account(manual_target)["type_rule"], "manual")
            self.assertEqual((store.account(media_with_events)["organization_type"],
                              store.account(media_with_events)["type_rule"]), ("Organizer", "keyword:organizer"))
            self.assertEqual((store.account(media_no_events)["organization_type"],
                              store.account(media_no_events)["type_rule"]), ("Corporate", "fallback:corporate"))
            self.assertEqual((store.account(agency_title)["organization_type"],
                              store.account(agency_title)["type_rule"]), ("Agency", "keyword:agency"))
            self.assertEqual((store.account(org_fallback)["organization_type"],
                              store.account(org_fallback)["type_rule"]), ("Association", "keyword:association"))
            self.assertEqual((store.account(org_only)["organization_type"],
                              store.account(org_only)["type_rule"],
                              store.account(org_only)["type_review_status"]), ("Association", "org_tld:association", "pending"))

            # Confirm low-confidence .org and verify re-run preserves confirmed status
            with transaction(conn):
                confirmed = store.confirm_classification(org_only, admin_id, OBSERVED)
            self.assertEqual(confirmed["type_review_status"], "confirmed")
            rerun = plan_classification_backfill(store.accounts(), store.signals(), store.config())
            self.assertEqual(rerun["summary"]["updated"], 0, rerun["changes"])
            self.assertEqual(store.pending_review()[0]["id"], media_no_events)

            audit_actions = [row["action"] for row in conn.execute("SELECT action FROM audit_events ORDER BY id")]
            self.assertIn("classification_backfill_run", audit_actions)
            self.assertIn("classification_confirmed", audit_actions)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresClassificationStoreTest(PostgresDatabase, ClassificationStoreTest):
    pass


if __name__ == "__main__":
    unittest.main()
