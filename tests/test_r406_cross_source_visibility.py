"""Focused R4-06 cross-source merge visibility, first-seen stability, filter, and migration tests."""

import json
import re
import shutil
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import crm_store
from account_facts_store import refresh_account_facts
from account_merge_store import SqlAccountMergeStore
from app import create_app
from crm_core.account_merge import plan_merge
from crm_core.ingest import evaluate_intake, evaluate_saved
from crm_store import connect, initialize
from file_upload_store import account_attributes
from ingest_store import SourceStore, account_sources
from source_run_store import initialize as initialize_sources
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import DEMO_PASSWORD, timestamp, transaction


def _cvent_event(source_id="evt-100", domain="assoc-merge.example", name="MedTech Society",
                 start_date_iso="2027-06-15"):
    return {
        "source": "cvent",
        "source_id": source_id,
        "source_url": f"https://web.cvent.com/event/{source_id}",
        "source_file": "master_cvent_events.json",
        "domain": domain,
        "shared_domain": False,
        "error": "",
        "duplicate": False,
        "reason": "",
        "details": {
            "event_name": "Annual Summit 2027",
            "organizer_company": name,
            "organizer_domain": domain,
            "client_domain": "",
            "start_date_iso": start_date_iso,
            "identity_evidence": "Organizer website corroborated.",
        },
        "raw": {
            "event_name": "Annual Summit 2027",
            "organizer_company": name,
            "organization_type": "Association",
            "start_date_iso": start_date_iso,
        },
    }


def _directory_upload_payload(run_id, row_number, guid="00000001-4000-4000-8000-000000000099",
                              domain="https://assoc-merge.example", name="MedTech Society",
                              members="1,000-4,999", category="Medical & Healthcare",
                              listing_type="National"):
    source_url = f"https://directoryofassociations.com/view.cfm?di={guid}"
    return {
        "name": name,
        "domain": domain,
        "organization_type": "Association",
        "country": "United States",
        "region": "US",
        "city": "Chicago",
        "members": members,
        "account_phone": "+1-555-0100",
        "linkedin_company_url": "",
        "platform": "",
        "source_id": guid,
        "source_url": source_url,
        "contact_name": "",
        "contact_title": "",
        "contact_email": "",
        "contact_phone": "",
        "contact_linkedin_url": "",
        "tags": [],
        "_upload_attributes": {
            "directory_category": category,
            "directory_type": listing_type,
            "member_band": members,
            "listing_url": source_url,
            "category": category,
            "type": listing_type,
        },
        "_upload_mapping": {
            "name": "name",
            "domain": "website",
            "country": "country",
            "members": "member_count",
            "account_phone": "phone",
            "source_id": "source_url",
        },
        "_upload_run_id": run_id,
        "_upload_row_number": row_number,
        "_upload_sheet_name": "",
        "_upload_source_slug": "directory",
        "_file_upload": True,
    }


class R406CrossSourceVisibilityTest(unittest.TestCase):
    def database_target(self):
        return self.directory / "r406.sqlite3"

    def setUp(self):
        base = Path(__file__).resolve().parents[1] / "instance"
        base.mkdir(parents=True, exist_ok=True)
        self.directory = base / f"r406-test-{uuid4().hex[:10]}"
        self.directory.mkdir()
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.database = self.database_target()
        self.day_one = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
        self.day_two = datetime(2026, 11, 24, 15, 30, tzinfo=timezone.utc)
        self.day_three = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.app.config["CRM_CLOCK"] = lambda: self.day_three
        with closing(connect(self.database, read_only=True)) as conn:
            self.admin_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            self.manager_id = conn.execute("SELECT id FROM users WHERE email = 'manager@example.test'").fetchone()[0]
            self.riya_id = conn.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            self.jordan_id = conn.execute("SELECT id FROM users WHERE email = 'jordan@example.test'").fetchone()[0]

    def login(self, email, landing):
        client = self.app.test_client()
        page = client.get("/login")
        csrf = re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data)[1].decode()
        res = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": csrf})
        self.assertEqual(res.status_code, 303)
        self.assertEqual(client.get(landing).status_code, 200)
        return client

    def _new_run(self, conn, slug, input_name):
        return conn.execute(
            "INSERT INTO source_runs (source_slug, input_name, trigger, state, queued_at) "
            "VALUES (?, ?, 'upload', 'complete', ?)",
            (slug, input_name, timestamp(self.day_two)),
        ).lastrowid

    def test_r111_event_workspace_reads_the_persisted_source_projection(self):
        with closing(connect(self.database)) as conn, transaction(conn):
            evaluate_saved(SourceStore(conn), "cvent", _cvent_event(), {}, promote=True)
        manager = self.login("manager@example.test", "/assignment")
        self.assertIn(b"Annual Summit 2027", manager.get("/events").data)
        self.assertNotIn(b"Annual Summit 2027", manager.get("/events?when=past").data)

    def test_account_header_sources_first_seen_stability_and_legacy_unavailable(self):
        # Day 1: Cvent event creates the account.
        with closing(connect(self.database)) as conn, transaction(conn), \
                patch("ingest_store.timestamp", return_value=timestamp(self.day_one)):
            store = SourceStore(conn)
            outcome, _ = evaluate_saved(store, "cvent", _cvent_event("evt-100"), {}, promote=True)
            self.assertEqual(outcome, "imported")
            acc_id = conn.execute("SELECT id FROM accounts WHERE domain = 'assoc-merge.example'").fetchone()[0]

        # Day 2: Directory upload merges into the SAME account.
        with closing(connect(self.database)) as conn, transaction(conn), \
                patch("ingest_store.timestamp", return_value=timestamp(self.day_two)):
            run1 = self._new_run(conn, "directory", "dir-nov.json")
            store = SourceStore(conn)
            payload1 = _directory_upload_payload(run1, 1, members="2,500-4,999")
            outcome, _ = evaluate_intake(store, "directory", payload1)
            self.assertEqual(outcome, "imported")

        # Day 3: Re-import BOTH Cvent (updated URL/title) and Directory (new run + updated band).
        # First-seen dates MUST stay pinned to Day 1 (Cvent) and Day 2 (Directory).
        with closing(connect(self.database)) as conn, transaction(conn), \
                patch("ingest_store.timestamp", return_value=timestamp(self.day_three)):
            store = SourceStore(conn)
            updated_cvent = _cvent_event("evt-100")
            updated_cvent["raw"]["event_name"] = "Annual Summit 2027 Updated"
            evaluate_saved(store, "cvent", updated_cvent, {}, promote=True)
            self.assertEqual(evaluate_saved(store, "cvent", updated_cvent, {}, promote=True)[0], "unchanged")

            run2 = self._new_run(conn, "directory", "dir-dec.json")
            payload2 = _directory_upload_payload(run2, 1, members="5,000-9,999")
            evaluate_intake(store, "directory", payload2)

            # Conflict on same (source_slug, run_id, row_number) also must not overwrite observed_at.
            store.save_file_upload(acc_id, payload1)

            # Single-source account with two runs must still have only 1 distinct source.
            run3 = self._new_run(conn, "upload", "list-a.csv")
            run4 = self._new_run(conn, "upload", "list-b.csv")
            single_acc = store.create_account("Single Upload Co", "single-upload.example", "Corporate")
            store.save_imported_record("upload", "u-1", "https://single-upload.example", single_acc, json.dumps({
                "name": "Single Upload Co", "domain": "single-upload.example", "_file_upload": True,
                "_upload_run_id": run3, "_upload_row_number": 1, "_upload_source_slug": "upload",
            }))
            store.save_file_upload(single_acc, {
                "name": "Single Upload Co", "domain": "single-upload.example", "source_id": "u-1",
                "_file_upload": True, "_upload_run_id": run3, "_upload_row_number": 1, "_upload_source_slug": "upload",
            })
            store.save_imported_record("upload", "u-2", "https://single-upload.example", single_acc, json.dumps({
                "name": "Single Upload Co", "domain": "single-upload.example", "_file_upload": True,
                "_upload_run_id": run4, "_upload_row_number": 1, "_upload_source_slug": "upload",
            }))
            store.save_file_upload(single_acc, {
                "name": "Single Upload Co", "domain": "single-upload.example", "source_id": "u-2",
                "_file_upload": True, "_upload_run_id": run4, "_upload_row_number": 1, "_upload_source_slug": "upload",
            })

            # Legacy pre-migration account with NULL first_seen_at must NOT fabricate a date.
            legacy_acc = store.create_account("Legacy Source Co", "legacy-src.example", "Association")
            conn.execute(
                "INSERT INTO source_records (source, source_id, source_url, source_file, account_id, details_json, raw_json, first_seen_at) "
                "VALUES ('cvent', 'legacy-evt', 'https://web.cvent.com/event/legacy-evt', 'old.json', ?, '{}', '{}', NULL)",
                (legacy_acc,),
            )

        with closing(connect(self.database, read_only=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM accounts WHERE domain = 'assoc-merge.example'").fetchone()[0], 1)
            by_acc = account_sources(conn, (acc_id, single_acc, legacy_acc))
            merged_sources = {item["slug"]: (item["name"], item["first_seen_at"]) for item in by_acc[acc_id]}
            self.assertEqual(len(by_acc[acc_id]), 2)
            self.assertEqual(merged_sources["cvent"], ("Cvent", timestamp(self.day_one)))
            self.assertEqual(merged_sources["directory"], ("Directory of Associations", timestamp(self.day_two)))
            self.assertEqual({item["slug"]: item["last_seen_at"] for item in by_acc[acc_id]},
                             {"cvent": timestamp(self.day_three), "directory": timestamp(self.day_three)})
            self.assertEqual(len(by_acc[single_acc]), 1)
            self.assertEqual(by_acc[single_acc][0]["slug"], "upload")
            self.assertIsNone(by_acc[legacy_acc][0]["first_seen_at"])
            self.assertIsNone(by_acc[legacy_acc][0]["last_seen_at"])
            # Latest observed_at updated on imported_source_evidence while first_seen_at stayed Day 2.
            ev = conn.execute(
                "SELECT observed_at, first_seen_at FROM imported_source_evidence WHERE source_slug = 'directory' AND account_id = ?",
                (acc_id,),
            ).fetchone()
            self.assertEqual(ev["observed_at"], timestamp(self.day_three))
            self.assertEqual(ev["first_seen_at"], timestamp(self.day_two))

        manager = self.login("manager@example.test", "/assignment")
        html_merged = manager.get(f"/accounts/{acc_id}").get_data(as_text=True)
        self.assertEqual(html_merged.count("class=\"account-source-tag\""), 2)
        self.assertIn("Cvent", html_merged)
        self.assertIn("2026-11-10", html_merged)
        self.assertIn("Directory of Associations", html_merged)
        self.assertIn("2026-11-24", html_merged)

        html_single = manager.get(f"/accounts/{single_acc}").get_data(as_text=True)
        self.assertEqual(html_single.count("class=\"account-source-tag\""), 1)
        self.assertIn("File uploads", html_single)
        self.assertIn("2026-12-18", html_single)

        html_legacy = manager.get(f"/accounts/{legacy_acc}").get_data(as_text=True)
        self.assertIn("First seen unavailable", html_legacy)
        self.assertNotIn("2026-12-18", html_legacy.split('aria-label="Account sources"')[1].split("</ul>")[0])

    def test_multi_source_filter_on_assignments_and_my_accounts_with_permissions(self):
        with closing(connect(self.database)) as conn, transaction(conn), \
                patch("ingest_store.timestamp", return_value=timestamp(self.day_one)):
            store = SourceStore(conn)
            # Account 1: Cvent + Directory (assigned to Riya) -> 2+ sources
            evaluate_saved(store, "cvent", _cvent_event("evt-r1", "multi-one.example", "Multi One Assoc"), {}, promote=True)
            multi_id = conn.execute("SELECT id FROM accounts WHERE domain = 'multi-one.example'").fetchone()[0]
            run_d = self._new_run(conn, "directory", "dir-1.json")
            evaluate_intake(store, "directory", _directory_upload_payload(
                run_d, 1, guid="00000001-4000-4000-8000-000000000011",
                domain="https://multi-one.example", name="Multi One Assoc",
            ))
            # Account 2: Cvent only, TWO events (assigned to Riya) -> MUST NOT match 2+ sources
            evaluate_saved(store, "cvent", _cvent_event("evt-r2a", "single-cvent.example", "Single Cvent Assoc"), {}, promote=True)
            single_id = conn.execute("SELECT id FROM accounts WHERE domain = 'single-cvent.example'").fetchone()[0]
            evaluate_saved(store, "cvent", _cvent_event("evt-r2b", "single-cvent.example", "Single Cvent Assoc", "2027-08-01"), {}, promote=True)
            # Account 3: Cvent + Directory (assigned to Jordan) -> peer account, hidden from Riya!
            evaluate_saved(store, "cvent", _cvent_event("evt-j1", "peer-multi.example", "Peer Multi Assoc"), {}, promote=True)
            peer_id = conn.execute("SELECT id FROM accounts WHERE domain = 'peer-multi.example'").fetchone()[0]
            run_d2 = self._new_run(conn, "directory", "dir-2.json")
            evaluate_intake(store, "directory", _directory_upload_payload(
                run_d2, 1, guid="00000001-4000-4000-8000-000000000012",
                domain="https://peer-multi.example", name="Peer Multi Assoc",
            ))
            for acc_id, owner in ((multi_id, self.riya_id), (single_id, self.riya_id), (peer_id, self.jordan_id)):
                conn.execute(
                    "INSERT INTO account_work (account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'qualified', 1, ?)",
                    (acc_id, owner, timestamp(self.day_one)),
                )

        manager = self.login("manager@example.test", "/assignment")
        mgr_multi = manager.get("/assignment?filter=all&source=multi").get_data(as_text=True)
        self.assertIn("Multi One Assoc", mgr_multi)
        self.assertIn("Peer Multi Assoc", mgr_multi)
        self.assertNotIn("Single Cvent Assoc", mgr_multi)
        # Existing individual source filter remains intact.
        mgr_cvent = manager.get("/assignment?filter=all&source=cvent").get_data(as_text=True)
        self.assertIn("Multi One Assoc", mgr_cvent)
        self.assertIn("Single Cvent Assoc", mgr_cvent)

        riya = self.login("riya@example.test", "/my-accounts")
        riya_page = riya.get("/my-accounts?filter=owned&source=multi").get_data(as_text=True)
        self.assertIn("2+ sources", riya_page)
        riya_list = riya_page.split('<ul class="workflow-list">')[1].split("</ul>\n    \n  </section>")[0]
        self.assertIn("1 account", riya_page)
        self.assertIn("Multi One Assoc", riya_list)
        self.assertNotIn("Single Cvent Assoc", riya_list)
        self.assertNotIn("Peer Multi Assoc", riya_list)
        # Compose with search and existing filter.
        riya_search = riya.get("/my-accounts?filter=owned&source=multi&search=Nonexistent").get_data(as_text=True)
        self.assertIn("No accounts match these filters.", riya_search)
        riya_all = riya.get("/my-accounts?filter=owned&source=cvent").get_data(as_text=True)
        riya_all_list = riya_all.split('<ul class="workflow-list">')[1]
        self.assertIn("Multi One Assoc", riya_all_list)
        self.assertIn("Single Cvent Assoc", riya_all_list)

    def test_directory_merge_preserves_cvent_confirmed_and_better_member_count(self):
        # Path 1: Directory upload matches an existing Cvent account (no exact members yet -> lower bound applied).
        with closing(connect(self.database)) as conn, transaction(conn), \
                patch("ingest_store.timestamp", return_value=timestamp(self.day_one)):
            store = SourceStore(conn)
            evaluate_saved(store, "cvent", _cvent_event("evt-m1", "keep-cvent.example", "Keep Cvent Assoc"), {}, promote=True)
            cvent_acc = conn.execute("SELECT id FROM accounts WHERE domain = 'keep-cvent.example'").fetchone()[0]
        with closing(connect(self.database)) as conn, transaction(conn), \
                patch("ingest_store.timestamp", return_value=timestamp(self.day_two)):
            run1 = self._new_run(conn, "directory", "dir-merge.json")
            store = SourceStore(conn)
            evaluate_intake(store, "directory", _directory_upload_payload(
                run1, 1, guid="00000001-4000-4000-8000-000000000021",
                domain="https://keep-cvent.example", name="Keep Cvent Assoc",
                members="5,000-9,999", category="Engineering",
            ))

        with closing(connect(self.database, read_only=True)) as conn:
            acc = conn.execute(
                "SELECT id, platform, platform_confidence, members FROM accounts WHERE id = ?",
                (cvent_acc,),
            ).fetchone()
            self.assertEqual((acc["platform"], acc["platform_confidence"], acc["members"]), ("cvent", "confirmed", 5000))
            attrs = {row["header"]: row["value"] for row in account_attributes(conn, cvent_acc)}
            self.assertEqual(attrs["directory_category"], "Engineering")
            self.assertEqual(attrs["member_band"], "5,000-9,999")
            # Cvent event evidence remains intact.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM source_records WHERE account_id = ? AND source = 'cvent'", (cvent_acc,)).fetchone()[0], 1)

        # Path 2: Exact member count (12,500) must NOT be overwritten by a weaker Directory lower bound (1,000-4,999).
        with closing(connect(self.database)) as conn, transaction(conn), \
                patch("ingest_store.timestamp", return_value=timestamp(self.day_one)):
            store = SourceStore(conn)
            evaluate_saved(store, "cvent", _cvent_event("evt-m2", "exact-members.example", "Exact Members Assoc"), {}, promote=True)
            winner_id = conn.execute("SELECT id FROM accounts WHERE domain = 'exact-members.example'").fetchone()[0]
            run_up = self._new_run(conn, "upload", "members.csv")
            exact_payload = {
                "name": "Exact Members Assoc", "domain": "exact-members.example", "members": "12500",
                "source_id": "exact-1", "_file_upload": True, "_upload_run_id": run_up,
                "_upload_row_number": 1, "_upload_source_slug": "upload",
            }
            store.save_imported_record("upload", "exact-1", "https://exact-members.example", winner_id, json.dumps(exact_payload))
            store.save_file_upload(winner_id, exact_payload)

            # Separate Directory-only account merged via SqlAccountMergeStore.merge().
            loser_id = store.create_account("Exact Members Assoc", "exact-members-dir.example", "Association")
            run_dir = self._new_run(conn, "directory", "dir-loser.json")
            dir_payload = _directory_upload_payload(
                run_dir, 1, guid="00000001-4000-4000-8000-000000000022",
                domain="https://exact-members-dir.example", name="Exact Members Assoc",
                members="1,000-4,999", category="Finance",
            )
            store.save_imported_record("directory", dir_payload["source_id"], dir_payload["source_url"], loser_id, json.dumps(dir_payload))
            store.save_file_upload(loser_id, dir_payload)

            merge_store = SqlAccountMergeStore(conn)
            plan = plan_merge(merge_store, [winner_id, loser_id])
            merge_store.merge(plan, actor_id=self.admin_id, observed=self.day_two)
            refresh_account_facts(conn, (winner_id,), observed=self.day_two)

        with closing(connect(self.database, read_only=True)) as conn:
            merged = conn.execute(
                "SELECT platform, platform_confidence, members FROM accounts WHERE id = ?",
                (winner_id,),
            ).fetchone()
            self.assertEqual((merged["platform"], merged["platform_confidence"], merged["members"]), ("cvent", "confirmed", 12500))
            attrs = {row["header"]: row["value"] for row in account_attributes(conn, winner_id)}
            self.assertEqual(attrs["directory_category"], "Finance")
            self.assertEqual(attrs["member_band"], "1,000-4,999")
            sources = {row["slug"] for row in account_sources(conn, (winner_id,))[winner_id]}
            self.assertEqual(sources, {"cvent", "upload", "directory"})

    def test_additive_first_seen_migration_is_idempotent_and_leaves_legacy_null(self):
        # Create a minimal pre-R4-06 schema missing first_seen_at on both tables, run migration twice.
        with closing(connect(self.database)) as conn, transaction(conn):
            is_pg = getattr(conn, "dialect", "sqlite") == "postgresql"
            if is_pg:
                conn.execute("ALTER TABLE source_records DROP COLUMN first_seen_at")
                conn.execute("ALTER TABLE imported_source_evidence DROP COLUMN first_seen_at")
                conn.execute(
                    "INSERT INTO accounts (identity_key, name, domain, organization_type) "
                    "VALUES ('pre:r406', 'Pre R406 Co', 'pre-r406.example', 'Association')",
                )
                acc_id = conn.execute("SELECT id FROM accounts WHERE identity_key = 'pre:r406'").fetchone()[0]

        if not is_pg:
            target = self.directory / "pre_r406.sqlite3"
            with closing(connect(target)) as conn, transaction(conn):
                conn.execute("""
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY, email TEXT UNIQUE, name TEXT, role TEXT,
                        password_hash TEXT, timezone TEXT, active INTEGER NOT NULL DEFAULT 1
                    )
                """)
                conn.execute("""
                    CREATE TABLE accounts (
                        id INTEGER PRIMARY KEY, identity_key TEXT NOT NULL UNIQUE,
                        name TEXT NOT NULL, domain TEXT NOT NULL, organization_type TEXT NOT NULL DEFAULT 'Unknown',
                        owner TEXT, deleted_at TEXT
                    )
                """)
                conn.execute("""
                    CREATE TABLE source_records (
                        id INTEGER PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL,
                        source_url TEXT NOT NULL, source_file TEXT NOT NULL, account_id INTEGER REFERENCES accounts(id),
                        review_reason TEXT, details_json TEXT NOT NULL, raw_json TEXT NOT NULL,
                        UNIQUE (source, source_id)
                    )
                """)
                conn.execute("""
                    CREATE TABLE ingest_sources (
                        slug TEXT PRIMARY KEY, name TEXT NOT NULL, adapter TEXT NOT NULL,
                        schedule_days INTEGER, next_run_at TEXT, key_hash TEXT
                    )
                """)
                conn.execute("INSERT INTO ingest_sources (slug, name, adapter) VALUES ('cvent', 'Cvent', 'cvent'), ('directory', 'Directory of Associations', 'directory')")
                conn.execute("""
                    CREATE TABLE imported_source_evidence (
                        id INTEGER PRIMARY KEY, source_slug TEXT NOT NULL, external_id TEXT NOT NULL,
                        account_id INTEGER NOT NULL, source_url TEXT NOT NULL, observed_at TEXT NOT NULL,
                        payload_json TEXT NOT NULL, UNIQUE (source_slug, external_id)
                    )
                """)
                conn.execute("INSERT INTO accounts (identity_key, name, domain) VALUES ('pre:1', 'Pre Mig Co', 'premig.example')")
                conn.execute(
                    "INSERT INTO source_records (source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                    "VALUES ('cvent', 'pre-evt', 'https://web.cvent.com/event/pre-evt', 'old.json', 1, '{}', '{}')",
                )
                conn.execute(
                    "INSERT INTO imported_source_evidence (source_slug, external_id, account_id, source_url, observed_at, payload_json) "
                    "VALUES ('directory', 'pre-dir', 1, 'https://directoryofassociations.com/view.cfm?di=00000001-4000-4000-8000-000000000088', '2026-10-01T00:00:00+00:00', '{}')",
                )
            initialize(target)
            initialize(target)
            with closing(connect(target)) as conn:
                initialize_sources(conn)
                initialize_sources(conn)
                self.assertIsNone(conn.execute("SELECT first_seen_at FROM source_records WHERE source_id = 'pre-evt'").fetchone()[0])
                self.assertIsNone(conn.execute("SELECT first_seen_at FROM imported_source_evidence WHERE external_id = 'pre-dir'").fetchone()[0])
            return

        # PostgreSQL verification path.
        with closing(connect(self.database)) as conn, transaction(conn):
            conn.execute(
                "INSERT INTO source_records (source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                "VALUES ('cvent', 'pre-evt', 'https://web.cvent.com/event/pre-evt', 'old.json', ?, '{}', '{}')",
                (acc_id,),
            )
            conn.execute(
                "INSERT INTO imported_source_evidence (source_slug, external_id, account_id, source_url, observed_at, payload_json) "
                "VALUES ('directory', 'pre-dir', ?, 'https://directoryofassociations.com/view.cfm?di=00000001-4000-4000-8000-000000000088', '2026-10-01T00:00:00+00:00', '{}')",
                (acc_id,),
            )
        initialize(self.database)
        initialize(self.database)
        with closing(connect(self.database)) as conn:
            initialize_sources(conn)
            initialize_sources(conn)
            self.assertIsNone(conn.execute("SELECT first_seen_at FROM source_records WHERE source_id = 'pre-evt'").fetchone()[0])
            self.assertIsNone(conn.execute("SELECT first_seen_at FROM imported_source_evidence WHERE external_id = 'pre-dir'").fetchone()[0])


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL R4-06 tests.")
class PostgresR406CrossSourceVisibilityTest(PostgresDatabase, R406CrossSourceVisibilityTest):
    pass


if __name__ == "__main__":
    unittest.main()
