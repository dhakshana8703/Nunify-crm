import io
import json
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from crm_core.directory_fields import DEFAULT_DIRECTORY_POLICY, directory_policy_reason, parse_member_lower_bound
from crm_core.file_uploads import DIRECTORY_DEFAULT_TEMPLATE, map_row, validation_reason
from crm_store import connect, import_snapshot
from file_upload_store import templates as upload_templates
from import_demo import ACCOUNTS
from source_connectors import configured_saved_exports
from source_fixtures import write_demo_fixtures
from source_ops import MAX_UPLOAD, work_one
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import DEMO_PASSWORD


class DirectoryR402Test(unittest.TestCase):
    def setUp(self):
        instance = Path(__file__).resolve().parents[1] / "instance"
        self.directory = instance / f"r402-phase1-{uuid4().hex}"
        self.directory.mkdir(parents=True)
        self.addCleanup(self._clean_files)
        self.database = self.directory / "r402.sqlite3"
        self._init_app()

    def _init_app(self):
        from app import create_app

        write_demo_fixtures(self.directory)
        import_snapshot(self.database, ACCOUNTS, [])
        self.app = create_app(self.database, demo=True)
        self.app.config.update(
            TESTING=True,
            SOURCE_CONNECTORS=configured_saved_exports(cvent_dir=self.directory, directory_dir=self.directory),
        )
        self.admin = self.app.test_client()
        self._login(self.admin, "admin")

    def _clean_files(self):
        for path in sorted(self.directory.rglob("*"), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        self.directory.rmdir()

    def _token(self, client):
        with client.session_transaction() as session:
            return session["csrf"]

    def _login(self, client, actor):
        self.assertEqual(client.get("/login").status_code, 200)
        response = client.post("/login", data={
            "email": f"{actor}@example.test", "password": DEMO_PASSWORD, "csrf_token": self._token(client),
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self._token(client)

    def _post(self, url, **data):
        return self.admin.post(url, data={"csrf_token": self._token(self.admin), **data})

    def _run(self):
        with closing(connect(self.database)) as connection:
            return work_one(connection, directory_dir=self.directory)

    def _upload_json(self, filename, records, *, source_slug="directory"):
        raw = records if isinstance(records, (bytes, bytearray)) else json.dumps(records).encode("utf-8")
        return self._post("/sources/upload", source_slug=source_slug, source_file=(io.BytesIO(raw), filename))

    def test_directory_source_registered_once_and_selectable_without_hiding_legacy_shortcut(self):
        from source_run_store import initialize as init_source_runs

        with closing(connect(self.database)) as connection, connection:
            init_source_runs(connection)
            init_source_runs(connection)
            rows = connection.execute(
                "SELECT slug, name, adapter FROM ingest_sources WHERE slug = 'directory'"
            ).fetchall()
            self.assertEqual([tuple(row) for row in rows], [("directory", "Directory of Associations", "directory")])

        page = self.admin.get("/sources")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn('value="directory">Directory of Associations', html)
        self.assertIn('value="upload" selected', html)
        self.assertIn('accept=".csv,.xlsx,.xls,.json"', html)
        self.assertNotIn("Saved association export", html)
        self.assertNotIn("Stage association export", html)
        self.assertIn("Directory of Associations promotion filter", html)

        # SDRs and Managers still cannot upload files.
        manager = self.app.test_client()
        self._login(manager, "manager")
        self.assertEqual(manager.get("/sources").status_code, 403)
        denied = manager.post("/sources/upload", data={
            "csrf_token": self._token(manager),
            "source_slug": "directory",
            "source_file": (io.BytesIO(b'[{"name":"Test","website":"test.org"}]'), "dir.json"),
        })
        self.assertEqual(denied.status_code, 403)

    def test_real_three_file_json_structures_stage_all_fields_extract_guid_and_never_create_people(self):
        # Mix records modeling all 3 real export schemas + broken scraper URL + missing website + contact_person.
        records = [
            {
                "state_code": "AL",
                "name": "Alliance for Continuing Medical Education",
                "type": "National",
                "category": "Medicine",
                "has_events": True,
                "has_contact": True,
                "conventions_events": "Annual Convention",
                "member_count": "2,200",
                "year_founded": "1975",
                "staff_count": "5",
                "budget_range": "$1M - $5M",
                "last_updated": "9/6/2011",
                "address": "1025 Montgomery Highway, Suite 105, Birmingham, AL35216, US",
                "contact_person": "Jordan Richland",
                "contact_title": "Executive Director",
                "phone": "205-555-0100",
                "fax": "205-555-0101",
                "website": "http://www.acme-assn.org/",
                "source_url": "https://directoryofassociations.com/view/?di={DB4028B1-9D33-45AC-A52B-4D7D7283F0A5}",
            },
            {
                "country": "International",
                "state_code": "",
                "name": "Action Against Allergy",
                "type": "International",
                "category": "Medicine",
                "description": "Medical allergy research society.",
                "publications": "Annual Journal",
                "has_events": True,
                "has_contact": True,
                "conventions_events": "annual convention",
                "member_count": "1,200",
                "year_founded": "1978",
                "staff_count": "1",
                "budget_range": "Less than $50,000",
                "last_updated": "3/21/2023",
                "address": "PO Box 278, Twickenham, United KingdomTW1 4QQ, US",
                "contact_person": "Patricia Schooling",
                "contact_title": "Executive Director",
                "phone": "44 020 8892 2711",
                "fax": "44 020 8892 4950",
                "website": "http://actionagainstallergy.co.uk",
                "source_url": "https://directoryofassociations.com/view/?di={1B481D6C-FA28-40CD-9206-80FBB717FC31}",
            },
            {
                "country": "Canada",
                "state_code": "ON",
                "name": "Chartered Business Valuators Institute",
                "type": "National",
                "category": "Business - Professional Services",
                "description": "",
                "publications": "",
                "has_events": False,
                "has_contact": True,
                "conventions_events": "",
                "member_count": "7,000",
                "year_founded": "1971",
                "staff_count": "10",
                "budget_range": "$1M - $5M",
                "last_updated": "4/9/2023",
                "address": "141 Adelaide Street West, Toronto, ONM5H 3L5, CA",
                "contact_person": "Listed Director",
                "contact_title": "CEO",
                "phone": "(416) 555-0199",
                "fax": "",
                "website": "http://https://cbvinstitute.com/",
                "source_url": "https://directoryofassociations.com/view/?di={74031B9D-44C3-4CCF-8123-CC77414C2220}",
            },
            {
                "state_code": "DE",
                "name": "Delaware Nurses Association",
                "type": "State",
                "category": "Medicine - Nursing",
                "has_events": False,
                "has_contact": False,
                "conventions_events": "",
                "member_count": "Not Available",
                "year_founded": "N/A",
                "staff_count": "Not Available",
                "budget_range": "Less than $50,000",
                "last_updated": "9/6/2011",
                "address": ",, US",
                "contact_person": "",
                "contact_title": "",
                "phone": "",
                "fax": "",
                "website": "",
                "source_url": "https://directoryofassociations.com/view/?di={E36C32EE-7FEA-42C5-BA71-2F49EEADEA3F}",
            },
        ]

        with closing(connect(self.database, read_only=True)) as connection:
            before_accounts = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            before_people = connection.execute("SELECT COUNT(*) FROM people").fetchone()[0]

        staged = self._upload_json("directory_exports.json", records)
        self.assertEqual(staged.status_code, 303)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])

        detail = self.admin.get(run_path)
        self.assertEqual(detail.status_code, 200)
        detail_html = detail.get_data(as_text=True)
        self.assertIn("JSON file", detail_html)
        self.assertIn("4 non-empty data rows", detail_html)

        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], before_accounts)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people").fetchone()[0], before_people)
            saved_templates = upload_templates(connection, "directory")
            self.assertEqual(len(saved_templates), 1)
            self.assertEqual(saved_templates[0]["template_name"], DIRECTORY_DEFAULT_TEMPLATE["template_name"])

            import source_ops
            config = source_ops.file_upload_config(connection, run_id)
            self.assertEqual(config["mapping"]["source_id"], "source_url")
            self.assertEqual(config["mapping"]["domain"], "website")
            self.assertEqual(config["mapping"]["name"], "name")
            self.assertEqual(config["mapping"]["members"], "member_count")
            self.assertNotIn("organization_type", config["mapping"])
            self.assertNotIn("person_title", config["mapping"])
            self.assertNotIn("person_full_name", config["mapping"])
            self.assertEqual(config["defaults"], {"organization_type": "Association"})
            self.assertIn("type", config["keep_columns"])
            self.assertIn("contact_person", config["keep_columns"])
            self.assertIn("contact_title", config["keep_columns"])
            self.assertIn("category", config["keep_columns"])

            raw_rows = connection.execute(
                "SELECT row_number, data_json FROM raw_records WHERE run_id = ? ORDER BY row_number",
                (run_id,),
            ).fetchall()
            self.assertEqual(len(raw_rows), 4)
            decoded_0 = json.loads(raw_rows[0]["data_json"])
            decoded_1 = json.loads(raw_rows[1]["data_json"])
            decoded_2 = json.loads(raw_rows[2]["data_json"])
            self.assertEqual(decoded_0["has_events"], True)
            self.assertEqual(decoded_0["contact_person"], "Jordan Richland")
            self.assertEqual(decoded_1["description"], "Medical allergy research society.")
            # Preserve broken website verbatim inside raw_records without rewriting.
            self.assertEqual(decoded_2["website"], "http://https://cbvinstitute.com/")

            # Verify map_row extracts uppercase GUID from source_url, not the raw URL string.
            payload_0 = map_row(decoded_0, config["mapping"], config["defaults"], config["keep_columns"],
                                run_id=run_id, row_number=1, source_slug="directory",
                                content_sha256=config["content_sha256"])
            self.assertEqual(payload_0["source_id"], "DB4028B1-9D33-45AC-A52B-4D7D7283F0A5")
            self.assertEqual(payload_0["source_url"], records[0]["source_url"])
            self.assertEqual(payload_0["organization_type"], "Association")
            self.assertEqual(payload_0["contact_name"], "")
            self.assertEqual(payload_0["contact_title"], "")
            self.assertEqual(payload_0["_upload_attributes"]["type"], "National")
            self.assertEqual(payload_0["_upload_attributes"]["contact_person"], "Jordan Richland")
            self.assertEqual(payload_0["_upload_attributes"]["directory_type"], "National")
            self.assertEqual(payload_0["_upload_attributes"]["directory_category"], "Medicine")
            self.assertEqual(payload_0["_upload_attributes"]["member_band"], "2,200")
            self.assertEqual(payload_0["_upload_attributes"]["listing_url"], records[0]["source_url"])
            self.assertEqual((payload_0["country"], payload_0["region"], payload_0["city"]),
                             ("United States", "US", "Birmingham"))

            # Direct check that mapping an invalid directory source_url fails listing validation cleanly.
            bad_payload = map_row(dict(decoded_0, source_url="https://directoryofassociations.com/not-a-listing"),
                                  config["mapping"], config["defaults"], config["keep_columns"],
                                  run_id=run_id, row_number=99, source_slug="directory", content_sha256="abc")
            self.assertEqual(bad_payload["source_id"], "")
            self.assertIn("listing ID", validation_reason(bad_payload))

        # Saving mapped columns calculates preview while keeping strict URL check (double http:// invalid) and 0 people.
        post_data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
        post_data.update({
            "default_organization_type": config["defaults"].get("organization_type", ""),
            "keep_columns": config["keep_columns"],
        })
        self.assertEqual(self._post(run_path + "/mapping", **post_data).status_code, 303)
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)

        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM people").fetchone()[0], before_people)
            promoted = connection.execute(
                "SELECT external_id, source_url FROM imported_source_evidence WHERE source_slug = 'directory' ORDER BY id"
            ).fetchall()
            self.assertEqual(
                [(row["external_id"], row["source_url"]) for row in promoted],
                [
                    ("DB4028B1-9D33-45AC-A52B-4D7D7283F0A5", records[0]["source_url"]),
                    ("1B481D6C-FA28-40CD-9206-80FBB717FC31", records[1]["source_url"]),
                ],
            )
            cbv = connection.execute(
                "SELECT status, preview_category, detail FROM raw_records WHERE run_id = ? AND row_number = 3",
                (run_id,),
            ).fetchone()
            self.assertEqual(cbv["status"], "invalid")
            self.assertIn("malformed", cbv["detail"].lower())

        # Re-uploading exact same file warns on duplicate_run_id and does not promote silently.
        replay = self._upload_json("directory_exports.json", records)
        self.assertEqual(replay.status_code, 303)
        replay_html = self.admin.get(replay.location).get_data(as_text=True)
        self.assertIn(f"same contents as", replay_html)
        self.assertIn(f"run #{run_id}", replay_html)

    def test_invalid_oversized_and_unsupported_json_leave_no_partial_records(self):
        bad_payloads = [
            ("syntax.json", b"{not valid json"),
            ("empty.json", b"[]"),
            ("object.json", b'{"name": "Single Object"}'),
            ("scalar-item.json", b'["just a string"]'),
            ("nested-dict.json", b'[{"name": "Nested", "website": "nested.org", "meta": {"k": 1}}]'),
            ("nested-list.json", b'[{"name": "Nested", "website": "nested.org", "tags": ["a"]}]'),
            ("blank-rows.json", b'[{"name": "", "website": ""}]'),
            ("dup-case-key.json", b'[{"Name": "Org", "name": "Org2", "website": "dup.org"}]'),
            ("empty-key.json", b'[{"": "blank", "name": "Org", "website": "x.org"}]'),
            ("too-many-cols.json", [{f"c{i}": str(i) for i in range(65)}]),
            ("too-many-rows.json", [{"name": f"Org {i}", "website": f"o{i}.org"} for i in range(50_001)]),
        ]
        for filename, body in bad_payloads:
            resp = self._upload_json(filename, body)
            self.assertEqual(resp.status_code, 303, filename)
            self.assertEqual(resp.location, "/sources", filename)

        # Verify >12 MiB (app default MAX_CONTENT_LENGTH) works ONLY on authenticated /sources/upload, while /sources/keys stays 413.
        padded_13m = b'[{"name":"Thirteen MiB Org","website":"thirteen-mib.org","notes":"' + (b"x" * (13 * 1024 * 1024)) + b'"}]'
        ok_13m = self._upload_json("thirteen-mib.json", padded_13m)
        self.assertEqual(ok_13m.status_code, 303)
        self.assertTrue(ok_13m.location.startswith("/sources/runs/"))
        with closing(connect(self.database, read_only=True)) as connection:
            run_13m_id = int(ok_13m.location.rsplit("/", 1)[-1])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_records WHERE run_id = ?", (run_13m_id,)).fetchone()[0], 1)
        over_12m_key = self._post("/sources/keys", name="x" * (13 * 1024 * 1024))
        self.assertEqual(over_12m_key.status_code, 413)

        # Exceeding MAX_UPLOAD inside Flask app leaves zero records.
        self.assertEqual(MAX_UPLOAD, 50 * 1024 * 1024)
        oversized = b"[" + (b" " * (MAX_UPLOAD + 10)) + b"]"
        big_resp = self.admin.post("/sources/upload", data={
            "csrf_token": self._token(self.admin),
            "source_slug": "directory",
            "source_file": (io.BytesIO(oversized), "too-big.json"),
        })
        self.assertEqual(big_resp.status_code, 303)
        self.assertEqual(big_resp.location, "/sources")
        too_large_http = self.admin.post("/sources/upload", data={
            "csrf_token": self._token(self.admin),
            "source_slug": "directory",
            "source_file": (io.BytesIO(b" " * (MAX_UPLOAD + 3 * 1024 * 1024)), "over-http.json"),
        })
        self.assertEqual(too_large_http.status_code, 413)

        # Selecting a non-upload connector (cvent) after parsing JSON rolls back with zero partial writes.
        cvent_resp = self._upload_json("dir.json", [{"name": "Test Org", "website": "test-org.org"}], source_slug="cvent")
        self.assertEqual(cvent_resp.status_code, 400)

        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM file_upload_runs").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_records").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM audit_events WHERE action LIKE 'source_upload%'").fetchone()[0], 1)

    def test_json_accepts_fifty_thousand_rows_and_preserves_legacy_directory_shortcut(self):
        # Verify 50,000 non-empty JSON rows stage cleanly under the 50,000-row limit.
        payload_50k = "".join((
            "[",
            ",".join(f'{{"name":"JSON Guild {n}","website":"j{n}.org"}}' for n in range(50_000)),
            "]",
        )).encode("utf-8")
        resp = self._upload_json("fifty-thousand.json", payload_50k)
        self.assertEqual(resp.status_code, 303)
        run_id = int(resp.location.rsplit("/", 1)[-1])
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM raw_records WHERE run_id = ?", (run_id,),
            ).fetchone()[0], 50_000)

        # Verify obsolete "Saved association export" route is removed; generic saved-export queue endpoint remains.
        self.assertEqual(self._post("/sources/directory/export").status_code, 404)
        policy_saved = self._post(
            "/sources/directory/policy",
            types="International, National, State",
            min_members="1000",
            include="business, retirement, medicine, financial",
            exclude="clubs, alumni",
        )
        self.assertEqual(policy_saved.status_code, 303)
        shortcut = self._post("/sources/directory/queue")
        self.assertEqual(shortcut.status_code, 303)
        legacy_run_id = int(shortcut.location.rsplit("/", 1)[-1])
        self.assertEqual(self._run(), legacy_run_id)
        legacy_page = self.admin.get(shortcut.location)
        self.assertEqual(legacy_page.status_code, 200)
        self.assertIn(b"American Association of Retired Persons", legacy_page.data)

    def test_phase2_directory_attributes_and_location_normalization_across_us_canada_and_foreign(self):
        from crm_core.directory_fields import resolve_directory_location

        # Direct boundary check: bare 'Birmingham, AL' without country/ZIP never misclassifies AL as Albania.
        bare_al = resolve_directory_location({"state_code": "AL", "address": "123 Main St, Birmingham, AL"})
        self.assertEqual((bare_al["country"], bare_al["region"]), ("", ""))
        self.assertNotEqual(bare_al["country"], "Albania")

        records = [
            {
                "state_code": "AL",
                "name": "US Comma USA Association",
                "type": "State",
                "category": "Education",
                "member_count": "1,500",
                "year_founded": "1980",
                "budget_range": "$100,000 - $499,000",
                "last_updated": "9/6/2011",
                "address": "630 Adams Avenue, Montgomery, AL36104, USA",
                "contact_person": "Alex Morgan",
                "contact_title": "Director",
                "phone": "334-555-0100",
                "website": "http://us-usa-assoc.example",
                "source_url": "https://directoryofassociations.com/view/?di={11111111-1111-4111-8111-111111111111}",
            },
            {
                "state_code": "MN",
                "name": "Hannover International Ecology",
                "type": "International",
                "category": "Science",
                "member_count": "2,000",
                "address": "Am Marstall 25d, Hannover, MN30159, DE",
                "website": "http://hannover-ecology.example",
                "source_url": "https://directoryofassociations.com/view/?di={22222222-2222-4222-8222-222222222222}",
            },
            {
                "country": "Canada",
                "state_code": "ON",
                "name": "Canadian Principals Guild",
                "type": "National",
                "category": "Education",
                "member_count": "14,500",
                "address": "124 O'Connor Street, Suite 500, Ottawa, ONK1P5M9, US",
                "website": "http://cdn-principals.example",
                "source_url": "https://directoryofassociations.com/view/?di={33333333-3333-4333-8333-333333333333}",
            },
            {
                "country": "International",
                "state_code": "",
                "name": "UK Allergy Foundation",
                "type": "International",
                "category": "Medicine",
                "member_count": "1,200",
                "address": "PO Box 278, Twickenham, United KingdomTW1 4QQ, US",
                "website": "http://uk-allergy.example",
                "source_url": "https://directoryofassociations.com/view/?di={44444444-4444-4444-8444-444444444444}",
            },
            {
                "country": "Unassigned/Foreign",
                "state_code": "",
                "name": "Unknown Foreign Group",
                "type": "National",
                "category": "Medicine",
                "member_count": "500",
                "address": ",, US",
                "website": "http://unknown-foreign.example",
                "source_url": "https://directoryofassociations.com/view/?di={55555555-5555-4555-8555-555555555555}",
            },
        ]
        staged = self._upload_json("locations.json", records)
        self.assertEqual(staged.status_code, 303)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])

        import source_ops
        with closing(connect(self.database, read_only=True)) as connection:
            config = source_ops.file_upload_config(connection, run_id)
        post_data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
        post_data.update({
            "default_organization_type": config["defaults"].get("organization_type", ""),
            "keep_columns": config["keep_columns"],
        })
        self.assertEqual(self._post(run_path + "/mapping", **post_data).status_code, 303)
        # Under default Directory policy (1,000+ members & default category stems), rows 2 (Science) and 5 (500 members) start filtered.
        with closing(connect(self.database, read_only=True)) as connection:
            initial_statuses = [
                row["status"]
                for row in connection.execute(
                    "SELECT status FROM raw_records WHERE run_id = ? ORDER BY row_number",
                    (run_id,),
                ).fetchall()
            ]
        self.assertEqual(initial_statuses, ["new", "filtered", "new", "new", "filtered"])
        # Widen the global Directory policy on Sources, then recalculate preview so all 5 location fixtures promote.
        self.assertEqual(
            self._post(
                "/sources/directory/policy",
                types="International, National, State",
                min_members="1",
                include="",
                exclude="clubs",
            ).status_code,
            303,
        )
        self.assertEqual(self._post(run_path + "/preview").status_code, 303)
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)

        with closing(connect(self.database, read_only=True)) as connection:
            expected_locations = {
                "us-usa-assoc.example": ("United States", "US"),
                "hannover-ecology.example": ("Germany", "Europe"),
                "cdn-principals.example": ("Canada", "Other"),
                "uk-allergy.example": ("United Kingdom", "Europe"),
                "unknown-foreign.example": (None, None),
            }
            for domain, (exp_country, exp_region) in expected_locations.items():
                acct = connection.execute(
                    "SELECT id, organization_type, country, region, platform FROM accounts WHERE domain = ?",
                    (domain,),
                ).fetchone()
                self.assertIsNotNone(acct, domain)
                self.assertEqual(acct["organization_type"], "Association", domain)
                self.assertEqual((acct["country"], acct["region"]), (exp_country, exp_region), domain)
                self.assertEqual(acct["platform"], "unknown", domain)

            # Verify canonical R4-02 Directory attributes AND original preserved raw fields on US record.
            us_id = connection.execute(
                "SELECT id FROM accounts WHERE domain = 'us-usa-assoc.example'",
            ).fetchone()["id"]
            attrs = {
                row["header"]: json.loads(row["value_json"])
                for row in connection.execute(
                    "SELECT header, value_json FROM account_attributes WHERE account_id = ? AND source_slug = 'directory'",
                    (us_id,),
                )
            }
            self.assertEqual(attrs["directory_category"], "Education")
            self.assertEqual(attrs["directory_type"], "State")
            self.assertEqual(attrs["member_band"], "1,500")
            self.assertEqual(attrs["listing_url"], records[0]["source_url"])
            self.assertEqual(attrs["state_code"], "AL")
            self.assertEqual(attrs["address"], records[0]["address"])
            self.assertEqual(attrs["contact_person"], "Alex Morgan")
            self.assertEqual(attrs["budget_range"], "$100,000 - $499,000")

    def test_phase2_listing_identity_validation_rejects_missing_malformed_and_nameless_rows(self):
        records = [
            {
                "name": "Valid Directory Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "2,000",
                "website": "http://valid-dir-org.example",
                "source_url": "https://directoryofassociations.com/view/?di={AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA}",
            },
            {
                "name": "Missing Listing URL Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "2,000",
                "website": "http://missing-url-org.example",
                "source_url": "",
            },
            {
                "name": "Malformed Listing URL Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "2,000",
                "website": "http://malformed-url-org.example",
                "source_url": "https://directoryofassociations.com/view/?di=not-a-guid",
            },
            {
                "name": "Malformed Website APA Example",
                "type": "National",
                "category": "Medicine - Psychology",
                "member_count": "117,500",
                "website": "http://http://www.apa-phase2.example",
                "source_url": "https://directoryofassociations.com/view/?di={BBBBBBBB-BBBB-4BBB-8BBB-BBBBBBBBBBBB}",
            },
            {
                "name": "",
                "type": "National",
                "category": "Medicine",
                "member_count": "2,000",
                "website": "http://nameless-dir-org.example",
                "source_url": "https://directoryofassociations.com/view/?di={CCCCCCCC-CCCC-4CCC-8CCC-CCCCCCCCCCCC}",
            },
            {
                "name": "Missing Website Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "2,000",
                "website": "",
                "source_url": "https://directoryofassociations.com/view/?di={DDDDDDDD-DDDD-4DDD-8DDD-DDDDDDDDDDDD}",
            },
        ]
        with closing(connect(self.database, read_only=True)) as connection:
            before_accounts = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]

        staged = self._upload_json("identity-validation.json", records)
        self.assertEqual(staged.status_code, 303)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])

        import source_ops
        with closing(connect(self.database, read_only=True)) as connection:
            config = source_ops.file_upload_config(connection, run_id)
        post_data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
        post_data.update({
            "default_organization_type": config["defaults"].get("organization_type", ""),
            "keep_columns": config["keep_columns"],
        })
        self.assertEqual(self._post(run_path + "/mapping", **post_data).status_code, 303)
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)

        with closing(connect(self.database, read_only=True)) as connection:
            rows = connection.execute(
                "SELECT row_number, status, detail, data_json FROM raw_records WHERE run_id = ? ORDER BY row_number",
                (run_id,),
            ).fetchall()
            self.assertEqual([(row["row_number"], row["status"]) for row in rows], [
                (1, "imported"),
                (2, "invalid"),
                (3, "invalid"),
                (4, "invalid"),
                (5, "invalid"),
                (6, "review"),
            ])
            self.assertIn("requires a valid source_url", rows[1]["detail"].lower())
            self.assertIn("malformed", rows[2]["detail"].lower())
            self.assertIn("malformed", rows[3]["detail"].lower())
            self.assertEqual(json.loads(rows[3]["data_json"])["website"], "http://http://www.apa-phase2.example")
            self.assertIn("organization name", rows[4]["detail"].lower())
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], before_accounts + 1)
            self.assertIsNotNone(connection.execute("SELECT id FROM accounts WHERE domain = 'valid-dir-org.example'").fetchone())
            for domain in ("missing-url-org.example", "malformed-url-org.example", "nameless-dir-org.example"):
                self.assertIsNone(connection.execute("SELECT id FROM accounts WHERE domain = ?", (domain,)).fetchone())

        # Download error CSV cleanly reports all invalid & review rows.
        csv_report = self.admin.get(run_path + "/errors.csv").get_data(as_text=True)
        self.assertIn("Missing Listing URL Org", csv_report)
        self.assertIn("Malformed Listing URL Org", csv_report)
        self.assertIn("http://http://www.apa-phase2.example", csv_report)

    def test_phase3_directory_filter_rules_ranges_category_only_and_exclusion_priority(self):
        # 1. Direct deterministic boundary checks for member lower bounds & category-only rules.
        self.assertEqual(parse_member_lower_bound("1,000"), 1000)
        self.assertEqual(parse_member_lower_bound("1,000-4,999"), 1000)
        self.assertEqual(parse_member_lower_bound("1,000 - 4,999"), 1000)
        self.assertEqual(parse_member_lower_bound("1,000 to 4,999"), 1000)
        self.assertEqual(parse_member_lower_bound("1,000+"), 1000)
        self.assertEqual(parse_member_lower_bound("500-2,000"), 500)
        self.assertIsNone(parse_member_lower_bound("2,000-500"))
        self.assertIsNone(parse_member_lower_bound("< 1,000"))
        self.assertIsNone(parse_member_lower_bound("Not Available"))

        self.assertEqual(
            directory_policy_reason("National", "1,000-4,999", "Health / Medical", DEFAULT_DIRECTORY_POLICY),
            "",
        )
        self.assertTrue(
            directory_policy_reason("National", "500-2,000", "Medicine", DEFAULT_DIRECTORY_POLICY),
        )
        self.assertTrue(
            directory_policy_reason("Regional", "5,000", "Medicine", DEFAULT_DIRECTORY_POLICY),
        )
        self.assertTrue(
            directory_policy_reason("National", "Not Available", "Medicine", DEFAULT_DIRECTORY_POLICY),
        )
        excluded_reason = directory_policy_reason(
            "National", "2,000", "Hobby Medicine & Health", DEFAULT_DIRECTORY_POLICY,
        )
        self.assertTrue(excluded_reason)
        self.assertIn("excluded", excluded_reason.lower())

        # 2. End-to-end JSON upload + worker promotion with suppressed, invalid, duplicate, filtered, and review rows.
        with closing(connect(self.database)) as connection, connection:
            connection.execute(
                """
                INSERT INTO suppression(kind, value, reason, source, reason_note, created_at)
                VALUES ('domain', 'blocked-dir.example', 'open_deal', 'hubspot', 'Open deal in HubSpot',
                        '2026-12-16T00:00:00+00:00')
                """,
            )
            before_accounts = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]

        records = [
            {
                "name": "National Youth Clubs Education Council",
                "type": "National",
                "category": "Education",
                "member_count": "1,000-4,999",
                "website": "http://clubs-in-name-only.example",
                "source_url": "https://directoryofassociations.com/view/?di={61111111-1111-4111-8111-111111111111}",
            },
            {
                "name": "Slash Health Org",
                "type": "International",
                "category": "Health / Medical",
                "member_count": "1,000+",
                "website": "http://slash-health.example",
                "source_url": "https://directoryofassociations.com/view/?di={62222222-2222-4222-8222-222222222222}",
            },
            {
                "name": "Overlap Band Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "500-2,000",
                "website": "http://overlap-band.example",
                "source_url": "https://directoryofassociations.com/view/?di={63333333-3333-4333-8333-333333333333}",
            },
            {
                "name": "Excluded Hobby Med Org",
                "type": "National",
                "category": "Medicine - Hobby & Clubs",
                "member_count": "3,500",
                "website": "http://excluded-med.example",
                "source_url": "https://directoryofassociations.com/view/?di={64444444-4444-4444-8444-444444444444}",
            },
            {
                "name": "Regional Med Guild",
                "type": "Regional",
                "category": "Medicine",
                "member_count": "5,000",
                "website": "http://regional-med.example",
                "source_url": "https://directoryofassociations.com/view/?di={65555555-5555-4555-8555-555555555555}",
            },
            {
                "name": "Blocked Med Assoc",
                "type": "National",
                "category": "Medicine",
                "member_count": "4,000",
                "website": "http://blocked-dir.example",
                "source_url": "https://directoryofassociations.com/view/?di={66666666-6666-4666-8666-666666666666}",
            },
            {
                "name": "No Site Med Assoc",
                "type": "National",
                "category": "Medicine",
                "member_count": "2,500",
                "website": "",
                "source_url": "https://directoryofassociations.com/view/?di={67777777-7777-4777-8777-777777777777}",
            },
            {
                "name": "Bad Listing Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "2,500",
                "website": "http://bad-guid.example",
                "source_url": "https://directoryofassociations.com/view/?di=bad",
            },
            {
                "name": "Duplicate GUID Org",
                "type": "National",
                "category": "Education",
                "member_count": "2,000",
                "website": "http://dup-guid.example",
                "source_url": "https://directoryofassociations.com/view/?di={61111111-1111-4111-8111-111111111111}",
            },
        ]
        staged = self._upload_json("phase3-rules.json", records)
        self.assertEqual(staged.status_code, 303)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])

        import source_ops
        with closing(connect(self.database, read_only=True)) as connection:
            config = source_ops.file_upload_config(connection, run_id)
        post_data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
        post_data.update({
            "default_organization_type": config["defaults"].get("organization_type", ""),
            "keep_columns": config["keep_columns"],
        })
        self.assertEqual(self._post(run_path + "/mapping", **post_data).status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            preview_rows = connection.execute(
                "SELECT row_number, status, preview_category, detail FROM raw_records WHERE run_id = ? ORDER BY row_number",
                (run_id,),
            ).fetchall()
            selected_count = connection.execute(
                "SELECT selected_count FROM file_upload_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()["selected_count"]
        self.assertEqual(selected_count, 2)
        self.assertEqual(
            [(r["row_number"], r["status"], r["preview_category"]) for r in preview_rows],
            [
                (1, "new", "new"),
                (2, "new", "new"),
                (3, "filtered", "filtered"),
                (4, "filtered", "filtered"),
                (5, "filtered", "filtered"),
                (6, "suppressed", "suppressed"),
                (7, "review", "review"),
                (8, "invalid", "invalid"),
                (9, "duplicate", "duplicate"),
            ],
        )

        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)

        with closing(connect(self.database, read_only=True)) as connection:
            final_rows = connection.execute(
                "SELECT row_number, status, detail FROM raw_records WHERE run_id = ? ORDER BY row_number",
                (run_id,),
            ).fetchall()
            self.assertEqual(
                [(r["row_number"], r["status"]) for r in final_rows],
                [
                    (1, "imported"),
                    (2, "imported"),
                    (3, "filtered"),
                    (4, "filtered"),
                    (5, "filtered"),
                    (6, "suppressed"),
                    (7, "review"),
                    (8, "invalid"),
                    (9, "duplicate"),
                ],
            )
            self.assertIn("below the current promotion minimum", final_rows[2]["detail"])
            self.assertIn("excluded", final_rows[3]["detail"].lower())
            self.assertIn("outside the current promotion filter", final_rows[4]["detail"])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], before_accounts + 2)
            for domain in ("clubs-in-name-only.example", "slash-health.example"):
                self.assertIsNotNone(connection.execute("SELECT id FROM accounts WHERE domain = ?", (domain,)).fetchone())
            for domain in (
                "overlap-band.example",
                "excluded-med.example",
                "regional-med.example",
                "blocked-dir.example",
                "bad-guid.example",
                "dup-guid.example",
            ):
                self.assertIsNone(connection.execute("SELECT id FROM accounts WHERE domain = ?", (domain,)).fetchone())

    def test_phase3_admin_policy_edit_audit_permissions_and_staged_re_evaluation(self):
        # 1. Create a Cvent-backed account with an assigned SDR owner and Admin manual classification lock.
        with closing(connect(self.database)) as connection, connection:
            from crm_core.ingest import evaluate_intake
            from ingest_store import SourceStore

            evaluate_intake(
                SourceStore(connection),
                "cvent",
                {
                    "name": "Cvent Protected Science Guild",
                    "domain": "cvent-science.example",
                    "source_id": "cv-phase3-sci-1",
                },
            )
            riya_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()["id"]
            cvent_acct = connection.execute(
                "SELECT id, organization_type FROM accounts WHERE domain = 'cvent-science.example'",
            ).fetchone()
            cvent_id = cvent_acct["id"]
            cvent_prev_type = cvent_acct["organization_type"]
            connection.execute(
                """
                INSERT INTO account_work(account_id, owner_id)
                VALUES (?, ?)
                ON CONFLICT(account_id) DO UPDATE SET owner_id = excluded.owner_id
                """,
                (cvent_id, riya_id),
            )

        self.assertEqual(
            self._post(
                f"/accounts/{cvent_id}/organization-type",
                previous_type=cvent_prev_type,
                organization_type="University",
            ).status_code,
            303,
        )

        # 2. Verify non-Admins are forbidden from editing the Directory promotion policy.
        for actor in ("manager", "riya"):
            client = self.app.test_client()
            self._login(client, actor)
            resp = client.post(
                "/sources/directory/policy",
                data={
                    "csrf_token": self._token(client),
                    "types": "National",
                    "min_members": "500",
                    "include": "science",
                    "exclude": "clubs",
                },
            )
            self.assertEqual(resp.status_code, 403)

        # 3. Upload a Directory batch: Row 1 promotes immediately; Rows 2 & 3 stay filtered in staging.
        records = [
            {
                "name": "Phase3 Initial Med Guild",
                "type": "National",
                "category": "Medicine",
                "member_count": "2,000",
                "country": "United States",
                "state_code": "TX",
                "address": "100 Congress Ave, Austin, TX 78701, USA",
                "website": "http://phase3-med-initial.example",
                "source_url": "https://directoryofassociations.com/view/?di={71111111-1111-4111-8111-111111111111}",
            },
            {
                "name": "Cvent Protected Science Guild",
                "type": "National",
                "category": "Science",
                "member_count": "2,000",
                "country": "United States",
                "state_code": "CA",
                "address": "200 Market St, San Francisco, CA 94105, USA",
                "website": "http://cvent-science.example",
                "source_url": "https://directoryofassociations.com/view/?di={72222222-2222-4222-8222-222222222222}",
            },
            {
                "name": "Too Small Legal Society",
                "type": "National",
                "category": "Legal",
                "member_count": "450",
                "country": "United States",
                "website": "http://small-legal.example",
                "source_url": "https://directoryofassociations.com/view/?di={73333333-3333-4333-8333-333333333333}",
            },
        ]
        staged = self._upload_json("reeval.json", records)
        self.assertEqual(staged.status_code, 303)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])

        import source_ops
        with closing(connect(self.database, read_only=True)) as connection:
            config = source_ops.file_upload_config(connection, run_id)
        post_data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
        post_data.update({
            "default_organization_type": config["defaults"].get("organization_type", ""),
            "keep_columns": config["keep_columns"],
        })
        self.assertEqual(self._post(run_path + "/mapping", **post_data).status_code, 303)
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)

        with closing(connect(self.database, read_only=True)) as connection:
            after_first = [
                (r["row_number"], r["status"])
                for r in connection.execute(
                    "SELECT row_number, status FROM raw_records WHERE run_id = ? ORDER BY row_number",
                    (run_id,),
                ).fetchall()
            ]
            self.assertEqual(after_first, [(1, "imported"), (2, "filtered"), (3, "filtered")])
            audit_before = connection.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = 'source_policy_changed'",
            ).fetchone()[0]

        # 4. Invalid Admin policy submission leaves stored policy & staged rows untouched.
        bad_policy = self._post(
            "/sources/directory/policy",
            types="National",
            min_members="0",
            include="science",
            exclude="clubs",
        )
        self.assertEqual(bad_policy.status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            audit_after_bad = connection.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = 'source_policy_changed'",
            ).fetchone()[0]
            self.assertEqual(audit_after_bad, audit_before)
            row2_status = connection.execute(
                "SELECT status FROM raw_records WHERE run_id = ? AND row_number = 2",
                (run_id,),
            ).fetchone()["status"]
            self.assertEqual(row2_status, "filtered")

        # 5. Valid Admin policy update adds 'science': audits change and marks idle run stale WITHOUT sync re-preview!
        self.assertIn("Directory of Associations promotion filter", self.admin.get("/sources").get_data(as_text=True))
        ok_policy = self._post(
            "/sources/directory/policy",
            types="International, National, State",
            min_members="1000",
            include="business, trade, association, health, medicine, education, science",
            exclude="sports, club, hobby, recreation, student, youth",
        )
        self.assertEqual(ok_policy.status_code, 303)
        self.assertIn("Policy changed - recalculate preview", self.admin.get("/sources").get_data(as_text=True))
        run_html = self.admin.get(run_path).get_data(as_text=True)
        self.assertIn("Effective Directory promotion policy", run_html)
        self.assertIn("Directory promotion rules changed since this preview.", run_html)
        self.assertNotIn('name="min_members"', run_html)

        with closing(connect(self.database, read_only=True)) as connection:
            admin_id = connection.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()["id"]
            audit_rows = connection.execute(
                "SELECT action, actor_id, details FROM audit_events WHERE action = 'source_policy_changed' ORDER BY id DESC",
            ).fetchall()
            self.assertEqual(len(audit_rows), audit_before + 1)
            self.assertEqual(audit_rows[0]["actor_id"], admin_id)
            audit_details = json.loads(audit_rows[0]["details"])
            self.assertEqual(audit_details["source"], "directory")
            saved_policy = json.loads(
                connection.execute(
                    "SELECT policy_json FROM source_promotion_policies WHERE source_slug = 'directory'",
                ).fetchone()["policy_json"],
            )
            self.assertIn("science", saved_policy["include"])
            self.assertEqual(
                connection.execute("SELECT preview_stale FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone()[0],
                1,
            )
            # Raw rows are NOT synchronously re-previewed during the policy POST.
            before_repreview = [
                (r["row_number"], r["status"])
                for r in connection.execute(
                    "SELECT row_number, status FROM raw_records WHERE run_id = ? ORDER BY row_number",
                    (run_id,),
                ).fetchall()
            ]
            self.assertEqual(before_repreview, [(1, "imported"), (2, "filtered"), (3, "filtered")])

        # Explicit Recalculate preview on the run refreshes counts and clears preview_stale.
        self.assertEqual(self._post(run_path + "/preview").status_code, 303)

        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(
                connection.execute("SELECT preview_stale FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone()[0],
                0,
            )
            reeval_rows = [
                (r["row_number"], r["status"], r["preview_category"])
                for r in connection.execute(
                    "SELECT row_number, status, preview_category FROM raw_records WHERE run_id = ? ORDER BY row_number",
                    (run_id,),
                ).fetchall()
            ]
            # Row 1 stays locked as 'imported'; Row 2 promotes to 'merge' (matching Cvent); Row 3 stays 'filtered'.
            self.assertEqual(reeval_rows, [(1, "imported", "new"), (2, "merge", "merge"), (3, "filtered", "filtered")])

        # 6. Queue & run the same run_id again: Row 1 is protected (no duplicate), Row 2 merges safely into Cvent account!
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)

        with closing(connect(self.database, read_only=True)) as connection:
            final_statuses = [
                (r["row_number"], r["status"])
                for r in connection.execute(
                    "SELECT row_number, status FROM raw_records WHERE run_id = ? ORDER BY row_number",
                    (run_id,),
                ).fetchall()
            ]
            self.assertEqual(final_statuses, [(1, "imported"), (2, "imported"), (3, "filtered")])
            # Row 1 produced exactly 1 account.
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM accounts WHERE domain = 'phase3-med-initial.example'",
                ).fetchone()[0],
                1,
            )
            # Cvent account kept its owner, manual University override, Cvent source record, and gained Directory attributes.
            protected = connection.execute(
                "SELECT id, name, organization_type, type_rule FROM accounts WHERE id = ?",
                (cvent_id,),
            ).fetchone()
            work_owner = connection.execute(
                "SELECT owner_id FROM account_work WHERE account_id = ?",
                (cvent_id,),
            ).fetchone()
            self.assertEqual(work_owner["owner_id"], riya_id)
            self.assertEqual(protected["organization_type"], "University")
            self.assertEqual(protected["type_rule"], "manual")
            cvent_ev = connection.execute(
                "SELECT external_id FROM imported_source_evidence WHERE account_id = ? AND source_slug = 'cvent'",
                (cvent_id,),
            ).fetchall()
            self.assertEqual([r["external_id"] for r in cvent_ev], ["cv-phase3-sci-1"])
            dir_ev = connection.execute(
                "SELECT external_id FROM imported_source_evidence WHERE account_id = ? AND source_slug = 'directory'",
                (cvent_id,),
            ).fetchall()
            self.assertEqual([r["external_id"] for r in dir_ev], ["72222222-2222-4222-8222-222222222222"])
            dir_attrs = {
                row["header"]: json.loads(row["value_json"])
                for row in connection.execute(
                    "SELECT header, value_json FROM account_attributes WHERE account_id = ? AND source_slug = 'directory'",
                    (cvent_id,),
                ).fetchall()
            }
            self.assertEqual(dir_attrs["directory_category"], "Science")
            self.assertIsNone(
                connection.execute("SELECT id FROM accounts WHERE domain = 'small-legal.example'").fetchone(),
            )

        # 7. Tightening policy afterward does NOT un-promote or delete already imported records or accounts.
        self.assertEqual(
            self._post(
                "/sources/directory/policy",
                types="National",
                min_members="10000",
                include="aerospace-only",
                exclude="clubs",
            ).status_code,
            303,
        )
        with closing(connect(self.database, read_only=True)) as connection:
            tightened_statuses = [
                (r["row_number"], r["status"])
                for r in connection.execute(
                    "SELECT row_number, status FROM raw_records WHERE run_id = ? ORDER BY row_number",
                    (run_id,),
                ).fetchall()
            ]
            self.assertEqual(tightened_statuses, [(1, "imported"), (2, "imported"), (3, "filtered")])
            self.assertIsNotNone(
                connection.execute(
                    "SELECT id FROM accounts WHERE domain = 'phase3-med-initial.example'",
                ).fetchone(),
            )

    def test_phase4_mutually_exclusive_counts_sources_card_reconciliation_and_preview_labels(self):
        with closing(connect(self.database)) as connection, connection:
            from ingest_store import SourceStore

            store = SourceStore(connection)
            store.create_account("Existing National Health Org", "existing-dir.example", "Association")
            connection.execute(
                """
                INSERT INTO suppression(kind, value, reason, source, reason_note, created_at)
                VALUES ('domain', 'blocked-p4.example', 'open_deal', 'hubspot', 'Open deal in HubSpot',
                        '2026-12-16T00:00:00+00:00')
                """,
            )
            before_accounts = connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]

        records = [
            {
                "name": "Fresh National Med Guild",
                "type": "National",
                "category": "Medicine",
                "member_count": "1,000-4,999",
                "website": "http://fresh-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={81111111-1111-4111-8111-111111111111}",
            },
            {
                "name": "Existing National Health Org",
                "type": "National",
                "category": "Health / Medical",
                "member_count": "2,000",
                "website": "http://existing-dir.example",
                "source_url": "https://directoryofassociations.com/view/?di={82222222-2222-4222-8222-222222222222}",
            },
            {
                "name": "Low Count Med Assoc",
                "type": "National",
                "category": "Medicine",
                "member_count": "500",
                "website": "http://low-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={83333333-3333-4333-8333-833333333333}",
            },
            {
                "name": "Blocked Med Assoc",
                "type": "National",
                "category": "Medicine",
                "member_count": "3,000",
                "website": "http://blocked-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={84444444-4444-4444-8444-444444444444}",
            },
            {
                "name": "No Website Med Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "3,000",
                "website": "",
                "source_url": "https://directoryofassociations.com/view/?di={85555555-5555-4555-8555-555555555555}",
            },
            {
                "name": "Bad GUID Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "3,000",
                "website": "http://bad-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di=bad",
            },
            {
                "name": "Duplicate Fresh Org",
                "type": "National",
                "category": "Medicine",
                "member_count": "3,000",
                "website": "http://dup-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={81111111-1111-4111-8111-111111111111}",
            },
            {
                "name": "Science Later Assoc",
                "type": "National",
                "category": "Science",
                "member_count": "2,500",
                "website": "http://science-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={86666666-6666-4666-8666-666666666666}",
            },
        ]
        staged = self._upload_json("phase4-counts.json", records)
        self.assertEqual(staged.status_code, 303)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])

        import source_ops
        with closing(connect(self.database, read_only=True)) as connection:
            config = source_ops.file_upload_config(connection, run_id)
        post_data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
        post_data.update({
            "default_organization_type": config["defaults"].get("organization_type", ""),
            "keep_columns": config["keep_columns"],
        })
        self.assertEqual(self._post(run_path + "/mapping", **post_data).status_code, 303)

        # Preview labels for review, invalid, suppressed, and duplicate samples must NOT show "(filtered out)".
        preview_html = self.admin.get(run_path).get_data(as_text=True)
        for sample_label, name_marker in (
            ("Duplicate sample", "Duplicate Fresh Org"),
            ("Invalid sample", "Bad GUID Org"),
            ("Review sample", "No Website Med Org"),
            ("Suppressed sample", "Blocked Med Assoc"),
        ):
            self.assertIn(sample_label, preview_html)
            snippet = preview_html.split(f"<summary>{sample_label}</summary>", 1)[1].split("</details>", 1)[0]
            self.assertIn(name_marker, snippet)
            self.assertNotIn("(filtered out)", snippet)

        # Sources Directory card shows awaiting counts while zero accounts exist yet.
        sources_before = self.admin.get("/sources").get_data(as_text=True)
        self.assertIn("8 staged · 0 promoted · 0 merged with existing · 1 suppressed · 7 not promoted", sources_before)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts").fetchone()[0], before_accounts)

        # Promote run 1 and verify persisted mutually exclusive outcomes & counts.
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database, read_only=True)) as connection:
            outcomes = [
                (r["row_number"], r["outcome"])
                for r in connection.execute(
                    "SELECT row_number, outcome FROM raw_records WHERE run_id = ? ORDER BY row_number",
                    (run_id,),
                ).fetchall()
            ]
            self.assertEqual(outcomes, [
                (1, "created"),
                (2, "merged"),
                (3, "filtered"),
                (4, "suppressed"),
                (5, "review"),
                (6, "invalid"),
                (7, "duplicate"),
                (8, "filtered"),
            ])
            run_counts = connection.execute(
                "SELECT staged_count, created_count, merged_count, imported_count, skipped_count FROM file_upload_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            self.assertEqual(
                (run_counts["staged_count"], run_counts["created_count"], run_counts["merged_count"],
                 run_counts["imported_count"], run_counts["skipped_count"]),
                (8, 1, 1, 2, 6),
            )
            from source_run_store import SqlSourceRuns
            latest = SqlSourceRuns(connection).latest_source_run_summary("directory")
            self.assertEqual(latest["staged"], 8)
            self.assertEqual(latest["created"], 1)
            self.assertEqual(latest["merged"], 1)
            self.assertEqual(latest["unchanged"], 0)
            self.assertEqual(latest["suppressed"], 1)
            self.assertEqual(latest["not_promoted"], 5)
            self.assertEqual(
                latest["created"] + latest["merged"] + latest["unchanged"] + latest["suppressed"] + latest["not_promoted"],
                latest["staged"],
            )

        sources_after = self.admin.get("/sources").get_data(as_text=True)
        self.assertIn(
            f"Latest run #{run_id} (phase4-counts.json - Partial): 8 staged · 1 promoted · 1 merged with existing · 1 suppressed · 5 not promoted (2 filtered, 1 duplicate, 1 invalid, 1 review)",
            sources_after,
        )

        # Admin policy update adds 'science': marks run stale without sync row scan or auto-promotion!
        self.assertEqual(
            self._post(
                "/sources/directory/policy",
                types="International, National, State",
                min_members="1000",
                include="business, trade, association, health, medicine, education, science",
                exclude="club, clubs, hobby",
            ).status_code,
            303,
        )
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertIsNone(
                connection.execute("SELECT id FROM accounts WHERE domain = 'science-p4.example'").fetchone(),
            )
            self.assertEqual(
                connection.execute("SELECT preview_stale FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone()[0],
                1,
            )
        self.assertIn("Policy changed - recalculate preview", self.admin.get("/sources").get_data(as_text=True))

        # Stale preview blocks direct confirmation (409) without recalculating or queueing promotion.
        stale_html = self.admin.get(run_path).get_data(as_text=True)
        self.assertIn("disabled>Retry or promote selected rows</button>", stale_html)
        stale_confirm = self._post(run_path + "/queue")
        self.assertEqual(stale_confirm.status_code, 409)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(
                connection.execute("SELECT preview_stale FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute("SELECT state FROM source_runs WHERE id = ?", (run_id,)).fetchone()[0],
                "partial",
            )
            self.assertIsNone(
                connection.execute("SELECT id FROM accounts WHERE domain = 'science-p4.example'").fetchone(),
            )

        # Recalculating preview updates row 8 to 'new' and still requires explicit confirmation before promoting.
        self.assertEqual(self._post(run_path + "/preview").status_code, 303)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertIsNone(
                connection.execute("SELECT id FROM accounts WHERE domain = 'science-p4.example'").fetchone(),
            )
            row8 = connection.execute(
                "SELECT status, outcome FROM raw_records WHERE run_id = ? AND row_number = 8",
                (run_id,),
            ).fetchone()
            self.assertEqual((row8["status"], row8["outcome"]), ("new", ""))
            self.assertIsNone(self._run())
        self.assertIn("1 awaiting confirmation", self.admin.get("/sources").get_data(as_text=True))

        # Explicit Admin confirmation queues and promotes row 8 while keeping rows 1 & 2 intact.
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertIsNotNone(
                connection.execute("SELECT id FROM accounts WHERE domain = 'science-p4.example'").fetchone(),
            )
            run_counts2 = connection.execute(
                "SELECT created_count, merged_count, imported_count, skipped_count FROM file_upload_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            self.assertEqual(
                (run_counts2["created_count"], run_counts2["merged_count"],
                 run_counts2["imported_count"], run_counts2["skipped_count"]),
                (2, 1, 3, 5),
            )

    def test_phase4_cvent_merge_preservation_better_members_and_account_page_parity(self):
        from crm_core.ingest import evaluate_saved
        from ingest_store import SourceStore
        from workflow_store import transaction

        with closing(connect(self.database)) as connection, transaction(connection):
            store = SourceStore(connection)
            # Realistic Cvent account A with saved event, SDR owner, sales call + follow-up task, and NO member count/country.
            self.assertEqual(
                evaluate_saved(
                    store,
                    "cvent",
                    {
                        "source_id": "evt-hfma-p4-1",
                        "source_url": "https://events.cvent.com/evt-hfma-p4-1",
                        "source_file": "cvent.json",
                        "domain": "hfma-p4.example",
                        "duplicate": False,
                        "shared_domain": False,
                        "error": None,
                        "reason": None,
                        "details": {
                            "organizer_company": "Healthcare Financial Management Association",
                            "organizer_domain": "hfma-p4.example",
                            "client_domain": "",
                            "event_name": "HFMA Annual Summit",
                            "start_date_iso": "2027-06-10",
                            "country": "",
                        },
                        "raw": {"organizer_company": "Healthcare Financial Management Association"},
                    },
                    {},
                    promote=True,
                )[0],
                "imported",
            )
            admin_id = connection.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()["id"]
            riya_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()["id"]
            cvent_acct = connection.execute(
                "SELECT id, organization_type FROM accounts WHERE domain = 'hfma-p4.example'",
            ).fetchone()
            cvent_id = cvent_acct["id"]
            cvent_prev_type = cvent_acct["organization_type"]
            connection.execute(
                "INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'working') ON CONFLICT(account_id) DO UPDATE SET owner_id = excluded.owner_id, stage = excluded.stage",
                (cvent_id, riya_id),
            )
            connection.execute(
                """
                INSERT INTO activities(account_id, actor_id, channel, outcome, direction, note, occurred_at, source)
                VALUES (?, ?, 'call', 'connected', 'outbound', 'Spoke with events team about registration', '2026-12-16T09:00:00+00:00', 'manual')
                """,
                (cvent_id, riya_id),
            )
            connection.execute(
                """
                INSERT INTO tasks(account_id, owner_id, title, due_on, status, kind, created_at, created_by)
                VALUES (?, ?, 'Send HFMA deck', '2026-12-18', 'open', 'email', '2026-12-16T09:05:00+00:00', ?)
                """,
                (cvent_id, riya_id, admin_id),
            )

        self.assertEqual(
            self._post(
                f"/accounts/{cvent_id}/organization-type",
                previous_type=cvent_prev_type,
                organization_type="University",
            ).status_code,
            303,
        )

        # Existing account B has an exact verified member figure (2,500) from CSV upload that must beat a range lower bound.
        csv_run_path = self._post(
            "/sources/upload",
            source_slug="upload",
            source_file=(
                io.BytesIO(
                    b"Organization Name,Website,Members,Platform\n"
                    b"Exact Members Guild,exact-members-p4.example,2500,Eventbrite\n",
                ),
                "exact-members.csv",
            ),
        ).location
        csv_run_id = int(csv_run_path.rsplit("/", 1)[-1])
        self.assertEqual(
            self._post(
                csv_run_path + "/mapping",
                mapping_name="Organization Name",
                mapping_domain="Website",
                mapping_members="Members",
                mapping_platform="Platform",
                default_organization_type="",
                default_region="",
                default_platform="unknown",
            ).status_code,
            303,
        )
        self.assertEqual(self._post(csv_run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), csv_run_id)

        # Upload Directory JSON covering: A (Cvent merge w/ range), B (better members preserved), C (new association w/ unknown platform).
        records = [
            {
                "name": "Healthcare Financial Management Association",
                "type": "National",
                "category": "Finance",
                "member_count": "1,000-4,999",
                "country": "United States",
                "state_code": "IL",
                "address": "3 Westbrook Corporate Center, Westchester, IL 60154, USA",
                "contact_person": "Lee Case",
                "contact_title": "VP Events",
                "phone": "708-555-0100",
                "website": "https://www.hfma-p4.example/events",
                "source_url": "https://directoryofassociations.com/view/?di={91111111-1111-4111-8111-111111111111}",
            },
            {
                "name": "Exact Members Guild",
                "type": "National",
                "category": "Business",
                "member_count": "1,000-4,999",
                "country": "United States",
                "state_code": "NY",
                "website": "https://exact-members-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={92222222-2222-4222-8222-222222222222}",
            },
            {
                "name": "Brand New Association P4",
                "type": "International",
                "category": "Education",
                "member_count": "5,000+",
                "country": "Canada",
                "state_code": "ON",
                "website": "https://new-assoc-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={93333333-3333-4333-8333-333333333333}",
            },
        ]
        staged = self._upload_json("phase4-merges.json", records)
        run_path = staged.location
        run_id = int(run_path.rsplit("/", 1)[-1])
        import source_ops
        with closing(connect(self.database, read_only=True)) as connection:
            config = source_ops.file_upload_config(connection, run_id)
        post_data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
        post_data.update({
            "default_organization_type": config["defaults"].get("organization_type", ""),
            "keep_columns": config["keep_columns"],
        })
        self.assertEqual(self._post(run_path + "/mapping", **post_data).status_code, 303)
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)
        self.assertEqual(self._run(), run_id)

        with closing(connect(self.database, read_only=True)) as connection:
            # 1. Cvent Account A merged cleanly without duplicate accounts, preserving Cvent/owner/activities/tasks/manual lock.
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts WHERE root_domain = 'hfma-p4.example'").fetchone()[0], 1)
            acct_a = connection.execute("SELECT * FROM accounts WHERE id = ?", (cvent_id,)).fetchone()
            self.assertEqual((acct_a["organization_type"], acct_a["type_rule"]), ("University", "manual"))
            self.assertEqual((acct_a["platform"], acct_a["platform_confidence"]), ("cvent", "confirmed"))
            self.assertEqual(acct_a["next_event_date"], "2027-06-10")
            self.assertEqual(acct_a["country"], "United States")
            self.assertEqual(acct_a["region"], "US")
            self.assertEqual(acct_a["members"], 1000)
            work_row = connection.execute("SELECT owner_id, stage FROM account_work WHERE account_id = ?", (cvent_id,)).fetchone()
            self.assertEqual((work_row["owner_id"], work_row["stage"]), (riya_id, "working"))
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM activities WHERE account_id = ?", (cvent_id,)).fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM tasks WHERE account_id = ?", (cvent_id,)).fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM source_records WHERE account_id = ? AND source = 'cvent'", (cvent_id,)).fetchone()[0], 1)

            # 2. Existing Account B preserved exact 2500 members over range lower bound 1000 and kept detected Eventbrite.
            acct_b = connection.execute("SELECT * FROM accounts WHERE root_domain = 'exact-members-p4.example'").fetchone()
            self.assertEqual(acct_b["members"], 2500)
            self.assertEqual((acct_b["platform"], acct_b["platform_detail"]), ("other_detected", "Eventbrite"))

            # 3. Brand new Account C gets Association, platform unknown, lower bound 5000, Canada/Other.
            acct_c = connection.execute("SELECT * FROM accounts WHERE root_domain = 'new-assoc-p4.example'").fetchone()
            self.assertEqual(acct_c["organization_type"], "Association")
            self.assertEqual((acct_c["platform"], acct_c["platform_confidence"]), ("unknown", "unknown"))
            self.assertEqual((acct_c["members"], acct_c["country"], acct_c["region"]), (5000, "Canada", "Other"))

        # Verify Account page renders Directory upload under "Association details" (and API link works 200 OK).
        acct_a_html = self.admin.get(f"/accounts/{cvent_id}").get_data(as_text=True)
        self.assertIn("Association details", acct_a_html)
        self.assertIn("Healthcare Financial Management Association", acct_a_html)
        self.assertIn("Finance", acct_a_html)
        self.assertIn("1,000-4,999", acct_a_html)
        self.assertIn("Westchester, IL, United States", acct_a_html)
        self.assertIn("Lee Case", acct_a_html)
        self.assertIn("91111111-1111-4111-8111-111111111111", acct_a_html)
        self.assertNotIn("Additional source records", acct_a_html)
        api_listing = self.admin.get("/api/directory/91111111-1111-4111-8111-111111111111")
        self.assertEqual(api_listing.status_code, 200)
        self.assertEqual(api_listing.get_json()["account_id"], cvent_id)
        self.assertEqual(api_listing.get_json()["details"]["category"], "Finance")

    def test_phase4_reimport_idempotency_updates_existing_and_adds_new_without_duplicates(self):
        v1 = [
            {
                "name": "Alpha Reimport Med Assoc",
                "type": "National",
                "category": "Medicine",
                "member_count": "1,000-4,999",
                "phone": "111-1111",
                "website": "http://alpha-reimport-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={A1111111-1111-4111-8111-111111111111}",
            },
            {
                "name": "Beta Reimport Finance Guild",
                "type": "National",
                "category": "Finance",
                "member_count": "2,000",
                "phone": "222-2222",
                "website": "http://beta-reimport-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={A2222222-2222-4222-8222-222222222222}",
            },
        ]
        import source_ops
        def upload_and_run(filename, payload, *, duplicate_confirm=False):
            staged = self._upload_json(filename, payload)
            self.assertEqual(staged.status_code, 303)
            run_path = staged.location
            run_id = int(run_path.rsplit("/", 1)[-1])
            with closing(connect(self.database, read_only=True)) as connection:
                config = source_ops.file_upload_config(connection, run_id)
            post_data = {f"mapping_{field}": header for field, header in config["mapping"].items()}
            post_data.update({
                "default_organization_type": config["defaults"].get("organization_type", ""),
                "keep_columns": config["keep_columns"],
            })
            self.assertEqual(self._post(run_path + "/mapping", **post_data).status_code, 303)
            queue_data = {"allow_duplicate_file": "yes"} if duplicate_confirm else {}
            self.assertEqual(self._post(run_path + "/queue", **queue_data).status_code, 303)
            self.assertEqual(self._run(), run_id)
            return run_id

        run1 = upload_and_run("dir-v1.json", v1)
        run2 = upload_and_run("dir-v1-replay.json", v1, duplicate_confirm=True)

        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(
                [r["outcome"] for r in connection.execute("SELECT outcome FROM raw_records WHERE run_id = ? ORDER BY row_number", (run2,))],
                ["unchanged", "unchanged"],
            )
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts WHERE root_domain = 'alpha-reimport-p4.example'").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM accounts WHERE root_domain = 'beta-reimport-p4.example'").fetchone()[0], 1)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM imported_source_evidence WHERE source_slug = 'directory' AND external_id = 'A1111111-1111-4111-8111-111111111111'",
                ).fetchone()[0],
                1,
            )

        # v2 keeps row 1 unchanged, updates row 2 member_count + phone, and adds row 3.
        v2 = [
            dict(v1[0]),
            dict(v1[1], member_count="3,400", phone="222-9999"),
            {
                "name": "Gamma New Tech Assoc",
                "type": "National",
                "category": "Technology",
                "member_count": "1,500",
                "phone": "333-3333",
                "website": "http://gamma-reimport-p4.example",
                "source_url": "https://directoryofassociations.com/view/?di={A3333333-3333-4333-8333-333333333333}",
            },
        ]
        run3 = upload_and_run("dir-v2.json", v2)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(
                [r["outcome"] for r in connection.execute("SELECT outcome FROM raw_records WHERE run_id = ? ORDER BY row_number", (run3,))],
                ["unchanged", "merged", "created"],
            )
            beta = connection.execute("SELECT id, members FROM accounts WHERE root_domain = 'beta-reimport-p4.example'").fetchone()
            self.assertEqual(beta["members"], 3400)
            beta_phone = json.loads(
                connection.execute(
                    "SELECT value_json FROM account_attributes WHERE account_id = ? AND source_slug = 'directory' AND header = 'phone'",
                    (beta["id"],),
                ).fetchone()["value_json"],
            )
            self.assertEqual(beta_phone, "222-9999")
            self.assertIsNotNone(connection.execute("SELECT id FROM accounts WHERE root_domain = 'gamma-reimport-p4.example'").fetchone())
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM imported_source_evidence WHERE account_id = ?", (beta["id"],)).fetchone()[0], 1)

        sources_html = self.admin.get("/sources").get_data(as_text=True)
        self.assertIn(f"Latest run #{run3} (dir-v2.json - Complete): 3 staged · 1 promoted · 1 merged with existing · 1 unchanged · 0 suppressed · 0 not promoted", sources_html)
        for historical in ("dir-v1.json", "dir-v1-replay.json", "dir-v2.json"):
            self.assertIn(historical, sources_html)

    def test_phase4_pre_r402_additive_migration_preserves_existing_r401_records_on_double_init(self):
        from file_upload_store import initialize as initialize_file_upload
        from ingest_store import SourceStore
        from workflow_store import transaction

        with closing(connect(self.database)) as connection:
            with transaction(connection):
                account_id = SourceStore(connection).create_account(
                    "Legacy R401 Org", "legacy-r401-mig.example", "Association",
                )
                admin_id = connection.execute(
                    "SELECT id FROM users WHERE email = 'admin@example.test'",
                ).fetchone()["id"]
                connection.execute("DROP TABLE IF EXISTS raw_records")
                connection.execute("DROP TABLE IF EXISTS file_upload_runs")
                connection.execute("""
                    CREATE TABLE file_upload_runs (
                        run_id INTEGER PRIMARY KEY REFERENCES source_runs(id),
                        uploader_id INTEGER NOT NULL REFERENCES users(id),
                        content_sha256 TEXT NOT NULL,
                        sheet_name TEXT NOT NULL DEFAULT '',
                        headers_json TEXT NOT NULL,
                        mapping_json TEXT NOT NULL,
                        defaults_json TEXT NOT NULL,
                        keep_columns_json TEXT NOT NULL,
                        filters_json TEXT NOT NULL DEFAULT '[]',
                        preview_counts_json TEXT NOT NULL DEFAULT '{}',
                        preview_samples_json TEXT NOT NULL DEFAULT '{}',
                        duplicate_run_id INTEGER REFERENCES source_runs(id),
                        configured INTEGER NOT NULL DEFAULT 0 CHECK (configured IN (0, 1)),
                        confirmed INTEGER NOT NULL DEFAULT 0 CHECK (confirmed IN (0, 1)),
                        last_row INTEGER NOT NULL DEFAULT 0,
                        staged_count INTEGER NOT NULL DEFAULT 0,
                        selected_count INTEGER NOT NULL DEFAULT 0,
                        imported_count INTEGER NOT NULL DEFAULT 0,
                        skipped_count INTEGER NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    )
                """)
                connection.execute("""
                    CREATE TABLE raw_records (
                        run_id INTEGER NOT NULL REFERENCES file_upload_runs(run_id),
                        row_number INTEGER NOT NULL,
                        sheet_name TEXT NOT NULL DEFAULT '',
                        data_json TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'staged',
                        preview_category TEXT NOT NULL DEFAULT '',
                        detail TEXT NOT NULL DEFAULT '',
                        result TEXT NOT NULL DEFAULT 'staged',
                        PRIMARY KEY (run_id, row_number)
                    )
                """)
                old_upload_cols = {row[1] for row in connection.execute("PRAGMA table_info(file_upload_runs)")}
                old_raw_cols = {row[1] for row in connection.execute("PRAGMA table_info(raw_records)")}
                self.assertNotIn("created_count", old_upload_cols)
                self.assertNotIn("merged_count", old_upload_cols)
                self.assertNotIn("outcome", old_raw_cols)

                run_id = connection.execute("""
                    INSERT INTO source_runs (source_slug, input_name, trigger, state, queued_at)
                    VALUES ('upload', 'legacy-r401.csv', 'upload', 'partial', '2026-12-16T00:00:00+00:00')
                """).lastrowid
                connection.execute("""
                    INSERT INTO file_upload_runs (
                        run_id, uploader_id, content_sha256, sheet_name, headers_json, mapping_json,
                        defaults_json, keep_columns_json, filters_json, preview_counts_json, preview_samples_json,
                        configured, confirmed, last_row, staged_count, selected_count, imported_count, skipped_count,
                        updated_at
                    ) VALUES (?, ?, 'legacysha256', '', '["Organization Name","Website"]',
                              '{"domain":"Website","name":"Organization Name"}', '{}', '[]', '[]',
                              '{"new":2}', '{}', 1, 1, 2, 2, 1, 1, 1, '2026-12-16T00:01:00+00:00')
                """, (run_id, admin_id))
                row1_json = json.dumps({"Organization Name": "Legacy R401 Org", "Website": "legacy-r401-mig.example"})
                row2_json = json.dumps({"Organization Name": "Skipped Org", "Website": "skipped-mig.example"})
                connection.execute("""
                    INSERT INTO raw_records (run_id, row_number, sheet_name, data_json, status, preview_category, detail, result)
                    VALUES (?, 1, '', ?, 'imported', 'new', 'Linked to the organization.', 'imported'),
                           (?, 2, '', ?, 'filtered', 'new', 'Does not match the current promotion filters.', 'staged')
                """, (run_id, row1_json, run_id, row2_json))
                connection.execute("""
                    INSERT INTO account_sources (account_id, source_slug, source_id, run_id, row_number, sheet_name, observed_at)
                    VALUES (?, 'upload', 'legacy-src-1', ?, 1, '', '2026-12-16T00:01:00+00:00')
                """, (account_id, run_id))
                connection.execute("""
                    INSERT INTO account_attributes (account_id, source_slug, source_id, run_id, row_number, header, value_json, observed_at)
                    VALUES (?, 'upload', 'legacy-src-1', ?, 1, 'Notes', '"Legacy kept"', '2026-12-16T00:01:00+00:00')
                """, (account_id, run_id))
                connection.execute("""
                    INSERT INTO imported_source_evidence (source_slug, external_id, account_id, source_url, observed_at, payload_json)
                    VALUES ('upload', 'legacy-src-1', ?, '', '2026-12-16T00:01:00+00:00', '{"name":"Legacy R401 Org","_file_upload":true}')
                """, (account_id,))

            # Run R4-02 initialization twice against the pre-R4-02 schema containing real R4-01 records.
            initialize_file_upload(connection)
            first_run_row = dict(connection.execute("SELECT * FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone())
            first_raw_rows = [
                dict(r) for r in connection.execute(
                    "SELECT * FROM raw_records WHERE run_id = ? ORDER BY row_number", (run_id,),
                ).fetchall()
            ]
            initialize_file_upload(connection)
            second_run_row = dict(connection.execute("SELECT * FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone())
            second_raw_rows = [
                dict(r) for r in connection.execute(
                    "SELECT * FROM raw_records WHERE run_id = ? ORDER BY row_number", (run_id,),
                ).fetchall()
            ]

            new_upload_cols = {row[1] for row in connection.execute("PRAGMA table_info(file_upload_runs)")}
            new_raw_cols = {row[1] for row in connection.execute("PRAGMA table_info(raw_records)")}
            self.assertTrue({"created_count", "merged_count"} <= new_upload_cols)
            self.assertIn("outcome", new_raw_cols)
            self.assertEqual(first_run_row, second_run_row)
            self.assertEqual(first_raw_rows, second_raw_rows)
            self.assertEqual(
                (first_run_row["content_sha256"], first_run_row["staged_count"], first_run_row["imported_count"],
                 first_run_row["created_count"], first_run_row["merged_count"], first_run_row["skipped_count"]),
                ("legacysha256", 2, 1, 0, 0, 1),
            )
            self.assertEqual([(r["row_number"], r["status"], r["result"], r["outcome"]) for r in first_raw_rows], [
                (1, "imported", "imported", ""),
                (2, "filtered", "staged", ""),
            ])
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM account_sources WHERE run_id = ?", (run_id,)).fetchone()[0], 1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM account_attributes WHERE run_id = ?", (run_id,)).fetchone()[0], 1,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM imported_source_evidence WHERE external_id = 'legacy-src-1'").fetchone()[0], 1,
            )

        sources_page = self.admin.get("/sources")
        self.assertEqual(sources_page.status_code, 200)
        self.assertIn("legacy-r401.csv", sources_page.get_data(as_text=True))
        run_page = self.admin.get(f"/sources/runs/{run_id}")
        self.assertEqual(run_page.status_code, 200)
        self.assertIn("Legacy R401 Org", run_page.get_data(as_text=True))

    def test_confirmed_directory_policy_snapshot_survives_mid_run_policy_change(self):
        # Set policy A (includes 'science') and upload + preview + confirm a Directory JSON run.
        self.assertEqual(
            self._post(
                "/sources/directory/policy",
                types="International, National, State",
                min_members="1000",
                include="science",
                exclude="club",
            ).status_code,
            303,
        )
        rows = [{
            "name": "Snapshot Science Association",
            "website": "https://snapshot-science.example",
            "type": "National",
            "category": "Science",
            "members": "5000",
            "country": "US",
            "source_url": "https://directoryofassociations.com/view.cfm?di=99999999-1111-1111-1111-111111111111",
        }]
        upload = self._upload_json("snapshot-dir.json", rows, source_slug="directory")
        self.assertEqual(upload.status_code, 303)
        run_path = upload.location
        run_id = int(run_path.rsplit("/", 1)[1])
        self.assertEqual(
            self._post(
                run_path + "/mapping",
                mapping_name="name",
                mapping_domain="website",
                mapping_source_id="source_url",
                mapping_members="members",
                mapping_country="country",
                keep_columns=["type", "category"],
            ).status_code,
            303,
        )
        self.assertEqual(self._post(run_path + "/queue").status_code, 303)

        # Admin tightens global policy to B (removes 'science') AFTER confirmation while run is queued.
        self.assertEqual(
            self._post(
                "/sources/directory/policy",
                types="International, National, State",
                min_members="1000",
                include="medical",
                exclude="club",
            ).status_code,
            303,
        )

        # Worker finishes using the confirmed policy A snapshot, not live policy B.
        self.assertEqual(self._run(), run_id)
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertIsNotNone(
                connection.execute("SELECT id FROM accounts WHERE domain = 'snapshot-science.example'").fetchone(),
            )


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run R4-02 PostgreSQL tests.")
class PostgresDirectoryR402Test(PostgresDatabase, DirectoryR402Test):
    def _init_app(self):
        from app import create_app

        self.database = self.database_target()
        write_demo_fixtures(self.directory)
        import_snapshot(self.database, ACCOUNTS, [])
        self.app = create_app(self.database, demo=True)
        self.app.config.update(
            TESTING=True,
            SOURCE_CONNECTORS=configured_saved_exports(cvent_dir=self.directory, directory_dir=self.directory),
        )
        self.admin = self.app.test_client()
        self._login(self.admin, "admin")
