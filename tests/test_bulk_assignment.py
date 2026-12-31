import re
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier, Thread
from unittest.mock import patch
from uuid import uuid4

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import DEMO_PASSWORD, audit, timestamp


class BulkAssignmentTest(unittest.TestCase):
    def database_target(self):
        self.folder = Path(__file__).resolve().parents[1] / "instance" / f"bulk-assignment-test-{uuid4().hex}"
        self.folder.mkdir(parents=True)
        self.addCleanup(self.remove_files)
        return self.folder / "test.sqlite3"

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: datetime(2026, 11, 20, 12, tzinfo=timezone.utc))
        with closing(connect(self.database)) as connection, connection:
            self.users = dict(connection.execute("SELECT email, id FROM users"))
            self.both = self.add_account(connection, "Alpine Society", ("cvent", "directory"))
            self.directory = self.add_account(connection, "Boreal Institute", ("directory",))
            self.cvent = self.add_account(connection, "Coastal Events", ("cvent",), organization_type="Corporate")
            self.other = self.add_account(connection, "Desert Network", ())
            connection.execute("""
                INSERT INTO imported_source_evidence
                    (source_slug, external_id, account_id, source_url, observed_at, payload_json)
                VALUES ('upload', 'other-reference', ?, '', '2026-11-20', '{}')
            """, (self.other,))
            connection.execute("""
                INSERT INTO ingest_sources(slug, name, adapter) VALUES ('partner', 'Partner Directory', 'external')
            """)
            connection.execute("""
                INSERT INTO imported_source_evidence
                    (source_slug, external_id, account_id, source_url, observed_at, payload_json)
                VALUES ('partner', 'partner-reference', ?, '', '2026-11-20', '{}')
            """, (self.other,))
            connection.execute("""
                INSERT INTO qualifications(account_id, score, signals, observed_at)
                VALUES (?, 72, '[]', '2026-11-20')
            """, (self.directory,))
            for index in range(25):
                self.add_account(connection, f"Extra Organization {index:02}", ("directory",))

    def remove_files(self):
        for path in self.folder.iterdir():
            path.unlink()
        self.folder.rmdir()

    def add_account(self, connection, name, sources, *, organization_type="Association"):
        identity = name.lower().replace(" ", "-")
        account_id = connection.execute("""
            INSERT INTO accounts(identity_key, name, domain, organization_type)
            VALUES (?, ?, ?, ?)
        """, (identity, name, f"{identity}.example", organization_type)).lastrowid
        for source in sources:
            connection.execute("""
                INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                VALUES (?, ?, '', 'test', ?, '{}', '{}')
            """, (source, identity, account_id))
        return account_id

    def sign_in(self, name):
        client = self.app.test_client()
        token = self.csrf(client.get("/login"))
        response = client.post("/login", data={
            "email": f"{name}@example.test", "password": DEMO_PASSWORD, "csrf_token": token,
        })
        self.assertEqual(response.status_code, 303)
        return client

    def csrf(self, response):
        self.assertEqual(response.status_code, 200)
        return re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True))[1]

    def selections(self, response, field="account"):
        self.assertEqual(response.status_code, 200)
        return re.findall(rf'name="{field}" value="([0-9]+:[0-9]+)"', response.get_data(as_text=True))

    def owner(self, account_id):
        with closing(connect(self.database, read_only=True)) as connection:
            row = connection.execute("SELECT owner_id FROM account_work WHERE account_id = ?", (account_id,)).fetchone()
            return row["owner_id"] if row else None

    def test_r111_accounts_use_fit_then_event_date_order(self):
        manager = self.sign_in("manager")
        with closing(connect(self.database)) as db, db:
            for account, day in ((self.directory, "2027-05-20"), (self.cvent, "2027-04-20")):
                db.execute("UPDATE accounts SET next_event_date = ?, facts_as_of = '2026-11-20' WHERE id = ?",
                           (day, account))
            db.execute("""
                INSERT INTO qualifications(account_id, score, signals, observed_at)
                VALUES (?, 72, '[]', '2026-11-20')
            """, (self.cvent,))
        page = manager.get("/assignment?filter=all")
        self.assertEqual(self.selections(page)[:2], [f"{self.cvent}:0", f"{self.directory}:0"])
        self.assertIn(b"<h1>Accounts</h1>", page.data)
        self.assertIn(b"Nunify Outbound", page.data)
        for label in (b"Events per year", b"Members", b"Leads unlocked / total"):
            self.assertIn(label, page.data)

    def test_r211_qualified_pool_combines_region_platform_event_and_fit_range(self):
        manager = self.sign_in("manager")
        with closing(connect(self.database)) as db, db:
            for account, region in ((self.directory, "Europe"), (self.cvent, "US"), (self.both, "Europe")):
                db.execute("INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')", (account,))
                db.execute("""UPDATE accounts SET region = ?, platform = 'cvent', next_event_date = '2027-05-20',
                    facts_as_of = '2026-11-20' WHERE id = ?""", (region, account))
            db.execute("INSERT INTO qualifications(account_id, score, signals, observed_at) VALUES (?, 75, '[]', '2026-11-20')",
                       (self.cvent,))
        query = "filter=qualified_unassigned&region=Europe&platform=cvent&event_window=4-9&score_min=70&score_max=80"
        response = manager.get(f"/assignment?{query}")
        self.assertEqual(self.selections(response), [f"{self.directory}:0"])
        self.assertIn(b'name="region"', response.data)
        self.assertIn(b'region=Europe', response.data)

    def test_r211_first_load_is_the_qualified_unassigned_pool(self):
        manager = self.sign_in("manager")
        with closing(connect(self.database)) as db, db:
            from growth_store import SqlGrowthStore
            rules = SqlGrowthStore(db).rules()
            rules["scoring_enabled"] = True
            SqlGrowthStore(db).save_rules(rules)
            db.execute("INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')", (self.directory,))
            db.execute("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'qualified')",
                       (self.cvent, self.users["riya@example.test"]))

        response = manager.get("/assignment")
        self.assertEqual(self.selections(response), [f"{self.directory}:0"])
        self.assertIn(b'<option value="qualified_unassigned" selected>', response.data)
        html = response.get_data(as_text=True)
        self.assertLess(html.index('id="assignments-heading"'), html.index('id="workload-heading"'))

    def test_r211_assignment_history_closes_the_old_period_and_retries_once(self):
        manager = self.sign_in("manager")
        actor = self.users["manager@example.test"]
        riya, jordan = self.users["riya@example.test"], self.users["jordan@example.test"]
        token = self.csrf(manager.get("/assignment"))
        for revision, owner in ((0, riya), (1, jordan), (2, jordan)):
            response = manager.post(f"/assignment/{self.directory}", data={"csrf_token": token, "owner_id": owner,
                                                                            "revision": revision})
            self.assertEqual(response.status_code, 303)
        with closing(connect(self.database, read_only=True)) as db:
            rows = db.execute("""SELECT user_id, assigned_by, assigned_at, ended_at FROM assignments
                              WHERE account_id = ? ORDER BY id""", (self.directory,)).fetchall()
        self.assertEqual([(row["user_id"], row["assigned_by"]) for row in rows], [(riya, actor), (jordan, actor)])
        self.assertEqual(rows[0]["ended_at"], rows[1]["assigned_at"])
        self.assertIsNone(rows[1]["ended_at"])

    def test_r211_owner_period_backfill_retries_without_rewriting_history(self):
        first = datetime(2026, 11, 19, 3, tzinfo=timezone.utc)
        second = datetime(2026, 11, 20, 4, tzinfo=timezone.utc)
        owner, replacement = self.users["riya@example.test"], self.users["jordan@example.test"]
        actor = self.users["manager@example.test"]
        with closing(connect(self.database)) as db, db:
            db.execute("DROP TABLE assignments")
            db.execute("DELETE FROM workflow_settings WHERE key = 'assignment_history_v1'")
            db.execute("INSERT INTO account_work(account_id, owner_id, assigned_at) VALUES (?, ?, ?)",
                       (self.directory, replacement, timestamp(second)))
            db.execute("INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)", (self.cvent, owner))
            audit(db, actor, self.directory, "assignment", {"owner_id": owner}, first)
            audit(db, actor, self.directory, "assignment", {"owner_id": replacement}, second)

        expected = [(owner, actor, timestamp(first), timestamp(second)),
                    (replacement, actor, timestamp(second), None)]
        for _ in range(2):
            create_app(self.database, demo=True)
            with closing(connect(self.database, read_only=True)) as db:
                rows = db.execute("""SELECT user_id, assigned_by, assigned_at, ended_at FROM assignments
                                     WHERE account_id = ? ORDER BY id""", (self.directory,)).fetchall()
                unrecorded = db.execute("""SELECT user_id, assigned_by, assigned_at, ended_at FROM assignments
                                          WHERE account_id = ?""", (self.cvent,)).fetchone()
            self.assertEqual(list(map(tuple, rows)), expected)
            self.assertEqual(tuple(unrecorded), (owner, None, None, None))

    def test_r211_manager_allocates_twenty_qualified_accounts_by_region(self):
        manager = self.sign_in("manager")
        riya, jordan = self.users["riya@example.test"], self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, db:
            accounts = [row[0] for row in db.execute("SELECT id FROM accounts WHERE name LIKE 'Extra Organization%' ORDER BY id")]
            for index, account in enumerate(accounts):
                db.execute("UPDATE accounts SET region = ? WHERE id = ?", ("Europe" if index < 20 else "US", account))
                db.execute("INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')", (account,))
        path = "/assignment?filter=qualified_unassigned&region=Europe&org_type=Association"
        page = manager.get(path)
        selection = self.selections(page)
        self.assertEqual([int(item.split(":")[0]) for item in selection], accounts[:20])
        token = self.csrf(page)
        route = path.replace("/assignment?", "/assignment/round-robin?", 1)
        preview = manager.post(route, data={"csrf_token": token, "account": selection,
                                            "rep_id": [riya, jordan], "cap": 10})
        self.assertEqual(preview.status_code, 200)
        allocation = re.search(rb'name="allocation" value="([^"]+)"', preview.data)[1].decode()
        self.assertEqual(manager.post(route, data={"csrf_token": token, "allocation": allocation}).status_code, 303)
        with closing(connect(self.database, read_only=True)) as db:
            periods = db.execute("SELECT user_id, COUNT(*) FROM assignments GROUP BY user_id ORDER BY user_id").fetchall()
        self.assertEqual(dict(periods), {riya: 10, jordan: 10})
        self.assertTrue(all(self.owner(account) is None for account in accounts[20:]))

    def test_r211_round_robin_rechecks_qualified_region_and_type_at_confirmation(self):
        manager = self.sign_in("manager")
        riya, jordan = self.users["riya@example.test"], self.users["jordan@example.test"]
        with closing(connect(self.database)) as db, db:
            db.execute("INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')", (self.directory,))
            db.execute("UPDATE accounts SET region = 'Europe' WHERE id = ?", (self.directory,))
            db.execute("INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')", (self.cvent,))
            db.execute("UPDATE accounts SET region = 'US' WHERE id = ?", (self.cvent,))

        route = "/assignment/round-robin?filter=qualified_unassigned&region=Europe&org_type=Association"
        token = self.csrf(manager.get("/assignment?filter=qualified_unassigned&region=Europe&org_type=Association"))
        for selection in (f"{self.both}:0", f"{self.cvent}:0"):
            response = manager.post(route, data={
                "csrf_token": token, "account": selection, "rep_id": [riya, jordan], "cap": 10,
            })
            self.assertEqual(response.status_code, 409)

        preview = manager.post(route, data={
            "csrf_token": token, "account": f"{self.directory}:0", "rep_id": [riya, jordan], "cap": 10,
        })
        self.assertEqual(preview.status_code, 200)
        allocation = re.search(rb'name="allocation" value="([^"]+)"', preview.data)[1].decode()
        with closing(connect(self.database)) as db, db:
            db.execute("UPDATE accounts SET region = 'US' WHERE id = ?", (self.directory,))
        confirmed = manager.post(route, data={"csrf_token": token, "allocation": allocation})
        self.assertEqual(confirmed.status_code, 409)
        self.assertIsNone(self.owner(self.directory))
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assignments WHERE account_id = ?",
                                        (self.directory,)).fetchone()[0], 0)

    def test_source_and_score_filters_with_page_scoped_select_all(self):
        manager = self.sign_in("manager")
        riya = self.users["riya@example.test"]
        jordan = self.users["jordan@example.test"]
        for source, expected in (
            ("both", [self.both]), ("multi", [self.both, self.other]),
            ("cvent", [self.both, self.cvent]), ("other", [self.other]),
        ):
            self.assertEqual(self.selections(manager.get(f"/assignment?filter=all&source={source}")), [
                f"{account_id}:0" for account_id in expected
            ])
        self.assertIn(b"Partner Directory", manager.get("/assignment?filter=all&source=other").data)

        route = "/assignment?filter=all&source=directory&sort=fit_score"
        page = manager.get(route)
        self.assertEqual(self.selections(page)[0], f"{self.directory}:0")
        self.assertIn(b"Fit score</dt><dd>72", page.data)
        self.assertEqual(manager.post(f"/assignment/{self.directory}", data={
            "csrf_token": self.csrf(page), "owner_id": riya, "revision": 0,
        }).status_code, 303)

        first_page = manager.get(route)
        second_page = manager.get(route + "&page=2")
        page_tokens = self.selections(first_page, "unassigned_on_page")
        remaining = self.selections(second_page)
        self.assertEqual((len(page_tokens), len(remaining)), (24, 2))
        self.assertNotIn(f"{self.directory}:1", page_tokens)
        result = manager.post("/assignment/bulk?filter=all&source=directory&sort=fit_score", data={
            "csrf_token": self.csrf(first_page), "owner_id": jordan, "assign_page": "yes",
            "unassigned_on_page": page_tokens,
        })
        self.assertEqual((result.status_code, result.location), (303, route))
        self.assertTrue(all(self.owner(int(token.split(":")[0])) == jordan for token in page_tokens))
        self.assertTrue(all(self.owner(int(token.split(":")[0])) is None for token in remaining))
        self.assertEqual(self.owner(self.directory), riya)
        self.assertIsNone(self.owner(self.cvent))

    def test_company_picker_can_assign_a_company_from_another_page(self):
        manager = self.sign_in("manager")
        rep = self.sign_in("riya")
        with closing(connect(self.database, read_only=True)) as connection:
            company_id = connection.execute(
                "SELECT id FROM accounts WHERE name = ?", ("Extra Organization 24",)
            ).fetchone()["id"]

        first_page = manager.get("/assignment?filter=all&source=directory")
        self.assertNotIn(f"{company_id}:0", self.selections(first_page))
        self.assertIn(b"Choose a company", first_page.data)
        self.assertNotIn(b'type="search" name="search"', first_page.data)
        self.assertNotIn(b"Clear search", first_page.data)
        company_picker = re.search(
            r'<select[^>]*name="company"[^>]*>(.*?)</select>',
            first_page.get_data(as_text=True), re.DOTALL,
        )
        self.assertIsNotNone(company_picker)
        self.assertIn('<option value="">All companies</option>', company_picker[1])
        self.assertIn(f'value="{company_id}"', company_picker[1])

        legacy_search = manager.get("/assignment?filter=all&source=directory&search=Boreal")
        self.assertEqual(self.selections(legacy_search), [f"{self.directory}:0"])
        self.assertRegex(
            legacy_search.get_data(as_text=True),
            r'<button\b[^>]*\bform="assignment-filters"[^>]*>Clear search</button>',
        )
        empty_search = manager.get("/assignment?filter=all&source=directory&search=missing-company")
        self.assertEqual(self.selections(empty_search), [])
        self.assertIn(b"Clear search", empty_search.data)

        route = f"/assignment?filter=all&source=directory&company={company_id}"
        selected = manager.get(route + "&search=Alpine")
        self.assertEqual(self.selections(selected), [f"{company_id}:0"])
        selection = f'<option value="{company_id}" selected>'
        self.assertIn(selection, selected.get_data(as_text=True))
        self.assertNotIn(b"Clear search", selected.data)
        self.assertEqual(rep.get(route).status_code, 403)

        reset = manager.get("/assignment?filter=all&source=directory&company=")
        self.assertEqual(self.selections(reset), self.selections(first_page))
        self.assertNotIn(selection, reset.get_data(as_text=True))

        excluded = manager.get(f"/assignment?filter=all&source=cvent&company={company_id}")
        self.assertEqual(self.selections(excluded), [f"{self.both}:0", f"{self.cvent}:0"])
        self.assertNotIn(selection, excluded.get_data(as_text=True))

        self.assertEqual(manager.post(
            f"/assignment/{company_id}?filter=all&source=directory&company={company_id}", data={
            "csrf_token": self.csrf(selected), "owner_id": self.users["riya@example.test"], "revision": 0,
        }).location, route)
        self.assertEqual(self.owner(company_id), self.users["riya@example.test"])
        self.assertIn(b"Extra Organization 24", rep.get("/my-accounts").data)

    def test_transfer_needs_confirmation_and_stale_bulk_save_is_atomic(self):
        manager = self.sign_in("manager")
        rep = self.sign_in("riya")
        riya = self.users["riya@example.test"]
        jordan = self.users["jordan@example.test"]
        token = self.csrf(manager.get("/assignment"))
        self.assertEqual(rep.post("/assignment/bulk", data={
            "csrf_token": self.csrf(rep.get("/today")), "owner_id": jordan, "account": f"{self.both}:0",
        }).status_code, 403)
        self.assertEqual(manager.post("/assignment/bulk", data={
            "owner_id": riya, "account": f"{self.both}:0",
        }).status_code, 400)
        self.assertEqual(manager.post(f"/assignment/{self.both}", data={
            "csrf_token": token, "owner_id": riya, "revision": 0,
        }).status_code, 303)
        with closing(connect(self.database)) as connection, connection:
            connection.executemany("""
                INSERT INTO tasks(account_id, owner_id, title, due_on, status)
                VALUES (?, ?, 'Follow up', '2026-11-22', ?)
            """, [(self.both, riya, "open"), (self.both, riya, "done")])
            connection.execute("""
                INSERT INTO coverages(account_id, owner_id, rep_id, starts_at, ends_at, created_by)
                VALUES (?, ?, ?, '2026-11-19T00:00:00Z', '2026-11-22T00:00:00Z', ?)
            """, (self.both, riya, jordan, self.users["manager@example.test"]))

        data = {"csrf_token": token, "owner_id": jordan, "account": [f"{self.directory}:0", f"{self.both}:1"]}
        self.assertEqual(manager.post("/assignment/bulk", data=data).status_code, 400)
        self.assertIsNone(self.owner(self.directory))
        stale = {**data, "allow_transfer": "yes", "account": [f"{self.directory}:0", f"{self.both}:0"]}
        self.assertEqual(manager.post("/assignment/bulk", data=stale).status_code, 409)
        self.assertIsNone(self.owner(self.directory))
        self.assertEqual(self.owner(self.both), riya)

        self.assertEqual(manager.post("/assignment/bulk", data={**data, "allow_transfer": "yes"}).status_code, 303)
        self.assertEqual((self.owner(self.directory), self.owner(self.both)), (jordan, jordan))
        with closing(connect(self.database, read_only=True)) as connection:
            task_owners = dict(connection.execute("SELECT status, owner_id FROM tasks WHERE account_id = ?", (self.both,)))
            self.assertEqual(task_owners, {"open": jordan, "done": riya})
            self.assertIsNotNone(connection.execute("SELECT cancelled_at FROM coverages").fetchone()[0])
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'assignment'").fetchone()[0], 3)

    def test_r211_transfer_moves_inherited_contact_access(self):
        manager = self.sign_in("manager")
        riya_client, jordan_client = self.sign_in("riya"), self.sign_in("jordan")
        riya, jordan = self.users["riya@example.test"], self.users["jordan@example.test"]
        token = self.csrf(manager.get("/assignment"))
        self.assertEqual(manager.post(f"/assignment/{self.both}", data={
            "csrf_token": token, "owner_id": riya, "revision": 0,
        }).status_code, 303)
        with closing(connect(self.database)) as db, db:
            person_id = db.execute(
                "INSERT INTO people(account_id, name) VALUES (?, 'R2-11 contact')", (self.both,),
            ).lastrowid
        contact_url = f"/accounts/{self.both}/contacts/{person_id}"
        self.assertEqual(riya_client.get(contact_url).status_code, 200)
        self.assertEqual(jordan_client.get(contact_url).status_code, 403)

        self.assertEqual(manager.post(f"/assignment/{self.both}", data={
            "csrf_token": token, "owner_id": jordan, "revision": 1,
        }).status_code, 303)
        self.assertEqual(riya_client.get(contact_url).status_code, 403)
        self.assertEqual(jordan_client.get(contact_url).status_code, 200)

    def test_r211_late_failure_rolls_back_owner_history_tasks_coverage_and_audit(self):
        manager = self.sign_in("manager")
        riya, jordan = self.users["riya@example.test"], self.users["jordan@example.test"]
        token = self.csrf(manager.get("/assignment"))
        self.assertEqual(manager.post(f"/assignment/{self.both}", data={
            "csrf_token": token, "owner_id": riya, "revision": 0,
        }).status_code, 303)
        with closing(connect(self.database)) as db, db:
            db.execute("""INSERT INTO tasks(account_id, owner_id, title, due_on, status)
                          VALUES (?, ?, 'Open', '2026-11-21', 'open')""", (self.both, riya))
            db.execute("""INSERT INTO coverages(account_id, owner_id, rep_id, starts_at, ends_at, created_by)
                          VALUES (?, ?, ?, '2026-11-20T00:00:00Z', '2026-11-22T00:00:00Z', ?)""",
                       (self.both, riya, jordan, self.users["manager@example.test"]))

        with patch("assignment_store.audit", side_effect=RuntimeError("forced late write failure")):
            with self.assertRaisesRegex(RuntimeError, "forced late write failure"):
                manager.post(f"/assignment/{self.both}", data={
                    "csrf_token": token, "owner_id": jordan, "revision": 1,
                })

        with closing(connect(self.database, read_only=True)) as db:
            work = db.execute("SELECT owner_id, revision FROM account_work WHERE account_id = ?", (self.both,)).fetchone()
            periods = db.execute("SELECT user_id, ended_at FROM assignments WHERE account_id = ?", (self.both,)).fetchall()
            task_owner = db.execute("SELECT owner_id FROM tasks WHERE account_id = ?", (self.both,)).fetchone()[0]
            cancelled = db.execute("SELECT cancelled_at FROM coverages WHERE account_id = ?", (self.both,)).fetchone()[0]
            audits = db.execute("SELECT COUNT(*) FROM audit_events WHERE account_id = ? AND action = 'assignment'",
                                (self.both,)).fetchone()[0]
        self.assertEqual(tuple(work), (riya, 1))
        self.assertEqual([tuple(row) for row in periods], [(riya, None)])
        self.assertEqual((task_owner, cancelled, audits), (riya, None, 1))

    def test_round_robin_preview_and_confirm_respect_total_owned_cap(self):
        manager = self.sign_in("manager")
        rep = self.sign_in("riya")
        riya = self.users["riya@example.test"]
        jordan = self.users["jordan@example.test"]
        listing = manager.get("/assignment?filter=all&org_type=Corporate")
        self.assertEqual(self.selections(listing), [f"{self.cvent}:0"])
        self.assertIn(b'formaction="/assignment/round-robin?filter=all&amp;org_type=Corporate"', listing.data)
        token = self.csrf(listing)
        self.assertEqual(manager.post(f"/assignment/{self.other}", data={
            "csrf_token": token, "owner_id": riya, "revision": 0,
        }).status_code, 303)
        with closing(connect(self.database)) as connection, connection:
            connection.execute("""
                INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')
            """, (self.directory,))
            connection.executemany("""
                INSERT INTO activities(account_id, actor_id, channel, outcome, direction, occurred_at)
                VALUES (?, ?, 'call', 'no_answer', ?, ?)
            """, (
                (self.other, riya, "outbound", "2026-11-19T12:00:00Z"),
                (self.other, riya, "internal", "2026-11-19T12:00:00Z"),
                (self.other, riya, "outbound", "2026-11-12T12:00:00Z"),
            ))
        self.assertEqual(self.selections(manager.get("/assignment?filter=qualified_unassigned")), [f"{self.directory}:0"])
        path = "/assignment?filter=all&source=directory&org_type=Association"
        listing = manager.get(path)
        self.assertIn(b"Outbound touches - 7 days</dt><dd>1", listing.data)
        selection = self.selections(listing)[:4]
        accounts = [int(value.split(":")[0]) for value in selection]
        with closing(connect(self.database)) as connection, connection:
            connection.executemany("""INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')
                                      ON CONFLICT(account_id) DO UPDATE SET stage = 'qualified'""",
                                   [(account_id,) for account_id in accounts])
        self.assertEqual(manager.post("/assignment/round-robin", data={
            "csrf_token": token, "account": selection, "rep_id": riya, "cap": 0,
        }).status_code, 400)
        response = manager.post("/assignment/round-robin?source=directory&org_type=Association", data={
            "csrf_token": token, "account": selection, "rep_id": [riya, jordan], "cap": 2,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Preview round-robin allocation", response.data)
        self.assertIn(b"1 selected account will stay unassigned", response.data)
        allocation = re.search(rb'name="allocation" value="([^"]+)"', response.data)[1].decode()
        self.assertTrue(all(self.owner(account) is None for account in accounts))
        self.assertEqual(rep.post("/assignment/round-robin", data={
            "csrf_token": self.csrf(rep.get("/today")), "allocation": allocation,
        }).status_code, 403)
        confirm = "/assignment/round-robin?filter=all&source=directory&org_type=Association"
        applied = manager.post(confirm, data={"csrf_token": token, "allocation": allocation})
        self.assertEqual((applied.status_code, applied.location), (303, path))
        self.assertEqual(tuple(self.owner(account) for account in accounts), (jordan, riya, jordan, None))
        with closing(connect(self.database, read_only=True)) as connection:
            self.assertEqual(connection.execute("""
                SELECT COUNT(*) FROM audit_events
                WHERE action = 'assignment' AND json_extract(details, '$.method') = 'round_robin'
            """).fetchone()[0], 3)

    def test_round_robin_rejects_a_stale_workload_or_another_managers_confirmation(self):
        manager = self.sign_in("manager")
        admin = self.sign_in("admin")
        token = self.csrf(manager.get("/assignment"))
        admin_token = self.csrf(admin.get("/assignment"))
        with closing(connect(self.database)) as connection, connection:
            connection.executemany("INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')",
                                   [(self.both,), (self.directory,)])
        response = manager.post("/assignment/round-robin", data={
            "csrf_token": token,
            "account": [f"{self.both}:0", f"{self.directory}:0"],
            "rep_id": [self.users["riya@example.test"], self.users["jordan@example.test"]],
            "cap": 1,
        })
        self.assertEqual(response.status_code, 200)
        allocation = re.search(rb'name="allocation" value="([^"]+)"', response.data)[1].decode()
        self.assertEqual(admin.post("/assignment/round-robin", data={
            "csrf_token": admin_token, "allocation": allocation,
        }).status_code, 403)
        self.assertEqual(admin.post(f"/assignment/{self.other}", data={
            "csrf_token": admin_token, "owner_id": self.users["riya@example.test"], "revision": 0,
        }).status_code, 303)
        self.assertEqual(manager.post("/assignment/round-robin", data={
            "csrf_token": token, "allocation": allocation,
        }).status_code, 409)
        self.assertIsNone(self.owner(self.both))
        self.assertIsNone(self.owner(self.directory))


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class PostgresBulkAssignmentTest(PostgresDatabase, BulkAssignmentTest):
    def test_r211_simultaneous_assignment_commits_one_current_owner(self):
        first, second = self.sign_in("manager"), self.sign_in("manager")
        first_token = self.csrf(first.get("/assignment"))
        second_token = self.csrf(second.get("/assignment"))
        start = Barrier(3)
        results = []

        def assign(client, token, owner_id):
            start.wait(timeout=10)
            response = client.post(f"/assignment/{self.directory}", data={
                "csrf_token": token, "owner_id": owner_id, "revision": 0,
            })
            results.append(response.status_code)

        threads = [
            Thread(target=assign, args=(first, first_token, self.users["riya@example.test"])),
            Thread(target=assign, args=(second, second_token, self.users["jordan@example.test"])),
        ]
        for thread in threads:
            thread.start()
        start.wait(timeout=10)
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())

        self.assertEqual(sorted(results), [303, 409])
        with closing(connect(self.database, read_only=True)) as db:
            work = db.execute("SELECT owner_id, revision FROM account_work WHERE account_id = ?",
                              (self.directory,)).fetchone()
            periods = db.execute("SELECT user_id, ended_at FROM assignments WHERE account_id = ?",
                                 (self.directory,)).fetchall()
        self.assertIn(work["owner_id"], {self.users["riya@example.test"], self.users["jordan@example.test"]})
        self.assertEqual(work["revision"], 1)
        self.assertEqual(len(periods), 1)
        self.assertIsNone(periods[0]["ended_at"])


if __name__ == "__main__":
    unittest.main()
