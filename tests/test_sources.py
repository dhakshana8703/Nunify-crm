import io
import json
import re
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from openpyxl import Workbook

import source_ops
from app import create_app
from crm_store import connect, import_snapshot
from import_demo import ACCOUNTS, load_cvent_records
from source_fixtures import write_cvent_fixture
from source_ops import _new_run, work_one
from workflow_store import DEMO_PASSWORD
from test_postgres_pilot import PostgresDatabase, TEST_URL


class SourcesTest(unittest.TestCase):
    def setUp(self):
        instance = Path(__file__).resolve().parents[1] / "instance"
        self.directory = instance / f"source-test-{uuid4().hex}"
        self.directory.mkdir(parents=True)
        self.addCleanup(self._clean_files)
        self.database = self.directory / "sources.sqlite3"
        import_snapshot(self.database, ACCOUNTS, [])
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.admin = self.app.test_client()
        self._login(self.admin, "admin")
        self.assertEqual(self.admin.get("/sources").status_code, 200)

    def _clean_files(self):
        for path in self.directory.iterdir():
            path.unlink()
        self.directory.rmdir()

    def _token(self, client):
        with client.session_transaction() as session:
            return session["csrf"]

    def _login(self, client, actor):
        self.assertEqual(client.get("/login").status_code, 200)
        response = client.post("/login", data={
            "email": f"{actor}@example.test", "password": DEMO_PASSWORD, "csrf_token": self._token(client),
        })
        self.assertEqual(response.status_code, 303)
        if actor == "admin":
            self.assertEqual(response.location, "/sources")

    def _post(self, url, **data):
        return self.admin.post(url, data={"csrf_token": self._token(self.admin), **data})

    def _run(self, **provider_paths):
        with closing(connect(self.database)) as connection:
            return work_one(connection, **provider_paths)

    def _preview(self, name, payload):
        response = self._post("/sources/upload", source_file=(payload, name))
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.location.startswith("/sources/runs/"))
        return response.location

    def _configure_upload(self, run_path):
        run_id = int(run_path.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            config = source_ops.file_upload_config(connection, run_id)
        data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
        response = self._post(run_path + "/mapping", **data)
        self.assertEqual(response.status_code, 303)

    def test_legacy_saved_run_never_promotes_demo_records(self):
        write_cvent_fixture(self.directory)
        selected_event = load_cvent_records(self.directory)[0]
        with closing(connect(self.database)) as connection, connection:
            run_id = _new_run(connection, "cvent", "Legacy saved run", "manual", rows=[(1, selected_event)])
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_records").fetchone()[0], 0)
            run = connection.execute("SELECT state, error FROM source_runs WHERE id = ?", (run_id,)).fetchone()
            self.assertEqual(run["state"], "failed")
            self.assertIn("Start a new preview", run["error"])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_run_rows WHERE run_id = ?", (run_id,)).fetchone()[0], 1)

    def test_csv_and_xlsx_share_staging_and_keep_source_identity(self):
        payload = io.BytesIO(b"source_id,name,domain,contact_name,contact_email\n"
                             b"aarp-1,AARP,aarp.org,Test Planner,planner@example.test\n"
                             b"chapter,AARP Local Chapter,aarp.org,,\n"
                             b"blocked,Cvent staff,staff.cventevents.com,,\n"
                             b"new,Test Association,test-association.example,,\n")
        source_path = self._preview("saved-organizations.csv", payload)
        self._configure_upload(source_path)
        preview = self.admin.get(source_path)
        self.assertIn(b"Matches an existing account.", preview.data)
        self.assertIn(b"The domain is shared", preview.data)
        self.assertIn(b"Domain is on the suppression list.", preview.data)
        self.assertEqual(self._post(source_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), 1)
        self.assertIn(b"2 imported", self.admin.get(source_path).data)
        self.assertIn(b"1 suppressed", self.admin.get(source_path).data)
        with closing(connect(self.database)) as connection, connection:
            aarp = connection.execute("SELECT id FROM accounts WHERE identity_key = 'aarp'").fetchone()[0]
            rep_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            connection.execute("UPDATE people SET unlocked = 1 WHERE email = 'planner@example.test'")
            connection.execute("UPDATE accounts SET owner = 'Configured owner' WHERE id = ?", (aarp,))
        self.assertEqual(self._post(f"/assignment/{aarp}", owner_id=rep_id, revision=0).status_code, 303)
        rep = self.app.test_client()
        self._login(rep, "riya")
        self.assertEqual(rep.get(f"/accounts/{aarp}").status_code, 200)
        note = rep.post(f"/accounts/{aarp}/activities", data={
            "csrf_token": self._token(rep), "action_key": "rep-note-source-replay", "revision": 1,
            "channel": "call", "outcome": "no_answer", "note": "Keep this rep-entered activity",
        })
        self.assertEqual(note.status_code, 303)

        write_cvent_fixture(self.directory)
        saved_event = load_cvent_records(self.directory)[0]
        self.assertEqual(import_snapshot(self.database, ACCOUNTS, [saved_event])["changed_records"], 1)
        self.assertEqual(import_snapshot(self.database, ACCOUNTS, [saved_event])["changed_records"], 0)

        book = Workbook()
        sheet = book.active
        sheet.append(["Source ID", "Name", "Domain", "Contact Name", "Contact Email"])
        sheet.append(["aarp-1", "AARP National", "https://www.aarp.org", "Source planner update", "planner@example.test"])
        workbook = io.BytesIO()
        book.save(workbook)
        workbook.seek(0)
        xlsx_path = self._preview("saved-organizations.xlsx", workbook)
        self._configure_upload(xlsx_path)
        self.assertEqual(self._post(xlsx_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), 2)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM accounts").fetchone()[0], 3)
            account = connection.execute("SELECT owner FROM accounts WHERE id = ?", (aarp,)).fetchone()
            self.assertEqual(account["owner"], "Configured owner")
            workflow = connection.execute("SELECT owner_id, stage FROM account_work WHERE account_id = ?", (aarp,)).fetchone()
            self.assertEqual(tuple(workflow), (rep_id, "working"))
            activity = connection.execute("SELECT actor_id, note FROM activities WHERE account_id = ?", (aarp,)).fetchone()
            self.assertEqual(tuple(activity), (rep_id, "Keep this rep-entered activity"))
            person = connection.execute("SELECT name, unlocked FROM people WHERE email = 'planner@example.test'").fetchone()
            self.assertEqual(tuple(person), ("Test Planner", 1))
            original = connection.execute("""
                SELECT account_id, json_extract(payload_json, '$.name') FROM imported_source_evidence WHERE external_id = 'aarp-1'
            """).fetchone()
            self.assertEqual(tuple(original), (aarp, "AARP National"))

    def test_csv_contact_checks_mixed_case_active_suppression(self):
        with closing(connect(self.database)) as connection, connection:
            rule_id = connection.execute("""
                INSERT INTO suppression (kind, value, reason, reason_note, created_at)
                VALUES ('email', 'Planner@EXAMPLE.TEST', 'manual', 'Existing restriction', '2026-11-20T00:00:00+00:00')
            """).lastrowid

        def upload(source_id):
            path = self._preview("contacts.csv", io.BytesIO((
                "source_id,name,domain,contact_name,contact_email\n"
                f"{source_id},AARP,aarp.org,Test Planner,planner@example.test\n"
            ).encode()))
            self._configure_upload(path)
            return path

        blocked_path = upload("blocked-contact")
        self.assertIn(b"The contact matches an outreach restriction.", self.admin.get(blocked_path).data)
        self.assertEqual(self._post(blocked_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), 1)
        with closing(connect(self.database)) as connection:
            self.assertIsNone(connection.execute("SELECT id FROM people WHERE email = 'planner@example.test'").fetchone())

        self.assertEqual(self._post(f"/suppression/{rule_id}/remove").status_code, 303)
        active_path = upload("available-contact")
        self.assertEqual(self._post(active_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), 2)
        with closing(connect(self.database)) as connection:
            self.assertIsNotNone(connection.execute("SELECT id FROM people WHERE email = 'planner@example.test'").fetchone())

    def test_external_key_scope_overlap_retry_and_revocation(self):
        manager = self.app.test_client()
        self._login(manager, "manager")
        self.assertEqual(manager.get("/sources").status_code, 403)
        issued = self._post("/sources/keys", name="Partner", slug="partner-events")
        self.assertEqual(issued.status_code, 200)
        key = re.search(rb"<code>([a-zA-Z0-9_-]{43})</code>", issued.data).group(1).decode()
        api = self.app.test_client()
        headers = {"Authorization": f"Bearer {key}"}
        route = "/api/sources/partner-events/ingest"
        submission = {"idempotency_key": "partner-first", "records": [
            {"source_id": "partner-1", "name": "AARP", "domain": "aarp.org"},
        ]}
        self.assertEqual(api.post(route, json=submission).status_code, 401)
        self.assertEqual(api.post("/api/sources/cvent/ingest", json=submission, headers=headers).status_code, 401)
        accepted = api.post(route, json=submission, headers=headers)
        self.assertEqual(accepted.status_code, 202)
        replay = api.post(route, json=submission, headers=headers)
        self.assertEqual((replay.status_code, replay.json["run_id"]), (200, accepted.json["run_id"]))
        self.assertEqual(api.post(route, json=dict(submission, idempotency_key="partner-next"), headers=headers).status_code, 409)
        self.assertEqual(api.post(route, json=dict(submission, records=[{}]), headers=headers).status_code, 409)
        self.assertEqual(self._run(), accepted.json["run_id"])
        self.assertEqual(self._post("/sources/partner-events/keys/revoke").status_code, 303)
        self.assertEqual(api.post(route, json=submission, headers=headers).status_code, 401)

    def test_workbook_with_doctype_cannot_enter_staging(self):
        payload = io.BytesIO()
        with ZipFile(payload, mode="w") as zipped:
            zipped.writestr("_rels/.rels", '<!DOCTYPE Relationships><Relationships/>')
        payload.seek(0)
        response = self._post("/sources/upload", source_file=(payload, "invalid.xlsx"))
        self.assertEqual((response.status_code, response.location), (303, "/sources"))
        self.assertIn(b"cannot contain a document type declaration", self.admin.get("/sources").data)
        self.assertIsNone(self._run())

    def test_r401_upload_offers_source_selection_and_column_mapping(self):
        sources = self.admin.get("/sources")
        self.assertIn(b"source_slug", sources.data)
        self.assertIn(b"Create a new file-upload source", sources.data)

        run_path = self._preview("mapping.csv", io.BytesIO(
            b"Organization Name,Website,Contact First Name,Contact Last Name,Email,Other Field\n"
            b"R4 Mapping Example,r4-mapping.example,Casey,Rowan,casey@example.test,Keep me\n"
        ))
        detail = self.admin.get(run_path)
        self.assertIn(b"Map columns", detail.data)
        self.assertIn(b"Save a reusable source template", detail.data)
        self.assertIn(b"Keep extra account columns", detail.data)

    def test_r401_mapping_transforms_all_account_and_optional_person_fields(self):
        from crm_core.file_uploads import FIELD_LABELS, map_row, validate_mapping

        mapping = {field: f"Column {field}" for field, _label in FIELD_LABELS}
        headers = list(mapping.values()) + ["Unmapped Evidence"]
        values = {header: field for field, header in mapping.items()}
        values.update({
            "Column name": "Mapped Association", "Column domain": "mapped-association.example",
            "Column organization_type": "Association", "Column country": "India",
            "Column region": "India", "Column city": "Pune", "Column members": "1200",
            "Column account_phone": "020-555-0100", "Column linkedin_company_url": "https://linkedin.example/company",
            "Column platform": "cvent", "Column tags": "r4-test", "Column source_id": "mapped-001",
            "Column person_first_name": "Casey", "Column person_last_name": "Rowan",
            "Column person_full_name": "",
            "Column person_title": "Director", "Column person_email": "casey@mapped-association.example",
            "Column person_phone": "001-555-0100", "Column person_linkedin_url": "https://linkedin.example/in/casey",
            "Unmapped Evidence": "Keep this value",
        })
        checked = validate_mapping(headers, mapping)
        payload = map_row(values, checked, {}, ["Unmapped Evidence"], run_id=9, row_number=2,
                          source_slug="mapping-test", content_sha256="synthetic", sheet_name="Roster")
        self.assertEqual(payload["name"], "Mapped Association")
        self.assertEqual(payload["organization_type"], "Association")
        self.assertEqual(payload["country"], "India")
        self.assertEqual(payload["city"], "Pune")
        self.assertEqual(payload["account_phone"], "020-555-0100")
        self.assertEqual(payload["linkedin_company_url"], "https://linkedin.example/company")
        self.assertEqual(payload["contact_name"], "Casey Rowan")
        self.assertEqual(payload["contact_email"], "casey@mapped-association.example")
        self.assertEqual(payload["contact_phone"], "001-555-0100")
        self.assertEqual(payload["contact_linkedin_url"], "https://linkedin.example/in/casey")
        self.assertEqual(payload["_upload_attributes"], {"Unmapped Evidence": "Keep this value"})


    def test_r401_name_only_and_domain_only_need_safe_corroboration(self):
        from ingest_store import SourceStore

        with closing(connect(self.database)) as connection, connection:
            store = SourceStore(connection)
            account_id = store.create_account("Corroborated Association", "corroborated-r401.example", "Association")
            self.assertIsNotNone(account_id)
            store.save_record("directory", {
                "source_id": "r401-corroborated", "source_url": "https://directory.example/r401-corroborated",
                "source_file": "fixture.json", "raw": {"name": "Corroborated Association"},
            }, account_id, {"identity_evidence": "synthetic fixture"})
            before_accounts = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]

        path = self._preview("partial-identities.csv", io.BytesIO(
            b"Organization Name,Website,Organization ID\n"
            b"Corroborated Association,,known-name-only\n"
            b"Uncorroborated Name Only,,unknown-name-only\n"
            b",corroborated-r401.example,known-domain-only\n"
            b",unlisted-r401.example,unknown-domain-only\n"
            b",,missing-identity\n"
            b"Malformed Domain,not a domain.example,malformed-domain\n"
        ))
        with closing(connect(self.database)) as connection:
            config = source_ops.file_upload_config(connection, int(path.rsplit("/", 1)[-1]))
        self.assertEqual(config["mapping"]["name"], "Organization Name")
        self.assertEqual(config["mapping"]["domain"], "Website")
        self.assertEqual(self._post(path + "/mapping", mapping_name="Organization Name",
                                    mapping_domain="Website", mapping_source_id="Organization ID").status_code, 303)
        self.assertEqual(self._post(path + "/preview").status_code, 303)
        run_id = int(path.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            config = connection.execute("SELECT preview_counts_json, selected_count FROM file_upload_runs WHERE run_id = ?",
                                        (run_id,)).fetchone()
            self.assertEqual(json.loads(config["preview_counts_json"]), {
                "merge": 2, "review": 2, "invalid": 2, "filtered": 0,
            })
            self.assertEqual(config["selected_count"], 6)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], before_accounts)
            rows = connection.execute("SELECT row_number, preview_category FROM raw_records WHERE run_id = ? ORDER BY row_number",
                                      (run_id,)).fetchall()
            self.assertEqual([(row["row_number"], row["preview_category"]) for row in rows], [
                (2, "merge"), (3, "review"), (4, "merge"), (5, "review"), (6, "invalid"), (7, "invalid"),
            ])


    def test_r401_multisheet_workbook_requires_explicit_sheet_selection(self):
        book = Workbook()
        book.active.title = "Read me"
        book.active.append(["Instructions"])
        book.active.append(["Choose the roster sheet."])
        roster = book.create_sheet("Roster")
        roster.append(["Organization Name", "Website"])
        roster.append(["R4 Worksheet Example", "worksheet-example.test"])
        payload = io.BytesIO()
        book.save(payload)
        workbook_bytes = payload.getvalue()
        payload.seek(0)
        response = self._post("/sources/upload", source_file=(payload, "multi-sheet.xlsx"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Choose a worksheet", response.data)
        self.assertIn(b"Roster", response.data)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], 0)
        selected = self._post("/sources/upload", source_file=(io.BytesIO(workbook_bytes), "multi-sheet.xlsx"),
                              sheet_name="Roster")
        self.assertEqual(selected.status_code, 303)
        run_id = int(selected.location.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            row = connection.execute("SELECT sheet_name, data_json FROM raw_records WHERE run_id = ?", (run_id,)).fetchone()
            self.assertEqual(row["sheet_name"], "Roster")
            self.assertIn("R4 Worksheet Example", row["data_json"])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_records WHERE run_id = ?", (run_id,)).fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_run_rows WHERE run_id = ?", (run_id,)).fetchone()[0], 0)

    def test_r401_staging_mapping_filter_promotion_provenance_and_replay(self):
        import csv

        csv_buffer = io.StringIO(newline="")
        writer = csv.writer(csv_buffer)
        writer.writerows([
            ["Organization Name", "Website", "Type", "Members", "Region", "Platform", "Tags", "First Name", "Last Name", "Title", "Email", "Phone", "LinkedIn URL", "Intake Reference"],
            ["Alpha Guild", "alpha-r401.example", "Association", "1500", "US", "cvent", "alpha-tag", "Casey", "Rowan", "Director", "casey@alpha-r401.example", "001-555-0100", "https://linkedin.example/casey", "alpha-ref"],
            ["Alpha Guild", "alpha-r401.example", "Association", "1600", "", "", "", "", "", "", "", "", "", "duplicate-ref"],
            ["Beta Guild", "beta-r401.example", "", "1500", "", "", "", "", "", "", "", "", "", "beta-ref"],
            ["Blocked Guild", "blocked-r401.example", "Association", "1800", "", "", "", "", "", "", "", "", "", "blocked-ref"],
            ["AARP", "aarp.org", "Association", "1800", "", "", "", "Saved", "Planner", "", "existing-verified@example.test", "", "", "aarp-ref"],
            ["Malformed Guild", "has spaces.example", "Association", "1800", "", "", "", "", "", "", "", "", "", "bad-domain-ref"],
            ["", "", "Association", "1800", "", "", "", "", "", "", "", "", "", "=SUM(1,1)"],
            ["Freshly Blocked Guild", "fresh-blocked-r401.example", "Association", "1800", "", "", "", "", "", "", "", "", "", "fresh-blocked-ref"],
        ])
        csv_bytes = csv_buffer.getvalue().encode("utf-8")
        with closing(connect(self.database)) as connection, connection:
            aarp_id = connection.execute("SELECT id FROM accounts WHERE identity_key = 'aarp'").fetchone()[0]
            riya_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            connection.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'engaged', 17, '2026-12-16T00:00:00+00:00')
                ON CONFLICT(account_id) DO UPDATE SET owner_id = excluded.owner_id, stage = excluded.stage,
                    revision = excluded.revision, assigned_at = excluded.assigned_at
            """, (aarp_id, riya_id))
            aarp_before = tuple(connection.execute("SELECT name, domain, organization_type FROM accounts WHERE id = ?",
                                                   (aarp_id,)).fetchone())
            work_before = tuple(connection.execute("SELECT account_id, owner_id, stage, revision, assigned_at FROM account_work WHERE account_id = ?",
                                                   (aarp_id,)).fetchone())
            connection.execute("""
                INSERT INTO people(account_id, name, email, origin, email_verified)
                VALUES (?, 'Saved Planner', 'existing-verified@example.test', 'apollo', 1)
            """, (aarp_id,))
            connection.execute("""
                INSERT INTO suppression(kind, value, reason, reason_note, created_at)
                VALUES ('domain', 'blocked-r401.example', 'manual', 'Synthetic test block', '2026-12-16T00:00:00+00:00')
            """)
            before_accounts = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            before_people = connection.execute("SELECT COUNT(*) FROM people").fetchone()[0]

        staged = self._post("/sources/upload", source_slug="__new__", source_name="R4-01 Roster",
                            source_file=(io.BytesIO(csv_bytes), "roster.csv"))
        self.assertEqual(staged.status_code, 303)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            config = connection.execute("SELECT * FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone()
            run_source = connection.execute("SELECT source_slug FROM source_runs WHERE id = ?", (run_id,)).fetchone()
            source_slug = run_source["source_slug"]
            source = connection.execute("SELECT adapter FROM ingest_sources WHERE slug = ?", (source_slug,)).fetchone()
            self.assertEqual(source["adapter"], "upload")
            self.assertEqual(config["uploader_id"], connection.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0])
            self.assertEqual(config["staged_count"], 8)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_records WHERE run_id = ?", (run_id,)).fetchone()[0], 8)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_run_rows WHERE run_id = ?", (run_id,)).fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], before_accounts)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people").fetchone()[0], before_people)
        page = self.admin.get(run_path)
        self.assertIn(b"Save a reusable source template", page.data)
        self.assertIn(b"save_template", page.data)

        mapping = {
            "mapping_name": "Organization Name", "mapping_domain": "Website",
            "mapping_organization_type": "Type", "mapping_members": "Members",
            "mapping_region": "Region", "mapping_platform": "Platform", "mapping_tags": "Tags",
            "mapping_person_first_name": "First Name", "mapping_person_last_name": "Last Name",
            "mapping_person_title": "Title", "mapping_person_email": "Email",
            "mapping_person_phone": "Phone", "mapping_person_linkedin_url": "LinkedIn URL",
            "default_organization_type": "Corporate", "default_platform": "unknown",
            "default_region": "India", "default_tags": "r4-demo",
            "keep_columns": ["Intake Reference"], "save_template": "yes", "template_name": "Roster layout",
        }
        saved = self._post(run_path + "/mapping", **mapping)
        self.assertEqual(saved.status_code, 303)
        filtered = self._post(run_path + "/preview", filter_1_column="Members", filter_1_operator="gte",
                              filter_1_value="1000", filter_2_column="Type", filter_2_operator="in",
                              filter_2_values="Association")
        self.assertEqual(filtered.status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], before_accounts)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people").fetchone()[0], before_people)
            config = connection.execute("SELECT * FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone()
            self.assertEqual(json.loads(config["preview_counts_json"])["duplicate"], 1)
            self.assertEqual(json.loads(config["preview_counts_json"])["suppressed"], 1)
            self.assertEqual(json.loads(config["preview_counts_json"])["invalid"], 2)
            self.assertEqual(config["selected_count"], 7)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_upload_templates WHERE source_slug = ?", (source_slug,)).fetchone()[0], 1)
        with closing(connect(self.database)) as connection, connection:
            from file_upload_store import register_source
            other_source_slug = register_source(connection, "Independent upload source")
            connection.execute("""
                INSERT INTO suppression(kind, value, reason, reason_note, created_at)
                VALUES ('domain', 'fresh-blocked-r401.example', 'manual', 'Added after preview',
                        '2026-12-16T00:00:00+00:00')
            """)
        from file_upload_store import templates
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(templates(connection, other_source_slug), [])

        queued = self._post(run_path + "/queue")
        self.assertEqual(queued.status_code, 303)
        self.assertEqual(self._post(run_path + "/queue").status_code, 409)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], before_accounts)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people").fetchone()[0], before_people)
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database)) as connection:
            alpha = connection.execute("SELECT id, organization_type FROM accounts WHERE domain = 'alpha-r401.example'").fetchone()
            self.assertIsNotNone(alpha)
            self.assertEqual(alpha["organization_type"], "Association")
            beta = connection.execute("SELECT id FROM accounts WHERE domain = 'beta-r401.example'").fetchone()
            self.assertIsNone(beta)
            beta_row = connection.execute("SELECT status, preview_category FROM raw_records WHERE run_id = ? AND row_number = 4",
                                          (run_id,)).fetchone()
            self.assertEqual(tuple(beta_row), ("filtered", "new"))
            self.assertIsNone(connection.execute("SELECT id FROM accounts WHERE domain = 'blocked-r401.example'").fetchone())
            self.assertIsNone(connection.execute("SELECT id FROM accounts WHERE domain = 'fresh-blocked-r401.example'").fetchone())
            contact = connection.execute("""
                SELECT origin, email_verified, phone, linkedin_url FROM people
                WHERE account_id = ? AND email = 'casey@alpha-r401.example'
            """, (alpha["id"],)).fetchone()
            self.assertEqual(tuple(contact), ("upload", 0, "001-555-0100", "https://linkedin.example/casey"))
            verified = connection.execute("""
                SELECT name, origin, email_verified FROM people WHERE account_id = ? AND email = 'existing-verified@example.test'
            """, (aarp_id,)).fetchone()
            self.assertEqual(tuple(verified), ("Saved Planner", "apollo", 1))
            self.assertEqual(tuple(connection.execute("SELECT name, domain, organization_type FROM accounts WHERE id = ?",
                                                      (aarp_id,)).fetchone()), aarp_before)
            self.assertEqual(tuple(connection.execute("SELECT account_id, owner_id, stage, revision, assigned_at FROM account_work WHERE account_id = ?",
                                                      (aarp_id,)).fetchone()), work_before)
            provenance = connection.execute("""
                SELECT source_slug, run_id, row_number FROM account_sources WHERE account_id = ? AND run_id = ?
            """, (alpha["id"], run_id)).fetchone()
            self.assertEqual((provenance["run_id"], provenance["row_number"]), (run_id, 2))
            attributes = {row["header"]: json.loads(row["value_json"]) for row in connection.execute(
                "SELECT header, value_json FROM account_attributes WHERE account_id = ? AND run_id = ?", (alpha["id"], run_id))}
            self.assertEqual(attributes["Intake Reference"], "alpha-ref")
            self.assertEqual(attributes["Members"], "1500")
            self.assertEqual(attributes["Region"], "US")
            self.assertEqual(attributes["Platform"], "cvent")
            self.assertEqual(attributes["Tags"], ["alpha-tag"])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_run_rows WHERE run_id = ?", (run_id,)).fetchone()[0], 0)
            audit_page = self.admin.get("/audit-log?action=source_upload_staged")
            self.assertEqual(audit_page.status_code, 200)
            self.assertIn(b"Staged a file upload for review", audit_page.data)
            self.assertIn(source_slug.encode(), audit_page.data)
            self.assertIn(str(run_id).encode(), audit_page.data)

        self._post(run_path + "/preview")
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT state FROM source_runs WHERE id = ?", (run_id,)).fetchone()[0], "partial")
            beta = connection.execute("SELECT id, organization_type FROM accounts WHERE domain = 'beta-r401.example'").fetchone()
            self.assertEqual(beta["organization_type"], "Corporate")
            beta_attributes = {row["header"]: json.loads(row["value_json"]) for row in connection.execute(
                "SELECT header, value_json FROM account_attributes WHERE account_id = ? AND run_id = ?",
                (beta["id"], run_id))}
            self.assertEqual(beta_attributes["Region"], "India")
            self.assertEqual(beta_attributes["Platform"], "unknown")
            self.assertEqual(beta_attributes["Tags"], ["r4-demo"])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people WHERE email = 'casey@alpha-r401.example'").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts WHERE domain = 'alpha-r401.example'").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM account_sources WHERE account_id = ? AND run_id = ?", (alpha["id"], run_id)).fetchone()[0], 1)
            error_csv = self.admin.get(run_path + "/errors.csv")
            self.assertEqual(error_csv.status_code, 200)
            self.assertIn(b"row_number,status,reason", error_csv.data)
            self.assertIn(b"duplicate", error_csv.data)
            self.assertIn(b"suppressed", error_csv.data)
            self.assertIn(b"'=SUM(1,1)", error_csv.data)
            audits = connection.execute("SELECT action, details FROM audit_events WHERE action LIKE 'source_upload_%'").fetchall()
            self.assertGreaterEqual(len(audits), 5)
            self.assertTrue(all("run_id" in row["details"] for row in audits))

        replay = self._post("/sources/upload", source_slug=source_slug,
                            source_file=(io.BytesIO(csv_bytes), "roster-renamed.csv"))
        self.assertEqual(replay.status_code, 303)
        replay_id = int(replay.location.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            replay_config = source_ops.file_upload_config(connection, replay_id)
        self.assertEqual(replay_config["mapping"]["name"], "Organization Name")
        self.assertTrue(replay_config["duplicate_run_id"])
        self._configure_upload(replay.location)
        self.assertIn(b"same contents as", self.admin.get(replay.location).data)
        warning = self._post(replay.location + "/queue")
        self.assertEqual(warning.status_code, 303, warning.get_data(as_text=True))
        self.assertEqual(self.admin.get(replay.location).status_code, 200)
        allow = self._post(replay.location + "/queue", allow_duplicate_file="yes")
        self.assertEqual(allow.status_code, 303)
        self.assertEqual(self._run(), replay_id)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts WHERE domain IN ('alpha-r401.example','beta-r401.example')").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people WHERE email = 'casey@alpha-r401.example'").fetchone()[0], 1)

    def test_r401_manager_cannot_upload_or_change_run(self):
        run_path = self._preview("role-check.csv", io.BytesIO(b"Name,Website\nRole Check,role-check.example\n"))
        manager = self.app.test_client()
        self._login(manager, "manager")
        self.assertEqual(manager.get("/assignment").status_code, 200)
        csrf = self._token(manager)
        paths = (
            ("/sources/upload", {"source_file": (io.BytesIO(b"Name,Website\nBlocked,blocked.example\n"), "blocked.csv")}),
            (run_path + "/mapping", {}),
            (run_path + "/preview", {}),
            (run_path + "/queue", {}),
        )
        for path, values in paths:
            response = manager.post(path, data={"csrf_token": csrf, **values})
            self.assertEqual(response.status_code, 403, path)
        self.assertEqual(manager.get(run_path + "/errors.csv").status_code, 403)

    def test_r401_filtered_invalid_rows_keep_their_reason_in_error_export(self):
        import csv

        run_path = self._preview("filtered-invalid.csv", io.BytesIO(
            b"Organization Name,Website,Members\n"
            b"Included Guild,included-filter-r401.example,1500\n"
            b",,100\n"
            b"Malformed Guild,not a domain,100\n"
        ))
        self._configure_upload(run_path)
        self.assertEqual(self._post(run_path + "/preview", filter_1_column="Members",
                                    filter_1_operator="gte", filter_1_value="1000").status_code, 303)
        run_id = int(run_path.rsplit("/", 1)[-1])
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)

        with closing(connect(self.database, read_only=True)) as connection:
            rows = connection.execute("""
                SELECT row_number, status, preview_category, detail FROM raw_records
                WHERE run_id = ? ORDER BY row_number
            """, (run_id,)).fetchall()
            self.assertEqual([(row["status"], row["preview_category"]) for row in rows], [
                ("imported", "new"), ("invalid", "invalid"), ("invalid", "invalid"),
            ])

        response = self.admin.get(run_path + "/errors.csv")
        self.assertEqual(response.status_code, 200)
        report = list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))
        invalid_rows = [row for row in report if row["status"] == "invalid"]
        self.assertEqual([row["row_number"] for row in invalid_rows], ["3", "4"])
        self.assertIn("name or a website/domain", invalid_rows[0]["reason"])
        self.assertIn("malformed", invalid_rows[1]["reason"])

    def test_r401_xlsx_preserves_displayed_zero_padded_identifiers(self):
        book = Workbook()
        sheet = book.active
        sheet.append(["Organization Name", "Website", "Phone"])
        sheet.append(["Zero Format Guild", "zero-format.example", 12345])
        sheet["C2"].number_format = "00000000"
        payload = io.BytesIO()
        book.save(payload)
        payload.seek(0)
        path = self._preview("zero-format.xlsx", payload)
        run_id = int(path.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            row = connection.execute("SELECT data_json FROM raw_records WHERE run_id = ?", (run_id,)).fetchone()
            self.assertEqual(json.loads(row["data_json"])["Phone"], "00012345")

    def test_r401_xls_selects_sheet_and_preserves_displayed_values(self):
        try:
            import xlrd  # noqa: F401 - .xls is an explicit runtime dependency.
        except ImportError:
            self.skipTest("Install the configured xlrd runtime dependency to verify .xls parsing.")
        invalid = self._post("/sources/upload", source_file=(io.BytesIO(b"not an Excel workbook"), "invalid.xls"))
        self.assertEqual(invalid.status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], 0)
        fixture = Path(__file__).resolve().parents[1] / "docs" / "fixtures" / "r4-01-workbook.xls"
        contents = fixture.read_bytes()
        chooser = self._post("/sources/upload", source_slug="__new__", source_name="Legacy Workbook",
                             source_file=(io.BytesIO(contents), fixture.name))
        self.assertEqual(chooser.status_code, 200)
        self.assertIn(b"Member Roster", chooser.data)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], 0)
        staged = self._post("/sources/upload", source_slug="__new__", source_name="Legacy Workbook",
                            sheet_name="Member Roster", source_file=(io.BytesIO(contents), fixture.name))
        self.assertEqual(staged.status_code, 303)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            raw = connection.execute("SELECT row_number, sheet_name, data_json FROM raw_records WHERE run_id = ? ORDER BY row_number",
                                     (run_id,)).fetchall()
            self.assertEqual([row["row_number"] for row in raw], [2, 3])
            self.assertTrue(all(row["sheet_name"] == "Member Roster" for row in raw))
            self.assertEqual(json.loads(raw[0]["data_json"])["Organization Phone"], "00012345")
        self._configure_upload(run_path)
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database)) as connection:
            account = connection.execute("SELECT id FROM accounts WHERE domain = 'legacy-harbor.r401.example'").fetchone()
            self.assertIsNotNone(account)
            attributes = {row["header"]: json.loads(row["value_json"]) for row in connection.execute(
                "SELECT header, value_json FROM account_attributes WHERE account_id = ? AND run_id = ?",
                (account["id"], run_id))}
            self.assertEqual(attributes["Organization Phone"], "00012345")

    def test_r401_schema_rehearsal_is_additive_and_idempotent(self):
        from file_upload_store import initialize as initialize_file_upload

        with closing(connect(self.database)) as connection, connection:
            account_id = connection.execute("SELECT id FROM accounts WHERE identity_key = 'aarp'").fetchone()[0]
            actor_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            ae_id = connection.execute("SELECT id FROM users WHERE email = 'ae@example.test'").fetchone()[0]
            person_id = connection.execute("""
                INSERT INTO people(account_id, name, email, origin, email_verified)
                VALUES (?, 'Migration Contact', 'migration-contact@example.test', 'apollo', 1)
            """, (account_id,)).lastrowid
            connection.execute("INSERT INTO account_work(account_id, owner_id, stage, revision) VALUES (?, ?, 'working', 7)",
                               (account_id, actor_id))
            connection.execute("""
                INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note, occurred_at)
                VALUES (?, ?, ?, 'call', 'connected', 'outbound', 'synthetic migration evidence', '2026-12-16T00:00:00+00:00')
            """, (account_id, person_id, actor_id))
            connection.execute("""
                INSERT INTO tasks(account_id, person_id, owner_id, title, due_on, created_by)
                VALUES (?, ?, ?, 'Synthetic migration follow-up', '2026-12-17', ?)
            """, (account_id, person_id, actor_id, actor_id))
            connection.execute("""
                INSERT INTO handoffs(account_id, person_id, ae_id, requested_by, outcome, context, next_step, payload,
                                     idempotency_key, created_at)
                VALUES (?, ?, ?, ?, 'meeting_booked', 'synthetic migration test', 'prepare demo', '{}',
                        'r401-migration-rehearsal', '2026-12-16T00:00:00+00:00')
            """, (account_id, person_id, ae_id, actor_id))
            connection.execute("""
                INSERT INTO suppression(kind, value, reason, reason_note, created_at)
                VALUES ('domain', 'migration-block.example', 'manual', 'synthetic migration test',
                        '2026-12-16T00:00:00+00:00')
            """)
            connection.execute("""
                UPDATE hubspot_settings SET credential = 'synthetic-ciphertext', account_id = 'test-account'
                WHERE singleton = 1
            """)
            connection.execute("INSERT INTO hubspot_ae_mappings(user_id, owner_id, region) VALUES (?, 'synthetic-owner', 'India')",
                               (ae_id,))
            from credit_ledger_store import OPENING_ADJUSTMENT
            connection.execute("""
                INSERT INTO credit_ledger(action, credits, on_day, at, source, reference)
                VALUES (?, 1, '2026-12-16', '2026-12-16T00:00:00+00:00', 'adjustment', 'r401-migration-fixture')
            """, (OPENING_ADJUSTMENT,))
            # Simulate the pre-R4 schema only inside this disposable test database.
            upload_tables = ("source_upload_templates", "account_attributes", "account_sources", "raw_records",
                             "file_upload_runs")
            for table in upload_tables:
                connection.execute(f"DROP TABLE IF EXISTS {table}")

            def table_names():
                if getattr(connection, "dialect", "sqlite") == "postgresql":
                    rows = connection.execute("""
                        SELECT table_name FROM information_schema.tables
                        WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'
                    """).fetchall()
                    return {row["table_name"] for row in rows}
                rows = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall()
                return {row["name"] for row in rows}

            def table_snapshot(names):
                snapshots = {}
                for table_name in sorted(names):
                    quoted = '"' + table_name.replace('"', '""') + '"'
                    rows = [tuple(row) for row in connection.execute(f"SELECT * FROM {quoted}")]
                    snapshots[table_name] = sorted(rows, key=repr)
                return snapshots

            preserved_tables = table_names()
            before = table_snapshot(preserved_tables)
            initialize_file_upload(connection)
            after_first = table_snapshot(preserved_tables)
            initialize_file_upload(connection)
            after_second = table_snapshot(preserved_tables)
            self.assertEqual(after_first, before)
            self.assertEqual(after_second, before)
            self.assertEqual(table_names() - preserved_tables, set(upload_tables))

    def test_r401_csv_accepts_exactly_fifty_thousand_nonblank_rows(self):
        payload = io.BytesIO()
        payload.write(b"Organization Name,Website\n")
        for number in range(50_000):
            payload.write(f"R4 Boundary {number},r4-boundary-{number}.example\n".encode("ascii"))
        payload.seek(0)
        response = self._post("/sources/upload", source_file=(payload, "fifty-thousand.csv"))
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response.location.startswith("/sources/runs/"), response.location)
        with closing(connect(self.database, read_only=True)) as connection:
            run_id = int(response.location.rsplit("/", 1)[-1])
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM raw_records WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 50_000)
            run_count = connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0]
        too_many = io.BytesIO(b"Organization Name,Website\n" + b"Boundary Guild,boundary.r401.example\n" * 50_001)
        rejected = self._post("/sources/upload", source_file=(too_many, "fifty-thousand-and-one.csv"))
        self.assertEqual(rejected.status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], run_count)

    @staticmethod
    def _biff8_xls(headers, rows, sheet_name="Roster"):
        import struct

        def rec(rec_id, payload=b""):
            return struct.pack("<HH", rec_id, len(payload)) + payload

        def bstr(value):
            raw = value.encode("latin1")
            return struct.pack("<HB", len(raw), 0) + raw

        bs_raw = sheet_name.encode("latin1")
        bs_name = struct.pack("<BB", len(bs_raw), 0) + bs_raw
        pre_bs = (rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0005, 0, 1996, 0, 6))
                  + rec(0x0042, struct.pack("<H", 1200))
                  + rec(0x00E0, b"\x00" * 20))
        eof = rec(0x000A)
        sheet_offset = len(pre_bs) + (4 + 6 + len(bs_name)) + len(eof)
        globals_bytes = pre_bs + rec(0x0085, struct.pack("<IBB", sheet_offset, 0, 0) + bs_name) + eof

        total_rows = 1 + len(rows)
        parts = [
            rec(0x0809, struct.pack("<HHHHII", 0x0600, 0x0010, 0, 1996, 0, 6)),
            rec(0x0200, struct.pack("<IIHHH", 0, total_rows, 0, len(headers), 0)),
        ]
        for c_idx, val in enumerate(headers):
            parts.append(rec(0x0204, struct.pack("<HHH", 0, c_idx, 0) + bstr(val)))
        for r_idx, row in enumerate(rows, 1):
            for c_idx, val in enumerate(row):
                parts.append(rec(0x0204, struct.pack("<HHH", r_idx, c_idx, 0) + bstr(val)))
        parts.append(eof)
        wb_stream = globals_bytes + b"".join(parts)
        stream_len = len(wb_stream)

        wb_sects = (stream_len + 511) // 512
        wb_padded = wb_stream.ljust(wb_sects * 512, b"\x00")
        n_fat = 1
        while (1 + wb_sects + n_fat) > n_fat * 128:
            n_fat += 1
        fat = [0xFFFFFFFE] + [s + 1 for s in range(1, wb_sects)] + [0xFFFFFFFE] + [0xFFFFFFFD] * n_fat
        fat.extend([0xFFFFFFFF] * (n_fat * 128 - len(fat)))
        fat_bytes = struct.pack(f"<{len(fat)}I", *fat)

        def dir_entry(name, obj_type, child=-1, start_sect=0xFFFFFFFE, size=0):
            u_name = (name.encode("utf-16le") + b"\x00\x00") if name else b""
            return (u_name.ljust(64, b"\x00") + struct.pack("<HBB", len(u_name), obj_type, 1)
                    + struct.pack("<iii", -1, -1, child) + b"\x00" * 36
                    + struct.pack("<IIi", start_sect, size, 0))

        dir_sector = (dir_entry("Root Entry", 5, child=1)
                      + dir_entry("Workbook", 2, start_sect=1, size=stream_len)
                      + dir_entry("", 0) * 2)
        difat = [1 + wb_sects + i for i in range(n_fat)] + [0xFFFFFFFF] * (109 - n_fat)
        header = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 16
                  + struct.pack("<HHHHH", 0x003E, 0x0003, 0xFFFE, 9, 6) + b"\x00" * 6
                  + struct.pack("<IIIIIIIII", 0, n_fat, 0, 0, 4096, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0)
                  + struct.pack("<109I", *difat))
        return header + dir_sector + wb_padded + fat_bytes

    def test_r401_xlsx_and_xls_accept_fifty_thousand_and_reject_fifty_thousand_one_rows(self):
        try:
            import xlrd  # noqa: F401
        except ImportError:
            self.skipTest("Install the configured xlrd runtime dependency to verify .xls parsing.")

        def xlsx_bytes(count):
            book = Workbook(write_only=True)
            sheet = book.create_sheet("Roster")
            sheet.append(["Organization Name", "Website"])
            for number in range(count):
                sheet.append([f"XLSX Guild {number}", f"xlsx-b-{number}.example"])
            buf = io.BytesIO()
            book.save(buf)
            buf.seek(0)
            return buf

        xlsx_ok = self._post("/sources/upload", source_file=(xlsx_bytes(50_000), "fifty-thousand.xlsx"))
        self.assertEqual(xlsx_ok.status_code, 303)
        self.assertTrue(xlsx_ok.location.startswith("/sources/runs/"), xlsx_ok.location)
        xlsx_run = int(xlsx_ok.location.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM raw_records WHERE run_id = ?", (xlsx_run,),
            ).fetchone()[0], 50_000)
            before_reject = connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0]

        xlsx_bad = self._post("/sources/upload", source_file=(xlsx_bytes(50_001), "fifty-thousand-and-one.xlsx"))
        self.assertEqual(xlsx_bad.status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], before_reject)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0], 50_000)

        headers = ["Organization Name", "Website"]
        xls_50k = self._biff8_xls(headers, [(f"XLS Guild {n}", f"xls-b-{n}.example") for n in range(50_000)])
        xls_ok = self._post("/sources/upload", source_file=(io.BytesIO(xls_50k), "fifty-thousand.xls"))
        self.assertEqual(xls_ok.status_code, 303)
        self.assertTrue(xls_ok.location.startswith("/sources/runs/"), xls_ok.location)
        xls_run = int(xls_ok.location.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM raw_records WHERE run_id = ?", (xls_run,),
            ).fetchone()[0], 50_000)
            before_xls_reject = connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0]

        xls_50001 = self._biff8_xls(headers, [(f"XLS Guild {n}", f"xls-b-{n}.example") for n in range(50_001)])
        xls_bad = self._post("/sources/upload", source_file=(io.BytesIO(xls_50001), "fifty-thousand-and-one.xls"))
        self.assertEqual(xls_bad.status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], before_xls_reject)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0], 100_000)

    def test_r401_suggestions_blank_rows_quotes_unicode_and_invalid_files(self):
        import csv
        from crm_core.file_uploads import suggest_mapping

        self.assertEqual(suggest_mapping(["Company", "URL"])["domain"], "URL")
        self.assertEqual(suggest_mapping(["Account Name", "Domain"])["domain"], "Domain")

        unsupported = self._post("/sources/upload", source_file=(io.BytesIO(b"Name,Website\nA,a.example\n"), "notes.txt"))
        self.assertEqual(unsupported.status_code, 303)
        corrupt_xlsx = self._post("/sources/upload", source_file=(io.BytesIO(b"not a zip file"), "corrupt.xlsx"))
        self.assertEqual(corrupt_xlsx.status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], 0)
            before_people = connection.execute("SELECT COUNT(*) FROM people").fetchone()[0]

        csv_buffer = io.StringIO(newline="")
        writer = csv.writer(csv_buffer)
        writer.writerow(["Organization Name", "URL", "City"])
        writer.writerow(['Café "Event", Org', "cafe-r401.example", "Line 1\nLine 2"])
        writer.writerow(["", "", ""])
        writer.writerow(["Münchner Verein", "muenchner-r401.example", "München"])
        writer.writerow(["   ", None, ""])
        writer.writerow(["Org Only Three", "org-only-3.example", "Pune"])
        path = self._preview("blank-rows-unicode.csv", io.BytesIO(csv_buffer.getvalue().encode("utf-8")))
        run_id = int(path.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            rows = connection.execute(
                "SELECT row_number, data_json FROM raw_records WHERE run_id = ? ORDER BY row_number", (run_id,),
            ).fetchall()
            self.assertEqual([row["row_number"] for row in rows], [2, 4, 6])
            self.assertEqual(json.loads(rows[0]["data_json"])["Organization Name"], 'Café "Event", Org')
            self.assertEqual(json.loads(rows[1]["data_json"])["City"], "München")
        self._configure_upload(path)
        self.assertEqual(self._post(path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people").fetchone()[0], before_people)
            account = connection.execute(
                "SELECT id, name FROM accounts WHERE domain = 'cafe-r401.example'",
            ).fetchone()
            self.assertEqual(account["name"], 'Café "Event", Org')

    def test_r401_hubspot_suppression_url_variants_and_post_preview_merge(self):
        from datetime import datetime, timezone
        from account_merge_store import SqlAccountMergeStore
        from crm_core.account_merge import apply_merge, plan_merge
        from ingest_store import SourceStore

        with closing(connect(self.database)) as connection, connection:
            store = SourceStore(connection)
            oxford_id = store.create_account("Oxford Research Guild", "oxford-r401.co.uk", "Association")
            survivor_id = store.create_account("Merge Target Association", "merge-survivor-r401.example", "Association")
            duplicate_id = store.create_account("Merge Target Association", "merge-target-r401.example", "Association")
            self.assertIsNotNone(survivor_id)
            self.assertIsNotNone(duplicate_id)
            connection.execute("""
                INSERT INTO people(account_id, name, email, origin, email_verified)
                VALUES (?, 'Original Verified', 'existing-verified@oxford-r401.co.uk', 'apollo', 1)
            """, (oxford_id,))
            connection.execute("""
                INSERT INTO suppression(kind, value, reason, source, reason_note, created_at)
                VALUES ('domain', 'hubspot-deal-r401.example', 'open_deal', 'hubspot', 'Open deal in HubSpot',
                        '2026-12-16T00:00:00+00:00')
            """)

        path = self._preview("variants-and-merge.csv", io.BytesIO(
            b"Name,Website,Notes,Contact Name,Contact Email\n"
            b"AARP,https://events.aarp.org/summit?utm=1,aarp.org,,\n"
            b"Oxford Research Guild,http://www.oxford-r401.co.uk/events,oxford-r401.co.uk,Different Name,existing-verified@oxford-r401.co.uk\n"
            b"HubSpot Deal Org,hubspot-deal-r401.example,not a domain,,\n"
            b"Merge Target Association,merge-target-r401.example,merge-target-r401.example,,\n"
        ))
        run_id = int(path.rsplit("/", 1)[-1])
        # First map Website to the wrong column (Notes) to verify preview recalculation on remapping.
        self.assertEqual(self._post(path + "/mapping", mapping_name="Name", mapping_domain="Notes").status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            wrong_preview = source_ops.file_upload_config(connection, run_id)["preview_counts"]
        self.assertEqual(wrong_preview.get("invalid", 0), 1)
        self.assertEqual(self._post(
            path + "/mapping", mapping_name="Name", mapping_domain="Website",
            mapping_person_full_name="Contact Name", mapping_person_email="Contact Email",
        ).status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            recalculated = source_ops.file_upload_config(connection, run_id)["preview_counts"]
        self.assertEqual(recalculated.get("invalid", 0), 0)
        self.assertEqual(recalculated.get("suppressed", 0), 1)

        # Merge duplicate_id into survivor_id after preview but before confirmation.
        with closing(connect(self.database)) as connection, connection:
            admin_id = connection.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            merge_store = SqlAccountMergeStore(connection)
            plan = plan_merge(merge_store, [survivor_id, duplicate_id], observed=datetime.now(timezone.utc))
            winner_id = apply_merge(merge_store, plan, actor_id=admin_id, observed=datetime.now(timezone.utc))
            self.assertEqual(winner_id, min(survivor_id, duplicate_id))

        self.assertEqual(self._post(path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database, read_only=True)) as connection:
            rule = connection.execute(
                "SELECT reason, source, removed_at FROM suppression WHERE value = 'hubspot-deal-r401.example'",
            ).fetchone()
            self.assertEqual(tuple(rule), ("open_deal", "hubspot", None))
            self.assertIsNone(connection.execute(
                "SELECT id FROM accounts WHERE domain = 'hubspot-deal-r401.example'",
            ).fetchone())
            verified = connection.execute("""
                SELECT name, origin, email_verified FROM people
                WHERE account_id = ? AND email = 'existing-verified@oxford-r401.co.uk'
            """, (oxford_id,)).fetchall()
            self.assertEqual(len(verified), 1)
            self.assertEqual(tuple(verified[0]), ("Original Verified", "apollo", 1))
            merged_source = connection.execute(
                "SELECT account_id FROM account_sources WHERE run_id = ? AND row_number = 5", (run_id,),
            ).fetchone()
            self.assertEqual(merged_source["account_id"], winner_id)

    def test_r401_batch_recovery_filtered_consistency_and_duplicate_run_scope(self):
        import csv
        from crm_core.ingest import evaluate_intake as real_evaluate_intake

        first_bytes = (
            b"Organization Name,Website,Members\n"
            b"Batch One A,batch1a-r401.example,1500\n"
            b"Batch One B,batch1b-r401.example,1500\n"
            b"Batch Two A,batch2a-r401.example,1500\n"
            b"Filtered Row,filtered-r401.example,200\n"
        )
        run_path = self._preview("batch-recovery.csv", io.BytesIO(first_bytes))
        run_id = int(run_path.rsplit("/", 1)[-1])
        self._configure_upload(run_path)
        self.assertEqual(self._post(run_path + "/preview", filter_1_column="Members",
                                    filter_1_operator="gte", filter_1_value="1000").status_code, 303)
        preview_page = self.admin.get(run_path + "?result=filtered")
        self.assertIn(b"Filtered", preview_page.data)
        self.assertIn(b"Does not match the current promotion filters.", preview_page.data)
        self.assertIn(b"Avery Admin", preview_page.data)
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)

        def fail_third(repository, source, payload, *, preview=False):
            if payload.get("domain") == "batch2a-r401.example":
                raise RuntimeError("Simulated mid-batch upload worker failure")
            return real_evaluate_intake(repository, source, payload, preview=preview)

        with patch("source_ops.SAVED_EXPORT_BATCH_SIZE", 2), patch("crm_core.source_worker.evaluate_intake", fail_third):
            self.assertEqual(self._run(), run_id)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT last_row FROM file_upload_runs WHERE run_id = ?",
                                                (run_id,)).fetchone()[0], 3)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM accounts WHERE domain IN ('batch1a-r401.example','batch1b-r401.example','batch2a-r401.example')",
            ).fetchone()[0], 2)
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        with patch("source_ops.SAVED_EXPORT_BATCH_SIZE", 2):
            self.assertEqual(self._run(), run_id)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM accounts WHERE domain IN ('batch1a-r401.example','batch1b-r401.example','batch2a-r401.example')",
            ).fetchone()[0], 3)
            self.assertIsNone(connection.execute("SELECT id FROM accounts WHERE domain = 'filtered-r401.example'").fetchone())
        post_page = self.admin.get(run_path + "?result=filtered")
        self.assertIn(b"Filtered", post_page.data)
        self.assertNotIn(b"New", post_page.data.split(b"data-source-run-records", 1)[1].split(b"</section>", 1)[0])
        error_report = list(csv.DictReader(io.StringIO(self.admin.get(run_path + "/errors.csv").get_data(as_text=True))))
        self.assertEqual([(row["row_number"], row["status"]) for row in error_report], [("5", "filtered")])

        # Retrying a completed run and revisiting run #1 after uploading a duplicate run #2 stays safe.
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)
        replay_path = self._preview("batch-recovery-copy.csv", io.BytesIO(first_bytes))
        self.assertNotIn(b"same contents as", self.admin.get(run_path).data)
        self.assertIn(b"same contents as", self.admin.get(replay_path).data)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM accounts WHERE domain IN ('batch1a-r401.example','batch1b-r401.example','batch2a-r401.example')",
            ).fetchone()[0], 3)

    def test_worker_failure_is_visible_and_retry_reuses_run(self):
        queued = self._post("/sources/cvent/queue")
        self.assertEqual(queued.status_code, 303)
        status_path = queued.location + "/status"
        page = self.admin.get(queued.location)
        self.assertIn(f'data-source-run-status="{status_path}"'.encode(), page.data)
        status = self.admin.get(status_path)
        self.assertEqual(status.json, {"state": "queued", "attempts": 0})
        self.assertTrue(status.cache_control.no_store)
        for actor in ("manager", "riya"):
            client = self.app.test_client()
            self._login(client, actor)
            self.assertEqual(client.get(status_path).status_code, 403)

        self.assertEqual(self._post("/sources/cvent/queue").location, queued.location)
        self.assertEqual(self._run(cvent_dir=self.directory), 1)
        failure = self.admin.get(queued.location)
        self.assertIn(b"Retry run", failure.data)
        self.assertIn(b"FileNotFoundError", failure.data)
        self.assertNotIn(b"data-source-run-status", failure.data)
        self.assertEqual(self.admin.get(status_path).json, {"state": "failed", "attempts": 1})
        self.assertEqual(self._post(queued.location + "/queue").status_code, 303)
        saved_export = write_cvent_fixture(self.directory)
        self.assertEqual(self._run(cvent_dir=self.directory), 1)
        recovered = self.admin.get(queued.location)
        self.assertIn(b"Promote eligible events", recovered.data)
        self.assertIn(b"2 worker attempts", recovered.data)
        self.assertNotIn(b"data-source-run-status", recovered.data)
        self.assertEqual(self.admin.get(status_path).json, {"state": "ready", "attempts": 2})
        with closing(connect(self.database)) as connection:
            expected = json.loads(saved_export.read_text(encoding="utf-8"))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_run_rows WHERE run_id = 1").fetchone()[0], len(expected))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_records").fetchone()[0], 0)

    def test_full_directory_preview_and_promotion_hold_ambiguous_and_low_fit_listings(self):
        manager = self.app.test_client()
        self._login(manager, "manager")
        self.assertEqual(manager.get("/assignment").status_code, 200)
        denied = manager.post("/sources/directory/queue", data={"csrf_token": self._token(manager)})
        self.assertEqual(denied.status_code, 403)

        def listing(index, name, website, members):
            return {
                "name": name, "type": "National", "category": "Business", "member_count": members,
                "website": website, "contact": "Private Example", "email": "private@example.test",
                "source_url": f"https://directoryofassociations.com/view/?di=10000000-0000-4000-8000-{index:012d}",
            }

        data = [
            listing(1, "Example Business Association", "https://business.example", "5,000"),
            listing(2, "Low Membership Association", "https://small.example", "20"),
            listing(3, "Sharing an Organization Domain", "https://shared.example", "2,000"),
            listing(4, "Local Chapter", "https://shared.example/chapter", "2,000"),
            listing(5, "Blocked Association", "https://staff.cventevents.com", "9,000"),
        ]
        snapshot = self.directory / "all_associations.json"
        snapshot.write_text(json.dumps(data), encoding="utf-8")
        policy_saved = self._post(
            "/sources/directory/policy",
            types="International, National, State",
            min_members="2000",
            include="professional, trade, medical, medicine, healthcare, industry, industrial, business, technology, finance, financial, legal, engineering, education",
            exclude="club, clubs, alumni, fraternity, sorority, ymca, ywca, local, hobby, religion, religious, support group, support groups",
        )
        self.assertEqual(policy_saved.status_code, 303)
        queued = self._post("/sources/directory/queue")
        self.assertEqual(queued.status_code, 303)
        self.assertEqual(self._post("/sources/directory/queue").location, queued.location)
        evaluate = source_ops.evaluate_saved

        def interrupted(repository, source, row, policy, *, promote=False):
            if row["source_id"] == "10000000-0000-4000-8000-000000000003":
                raise RuntimeError("Simulated worker interruption")
            return evaluate(repository, source, row, policy, promote=promote)

        with patch("source_ops.SAVED_EXPORT_BATCH_SIZE", 2), patch("source_ops.evaluate_saved", interrupted):
            self.assertEqual(self._run(directory_dir=self.directory), 1)
        self.assertIn(b"Retry run", self.admin.get(queued.location).data)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT last_row FROM saved_export_runs").fetchone()[0], 2)
        self.assertEqual(self._post(queued.location + "/queue").status_code, 303)
        self.assertEqual(self._run(directory_dir=self.directory / "missing"), 1)
        preview = self.admin.get(queued.location)
        self.assertEqual(preview.status_code, 200)
        self.assertIn(b"1 eligible to promote", preview.data)
        self.assertIn(b"Promote eligible listings", preview.data)
        self.assertNotIn(b"private@example.test", preview.data)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_run_rows").fetchone()[0], 5)
            policy = connection.execute("""
                SELECT policy_json FROM source_promotion_policies WHERE source_slug = 'directory'
            """).fetchone()[0]
            self.assertEqual(json.loads(policy)["min_members"], 2000)

        self.assertEqual(self._post(queued.location + "/queue").status_code, 303)
        self.assertEqual(self._run(directory_dir=self.directory / "missing"), 1)
        finished = self.admin.get(queued.location + "?result=imported&search=Example+Business")
        self.assertIn(b"1 imported", finished.data)
        self.assertIn(b"Example Business Association", finished.data)
        self.assertNotIn(b"Low Membership Association", finished.data)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], 3)
            record = connection.execute("SELECT * FROM source_records WHERE source = 'directory'").fetchone()
            self.assertEqual(record["source_id"], "10000000-0000-4000-8000-000000000001")
            self.assertEqual(json.loads(record["raw_json"])["member_count"], "5,000")
            self.assertNotIn("private@example.test", record["raw_json"])
            if getattr(connection, "dialect", "sqlite") == "postgresql":
                orphaned = connection.execute("""
                    SELECT COUNT(*) FROM source_records AS source_record
                    LEFT JOIN accounts ON accounts.id = source_record.account_id
                    WHERE source_record.source = 'directory'
                      AND source_record.account_id IS NOT NULL
                      AND accounts.id IS NULL
                """).fetchone()[0]
                self.assertEqual(orphaned, 0)
            else:
                self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_expired_lease_is_recoverable_and_schedule_is_editable(self):
        now = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)
        (self.directory / "all_associations.json").write_text(json.dumps([{
            "name": "Scheduled Association", "type": "National", "category": "Business",
            "member_count": "2500", "website": "https://scheduled.example",
            "source_url": "https://directoryofassociations.com/view/?di=10000000-0000-4000-8000-000000000001",
        }]), encoding="utf-8")
        with patch("source_ops.utcnow", return_value=now):
            self.assertEqual(self._post("/sources/directory/schedule", schedule_days="3").status_code, 303)
            queued = self._post("/sources/cvent/queue")
        with closing(connect(self.database)) as connection, connection:
            connection.execute("""
                UPDATE source_runs SET state = 'running', attempts = 1, lease_until = ? WHERE id = 1
            """, ((now + timedelta(days=1)).isoformat(),))
        with patch("source_ops.utcnow", return_value=now + timedelta(days=3)):
            self.assertEqual(self._run(directory_dir=self.directory), 2)
            self.assertIsNone(self._run(directory_dir=self.directory))
        self.assertIn(b"Worker stopped before finishing", self.admin.get(queued.location).data)
        with closing(connect(self.database)) as connection:
            scheduled = connection.execute("SELECT trigger, state FROM source_runs WHERE id = 2").fetchone()
            self.assertEqual(tuple(scheduled), ("scheduled", "ready"))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_run_rows WHERE run_id = 2").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_records").fetchone()[0], 0)
        self.assertEqual(self._post("/sources/directory/schedule", schedule_days="0").status_code, 303)
        with patch("source_ops.utcnow", return_value=now + timedelta(days=6)):
            self.assertIsNone(self._run())

    def test_r401_contact_without_email_or_linkedin_replays_without_duplicates(self):
        first_csv = (
            b"Organization Name,Website,Contact Name,Contact Title,Contact Phone,City\n"
            b"Replay Guild,replay-guild.example,Priya Nair,Events Director,,Pune\n"
            b"Replay Guild,replay-guild.example,  priya   nair ,Events Director,,Mumbai\n"
        )
        run1 = self._preview("contacts-no-id.csv", io.BytesIO(first_csv))
        run1_id = int(run1.rsplit("/", 1)[-1])
        self._post(
            run1 + "/mapping",
            mapping_name="Organization Name", mapping_domain="Website",
            mapping_person_full_name="Contact Name", mapping_person_title="Contact Title",
            mapping_person_phone="Contact Phone", keep_columns=["City"],
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run1 + "/queue").status_code, 303)
        self.assertEqual(self._run(), run1_id)
        with closing(connect(self.database, read_only=True)) as connection:
            account_id = connection.execute(
                "SELECT id FROM accounts WHERE domain = 'replay-guild.example'",
            ).fetchone()["id"]
            people = connection.execute(
                "SELECT name, title, email, phone, linkedin_url FROM people WHERE account_id = ? AND deleted_at IS NULL ORDER BY id",
                (account_id,),
            ).fetchall()
            self.assertEqual(len(people), 1)
            self.assertEqual(tuple(people[0]), ("Priya Nair", "Events Director", "", "", ""))

        run2 = self._preview("contacts-no-id-replay.csv", io.BytesIO(first_csv))
        run2_id = int(run2.rsplit("/", 1)[-1])
        self._post(
            run2 + "/mapping",
            mapping_name="Organization Name", mapping_domain="Website",
            mapping_person_full_name="Contact Name", mapping_person_title="Contact Title",
            mapping_person_phone="Contact Phone", keep_columns=["City"],
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run2 + "/queue", allow_duplicate_file="yes").status_code, 303)
        self.assertEqual(self._run(), run2_id)
        with closing(connect(self.database, read_only=True)) as connection:
            results = [r[0] for r in connection.execute(
                "SELECT result FROM raw_records WHERE run_id = ? ORDER BY row_number", (run2_id,),
            ).fetchall()]
            self.assertEqual(results, ["unchanged", "review"])
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM people WHERE account_id = ? AND deleted_at IS NULL", (account_id,),
            ).fetchone()[0], 1)

        third_csv = (
            b"Organization Name,Website,Contact Name,Contact Title,Contact Phone,City\n"
            b"Replay Guild,replay-guild.example,Priya Nair,Events Director,+91-98111-00001,Delhi\n"
        )
        run3 = self._preview("contacts-no-id-phone.csv", io.BytesIO(third_csv))
        run3_id = int(run3.rsplit("/", 1)[-1])
        self._post(
            run3 + "/mapping",
            mapping_name="Organization Name", mapping_domain="Website",
            mapping_person_full_name="Contact Name", mapping_person_title="Contact Title",
            mapping_person_phone="Contact Phone", keep_columns=["City"],
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run3 + "/queue").status_code, 303)
        self.assertEqual(self._run(), run3_id)
        with closing(connect(self.database, read_only=True)) as connection:
            people = connection.execute(
                "SELECT name, title, phone FROM people WHERE account_id = ? AND deleted_at IS NULL ORDER BY id",
                (account_id,),
            ).fetchall()
            self.assertEqual(len(people), 1)
            self.assertEqual(tuple(people[0]), ("Priya Nair", "Events Director", "+91-98111-00001"))

        fourth_csv = (
            b"Organization Name,Website,Contact Name,Contact Title,Contact Phone,Contact LinkedIn\n"
            b"Replay Guild,replay-guild.example,Priya Nair,Events Director,+91-99999-88888,\n"
        )
        run4 = self._preview("contacts-distinct-phone.csv", io.BytesIO(fourth_csv))
        run4_id = int(run4.rsplit("/", 1)[-1])
        self._post(
            run4 + "/mapping",
            mapping_name="Organization Name", mapping_domain="Website",
            mapping_person_full_name="Contact Name", mapping_person_title="Contact Title",
            mapping_person_phone="Contact Phone", mapping_person_linkedin_url="Contact LinkedIn",
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run4 + "/queue").status_code, 303)
        self.assertEqual(self._run(), run4_id)

        fifth_csv = (
            b"Organization Name,Website,Contact Name,Contact Title,Contact Phone,Contact LinkedIn\n"
            b"Replay Guild,replay-guild.example,Rohan Das,,,https://www.linkedin.com/in/Rohan-Das/\n"
        )
        run5 = self._preview("contacts-linkedin-1.csv", io.BytesIO(fifth_csv))
        run5_id = int(run5.rsplit("/", 1)[-1])
        self._post(
            run5 + "/mapping",
            mapping_name="Organization Name", mapping_domain="Website",
            mapping_person_full_name="Contact Name", mapping_person_title="Contact Title",
            mapping_person_phone="Contact Phone", mapping_person_linkedin_url="Contact LinkedIn",
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run5 + "/queue").status_code, 303)
        self.assertEqual(self._run(), run5_id)

        sixth_csv = (
            b"Organization Name,Website,Contact Name,Contact Title,Contact Phone,Contact LinkedIn\n"
            b"Replay Guild,replay-guild.example,rohan das,,,http://linkedin.com/in/rohan-das\n"
        )
        run6 = self._preview("contacts-linkedin-2.csv", io.BytesIO(sixth_csv))
        run6_id = int(run6.rsplit("/", 1)[-1])
        self._post(
            run6 + "/mapping",
            mapping_name="Organization Name", mapping_domain="Website",
            mapping_person_full_name="Contact Name", mapping_person_title="Contact Title",
            mapping_person_phone="Contact Phone", mapping_person_linkedin_url="Contact LinkedIn",
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run6 + "/queue").status_code, 303)
        self.assertEqual(self._run(), run6_id)

        with closing(connect(self.database, read_only=True)) as connection:
            people = connection.execute(
                "SELECT name, phone, linkedin_url FROM people WHERE account_id = ? AND deleted_at IS NULL ORDER BY id",
                (account_id,),
            ).fetchall()
            self.assertEqual(len(people), 3)
            self.assertEqual(people[2]["linkedin_url"], "https://www.linkedin.com/in/rohan-das")

        seventh_csv = (
            b"Organization Name,Website,Contact Name,Contact Email,Contact Phone,Contact LinkedIn\n"
            b"Replay Guild,replay-guild.example,Rohan Das,rohan@replay-guild.example,+91-90000-11111,https://linkedin.com/in/Rohan-Das\n"
        )
        run7 = self._preview("contacts-linkedin-plus-email.csv", io.BytesIO(seventh_csv))
        run7_id = int(run7.rsplit("/", 1)[-1])
        self._post(
            run7 + "/mapping",
            mapping_name="Organization Name", mapping_domain="Website",
            mapping_person_full_name="Contact Name", mapping_person_email="Contact Email",
            mapping_person_phone="Contact Phone", mapping_person_linkedin_url="Contact LinkedIn",
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run7 + "/queue").status_code, 303)
        self.assertEqual(self._run(), run7_id)
        with closing(connect(self.database, read_only=True)) as connection:
            people = connection.execute(
                "SELECT name, phone, linkedin_url FROM people WHERE account_id = ? AND deleted_at IS NULL ORDER BY id",
                (account_id,),
            ).fetchall()
            self.assertEqual(len(people), 3)
            self.assertEqual(people[2]["phone"], "+91-90000-11111")

    def test_r401_canonical_facts_precedence_classification_and_provenance(self):
        from account_facts_store import refresh_account_facts
        from crm_core.ingest import evaluate_saved
        from growth_store import SqlGrowthStore
        from ingest_store import SourceStore
        from test_source_core import POLICY, event, listing
        from workflow_store import transaction

        with closing(connect(self.database)) as connection, transaction(connection):
            store = SourceStore(connection)
            cvent_item = event("cvent-dir-r401.example", "Cvent Dir Association", "evt-cvent-dir")
            cvent_item["details"]["start_date_iso"] = "2027-02-15"
            self.assertEqual(evaluate_saved(store, "cvent", cvent_item, {}, promote=True)[0], "imported")
            dir_item = listing("cvent-dir-r401.example", "Cvent Dir Association", "dir-cvent-dir")
            dir_item["details"].update({"country": "India", "members": "4200"})
            self.assertEqual(evaluate_saved(store, "directory", dir_item, POLICY, promote=True)[0], "imported")
            manual_id = store.create_account("Manual Lock Org", "manual-lock-r401.example", "Agency")
            SqlGrowthStore(connection).save_qualification(
                manual_id, 45, [{"label": "Registration platform - Whova"}], datetime.now(timezone.utc),
            )
            refresh_account_facts(connection, (manual_id,))

        edit_type = self._post(
            f"/accounts/{manual_id}/organization-type",
            previous_type="Agency", organization_type="University",
        )
        self.assertEqual(edit_type.status_code, 303)

        first_csv = (
            b"Source ID,Organization Name,Website,Organization Type,Country,Region,Members,Platform\n"
            b"upl-untyped,Untyped Trade Association,untyped-trade-r401.example,,United States,Europe,\"1,750\",Eventbrite\n"
            b"upl-region,Region Only Society,region-only-r401.example,,,Middle East,900,other_detected\n"
            b"upl-cventdir,Cvent Dir Association,cvent-dir-r401.example,Corporate,Canada,Europe,999,Whova\n"
            b"upl-manual,Manual Lock Org,manual-lock-r401.example,Corporate,UK,US,500,Bizzabo\n"
        )
        run1 = self._preview("canonical-facts.csv", io.BytesIO(first_csv))
        run1_id = int(run1.rsplit("/", 1)[-1])
        self._post(
            run1 + "/mapping",
            mapping_source_id="Source ID", mapping_name="Organization Name", mapping_domain="Website",
            mapping_organization_type="Organization Type", mapping_country="Country",
            mapping_region="Region", mapping_members="Members", mapping_platform="Platform",
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run1 + "/queue").status_code, 303)
        self.assertEqual(self._run(), run1_id)

        with closing(connect(self.database, read_only=True)) as connection:
            untyped = connection.execute(
                "SELECT * FROM accounts WHERE domain = 'untyped-trade-r401.example'",
            ).fetchone()
            self.assertEqual(untyped["organization_type"], "Association")
            self.assertNotEqual(untyped["type_rule"], "manual")
            self.assertEqual(
                (untyped["country"], untyped["region"], untyped["members"],
                 untyped["platform"], untyped["platform_detail"], untyped["platform_confidence"]),
                ("United States", "US", 1750, "other_detected", "Eventbrite", "detected"),
            )
            region_only = connection.execute(
                "SELECT * FROM accounts WHERE domain = 'region-only-r401.example'",
            ).fetchone()
            self.assertEqual(
                (region_only["country"], region_only["region"], region_only["members"],
                 region_only["platform"], region_only["platform_detail"], region_only["platform_confidence"]),
                (None, "Middle East", 900, "other_detected", None, "detected"),
            )
            cvent_dir = connection.execute(
                "SELECT * FROM accounts WHERE domain = 'cvent-dir-r401.example'",
            ).fetchone()
            self.assertEqual(
                (cvent_dir["country"], cvent_dir["region"], cvent_dir["members"],
                 cvent_dir["platform"], cvent_dir["platform_detail"], cvent_dir["platform_confidence"]),
                ("India", "India", 4200, "cvent", None, "confirmed"),
            )
            manual = connection.execute("SELECT * FROM accounts WHERE id = ?", (manual_id,)).fetchone()
            self.assertEqual((manual["organization_type"], manual["type_rule"]), ("University", "manual"))
            self.assertEqual(
                (manual["country"], manual["region"], manual["members"],
                 manual["platform"], manual["platform_detail"], manual["platform_confidence"]),
                ("United Kingdom", "Europe", 500, "other_detected", "Whova", "detected"),
            )

        untyped_html = self.admin.get(f"/accounts/{untyped['id']}").get_data(as_text=True)
        self.assertIn("Eventbrite", untyped_html)
        self.assertIn("Detected in saved upload evidence", untyped_html)
        self.assertNotIn("Detected in saved website evidence", untyped_html)
        region_html = self.admin.get(f"/accounts/{region_only['id']}").get_data(as_text=True)
        self.assertIn("Other detected", region_html)
        cvent_html = self.admin.get(f"/accounts/{cvent_dir['id']}").get_data(as_text=True)
        self.assertIn("Confirmed by event evidence", cvent_html)

        conflict_csv = (
            b"Source ID,Organization Name,Website,Country,Region,Members,Platform\n"
            b"upl-conflict,Untyped Trade Association,untyped-trade-r401.example,Canada,Europe,2500,Cvent\n"
        )
        run2 = self._preview("canonical-conflict.csv", io.BytesIO(conflict_csv))
        run2_id = int(run2.rsplit("/", 1)[-1])
        self._post(
            run2 + "/mapping",
            mapping_source_id="Source ID", mapping_name="Organization Name", mapping_domain="Website",
            mapping_country="Country", mapping_region="Region", mapping_members="Members", mapping_platform="Platform",
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run2 + "/queue", allow_duplicate_file="yes").status_code, 303)
        self.assertEqual(self._run(), run2_id)
        with closing(connect(self.database, read_only=True)) as connection:
            conflicted = connection.execute("SELECT * FROM accounts WHERE id = ?", (untyped["id"],)).fetchone()
            self.assertEqual(
                (conflicted["country"], conflicted["region"], conflicted["members"],
                 conflicted["platform"], conflicted["platform_detail"], conflicted["platform_confidence"]),
                (None, None, None, "unknown", None, "unknown"),
            )

        corrected_csv = (
            b"Source ID,Organization Name,Website,Country,Region,Members,Platform\n"
            b"upl-conflict,Untyped Trade Association,untyped-trade-r401.example,United States,US,1750,Eventbrite\n"
        )
        run3 = self._preview("canonical-corrected.csv", io.BytesIO(corrected_csv))
        run3_id = int(run3.rsplit("/", 1)[-1])
        self._post(
            run3 + "/mapping",
            mapping_source_id="Source ID", mapping_name="Organization Name", mapping_domain="Website",
            mapping_country="Country", mapping_region="Region", mapping_members="Members", mapping_platform="Platform",
            default_organization_type="", default_region="", default_platform="unknown",
        )
        self.assertEqual(self._post(run3 + "/queue").status_code, 303)
        self.assertEqual(self._run(), run3_id)
        with closing(connect(self.database)) as connection:
            restored = connection.execute("SELECT * FROM accounts WHERE id = ?", (untyped["id"],)).fetchone()
            self.assertEqual(
                (restored["country"], restored["region"], restored["members"],
                 restored["platform"], restored["platform_detail"], restored["platform_confidence"]),
                ("United States", "US", 1750, "other_detected", "Eventbrite", "detected"),
            )
            with transaction(connection):
                connection.execute(
                    "DELETE FROM imported_source_evidence WHERE account_id = ?", (manual_id,),
                )
                refresh_account_facts(connection, (manual_id,))
            manual_after = connection.execute("SELECT * FROM accounts WHERE id = ?", (manual_id,)).fetchone()
            self.assertEqual((manual_after["organization_type"], manual_after["type_rule"]), ("University", "manual"))
            self.assertEqual(
                (manual_after["country"], manual_after["region"], manual_after["members"],
                 manual_after["platform"], manual_after["platform_detail"], manual_after["platform_confidence"]),
                (None, None, None, "other_detected", "Whova", "detected"),
            )


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run file-upload PostgreSQL regression checks.")
class PostgresSourcesTest(PostgresDatabase, SourcesTest):
    """Run the complete source workflow suite in an isolated PostgreSQL schema too."""

    def setUp(self):
        self.directory = Path(__file__).resolve().parents[1] / "instance" / f"source-test-{uuid4().hex}"
        self.directory.mkdir(parents=True)
        self.addCleanup(self._clean_files)
        self.database = self.database_target()
        import_snapshot(self.database, ACCOUNTS, [])
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.admin = self.app.test_client()
        self._login(self.admin, "admin")
        self.assertEqual(self.admin.get("/sources").status_code, 200)
