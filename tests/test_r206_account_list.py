"""Exercise the R2-06 account list through rendered pages and saved records."""

import json
import re
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import test_team_follow_up_queue as queue_tests
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import save_suppression_rule, timestamp, transaction


OBSERVED = datetime(2027, 10, 30, 19, tzinfo=timezone.utc)
LOCAL_DAY = "2027-10-31"


class MyAccountsUiTest(unittest.TestCase):
    fixture = queue_tests.TeamFollowUpQueueTest
    database_target = fixture.database_target
    add_account = fixture.add_account
    form_data = fixture.form_data
    login = fixture.login
    insert_task = fixture.insert_task

    def setUp(self):
        self.fixture.setUp(self)
        self.app.config.update(CRM_CLOCK=lambda: OBSERVED)
        self.rep = self.login("riya", "/today")

    def account_for(self, db, key, name, *, owner="riya", stage="working", kind="Association", date=None):
        account = self.add_account(db, key, name)
        db.execute("UPDATE accounts SET organization_type = ?, next_event_date = ?, facts_as_of = ? WHERE id = ?",
                   (kind, date, LOCAL_DAY, account))
        if owner:
            db.execute("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, ?)",
                       (account, self.users[owner]["id"], stage))
        return account

    def page(self, query="", *, client=None):
        client = self.rep if client is None else client
        response = client.get(f"/my-accounts{query}")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        results = html.split('<ul class="workflow-list">', 1)[1].split('<nav class="pagination"', 1)[0]
        return html, results

    def add_activity(self, db, account, direction, at):
        channel, outcome = {"internal": ("note", "noted"), "inbound": ("email", "replied"),
                            "outbound": ("call", "no_answer")}[direction]
        db.execute("""INSERT INTO activities(account_id, actor_id, channel, outcome, direction, occurred_at)
                      VALUES (?, ?, ?, ?, ?, ?)""",
                   (account, self.users["riya"]["id"], channel, outcome, direction, timestamp(at)))

    def test_r2061_default_scope_coverage_and_suppression(self):
        with closing(connect(self.database)) as db, transaction(db):
            owned = self.account_for(db, "own-r206", "Riya Owned Company")
            coverage = self.account_for(db, "cover-r206", "Temporary Coverage Company", owner="jordan")
            expired = self.account_for(db, "expired-r206", "Expired Coverage Company", owner="jordan")
            self.account_for(db, "peer-r206", "Private Peer Company", owner="jordan")
            self.account_for(db, "pool-r206", "Available Pool Company", owner=None)
            self.account_for(db, "hidden-r206", "Held Owned Company")
            self.account_for(db, "hidden-peer-r206", "Held Peer Company", owner="jordan")
            for account, starts, ends in ((coverage, -1, 1), (expired, -2, 0)):
                db.execute("""INSERT INTO coverages(account_id, owner_id, rep_id, starts_at, ends_at, created_by)
                              VALUES (?, ?, ?, ?, ?, ?)""",
                           (account, self.users["jordan"]["id"], self.users["riya"]["id"],
                            timestamp(OBSERVED + timedelta(days=starts)), timestamp(OBSERVED + timedelta(days=ends)),
                            self.users["manager"]["id"]))
            for host in ("hidden-r206.example", "hidden-peer-r206.example"):
                save_suppression_rule(db, "domain", host, "manual", self.users["admin"]["id"], OBSERVED)

        for query in ("", "?filter=", "?filter=all", "?filter=invalid"):
            with self.subTest(query=query):
                html, rows = self.page(query)
                self.assertIn('<option value="owned" selected>Owned</option>', html)
                self.assertIn(f'href="/accounts/{owned}"', rows)
                for name in ("Temporary Coverage Company", "Expired Coverage Company", "Private Peer Company",
                             "Available Pool Company", "Held Owned Company", "Held Peer Company"):
                    self.assertNotIn(name, rows)
        _, coverage_rows = self.page("?filter=coverage&stage=working")
        self.assertIn(f'href="/accounts/{coverage}"', coverage_rows)
        for name in ("Riya Owned Company", "Expired Coverage Company", "Private Peer Company"):
            self.assertNotIn(name, coverage_rows)
        _, held_rows = self.page("?show_suppressed=1")
        self.assertIn("Held Owned Company", held_rows)
        self.assertNotIn("Held Peer Company", held_rows)
        _, pool_rows = self.page("?filter=pool&show_suppressed=1")
        self.assertIn("Available Pool Company", pool_rows)
        self.assertNotIn("pool-r206.example", pool_rows)
        self.assertNotIn("Leads unlocked / total", pool_rows)

    def test_r2061_saved_metrics_and_rep_date(self):
        with closing(connect(self.database)) as db, transaction(db):
            account = self.account_for(db, "summary-r206", "Summary Account", date="2027-11-08")
            db.execute("UPDATE accounts SET platform = 'other_detected', platform_detail = 'Swoogo' WHERE id = ?",
                       (account,))
            for key, day in (("event-a", "2027-11-08"), ("event-b", ""), ("company:fake", "")):
                db.execute("""INSERT INTO source_records(source, source_id, source_url, source_file, account_id,
                                                           details_json, raw_json)
                              VALUES ('cvent', ?, '', 'fixture', ?, ?, '{}')""",
                           (key, account, json.dumps({"event_name": key, "start_date_iso": day})))
            people = []
            for unlocked, deleted in ((0, None), (1, None), (1, timestamp(OBSERVED))):
                people.append(db.execute("""
                    INSERT INTO people(account_id, name, unlocked, deleted_at) VALUES (?, 'Saved Lead', ?, ?)
                """, (account, unlocked, deleted)).lastrowid)
            self.insert_task(db, account, "riya", "Open", "2027-11-01")
            self.insert_task(db, account, "riya", "Snoozed", "2027-11-01", person_id=people[0], status="snoozed")
            self.insert_task(db, account, "riya", "Done", "2027-11-01", status="done")
            self.insert_task(db, account, "riya", "Archived contact", "2027-11-01", person_id=people[2])
            self.add_activity(db, account, "outbound", OBSERVED - timedelta(days=1))
            self.add_activity(db, account, "inbound", OBSERVED - timedelta(minutes=15))
            self.add_activity(db, account, "internal", OBSERVED)
            self.add_activity(db, account, "outbound", OBSERVED + timedelta(days=1))

        _, rows = self.page()
        for value in ("Summary Account", "summary-r206.example", "Association", "Working", "Swoogo", "2027-11-08",
                      "<dt>Events</dt><dd>2</dd>", "<dt>Leads unlocked / total</dt><dd>1 / 2</dd>",
                      "<dt>Open tasks</dt><dd>2</dd>", '<dt>Last touch</dt><dd><time datetime="2027-10-31">',
                      'aria-label="Account sources"'):
            self.assertIn(value, rows)

    def test_r2061_owned_accounts_display_saved_fit_scores_and_unscored_state(self):
        with closing(connect(self.database)) as db, transaction(db):
            for label, score in (("Score seventy", 70), ("Score zero", 0), ("No qualification", None)):
                account = self.account_for(db, label.lower().replace(" ", "-"), label)
                if score is not None:
                    db.execute("INSERT INTO qualifications(account_id, score, signals, observed_at) VALUES (?, ?, '[]', ?)",
                               (account, score, timestamp(OBSERVED)))
        for label, expected in (("Score seventy", "70"), ("Score zero", "0"), ("No qualification", "Unscored")):
            with self.subTest(account=label):
                _, rows = self.page(f"?search={label.replace(' ', '%20')}")
                self.assertIn(label, rows)
                self.assertIn(f"<dt>Fit score</dt><dd>{expected}</dd>", rows)

    def test_r2061_account_identity_keeps_readable_width_when_metrics_are_present(self):
        template = Path("templates/my_accounts.html").read_text(encoding="utf-8")
        stylesheet = Path("static/workflow.css").read_text(encoding="utf-8")

        self.assertIn('class="account-result__identity"', template)
        self.assertRegex(
            stylesheet,
            r"\.account-result\s*\{[^}]*grid-template-columns:\s*"
            r"minmax\(min\(100%,\s*15rem\),\s*1fr\)\s+minmax\(0,\s*3fr\)",
        )
        self.assertRegex(stylesheet, r"\.account-result__identity\s*\{[^}]*min-width:\s*0")

    def test_r2062_filters_combine_and_clamp_calendar_bounds(self):
        with closing(connect(self.database)) as db, transaction(db):
            cases = (("today", LOCAL_DAY), ("before-four", "2028-02-28"), ("on-four", "2028-02-29"),
                     ("before-ten", "2028-08-30"), ("on-ten", "2028-08-31"), ("before-nineteen", "2029-05-30"),
                     ("on-nineteen", "2029-05-31"), ("undated", None), ("past", "2027-10-30"),
                     ("invalid-date", "2028-02-30"))
            for key, event_date in cases:
                self.account_for(db, f"boundary-{key}", f"Boundary {key}", date=event_date)
            self.account_for(db, "boundary-different-stage", "Boundary different stage", stage="engaged", date=LOCAL_DAY)
            self.account_for(db, "boundary-different-type", "Boundary different type", kind="Corporate", date=LOCAL_DAY)
            self.account_for(db, "unrelated-name", "Unrelated Company", date=LOCAL_DAY)

        expected = {"0-3": ("today", "before-four"), "4-9": ("on-four", "before-ten"),
                    "10-18": ("on-ten", "before-nineteen"), "none": ("undated", "past", "invalid-date")}
        for window, selected in expected.items():
            with self.subTest(window=window):
                html, rows = self.page(f"?stage=working&org_type=Association&search=BOUNDARY-&event_window={window}")
                self.assertIn(f'<option value="{window}" selected>', html)
                for key, _ in cases:
                    self.assertEqual(f"Boundary {key}<" in rows, key in selected)
                for name in ("Boundary different stage", "Boundary different type", "Unrelated Company"):
                    self.assertNotIn(name, rows)
        _, rows = self.page("?search=on-nineteen&event_window=unknown")
        self.assertIn("Boundary on-nineteen", rows)

    def test_r2063_default_order_prioritizes_date_and_untouched_ties(self):
        with closing(connect(self.database)) as db, transaction(db):
            note = self.account_for(db, "alpha-note", "Alpha Internal Note", date="2027-11-01")
            self.add_activity(db, note, "internal", OBSERVED)
            self.account_for(db, "alpha-no-date", "Alpha No Date")
            untouched = self.account_for(db, "beta-no-touch", "Beta Untouched", date="2027-11-01")
            self.add_activity(db, untouched, "outbound", OBSERVED + timedelta(days=1))
            self.account_for(db, "zulu-earliest", "Zulu Earliest Event", date=LOCAL_DAY)

        for query in ("", "?sort=invalid"):
            with self.subTest(query=query):
                html, rows = self.page(query)
                self.assertIn('<option value="next_event" selected>Next event</option>', html)
                positions = [rows.index(name) for name in ("Zulu Earliest Event", "Beta Untouched", "Alpha Internal Note",
                                                          "Alpha No Date")]
                self.assertEqual(positions, sorted(positions))
        _, rows = self.page("?sort=name")
        self.assertLess(rows.index("Alpha Internal Note"), rows.index("Zulu Earliest Event"))
        _, staff_rows = self.page(client=self.login("manager", "/assignment"))
        self.assertLess(staff_rows.index("Alpha Internal Note"), staff_rows.index("Zulu Earliest Event"))

    def test_r2063_equal_names_and_dates_keep_a_stable_page_boundary(self):
        with closing(connect(self.database)) as db, transaction(db):
            touched = self.account_for(db, "same-name-touched", "Conference Society", date=LOCAL_DAY)
            self.add_activity(db, touched, "internal", OBSERVED)
            untouched = [self.account_for(db, f"same-name-{number}", "Conference Society", date=LOCAL_DAY)
                         for number in range(26)]
            self.account_for(db, "same-name-other", "Conference Society", date=LOCAL_DAY, stage="engaged")

        query = "?search=Conference%20Society&stage=working&event_window=0-3&page_size=25"
        first_html, first_rows = self.page(query)
        _, second_rows = self.page(f"{query}&page=2")
        self.assertIn("event_window=0-3&amp;page_size=25&amp;page=2", first_html)
        account_links = r'href="/accounts/(\d+)"'
        self.assertEqual([int(value) for value in re.findall(account_links, first_rows)], untouched[:25])
        self.assertEqual([int(value) for value in re.findall(account_links, second_rows)], [untouched[-1], touched])


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class PostgresMyAccountsUiTest(PostgresDatabase, MyAccountsUiTest):
    pass
