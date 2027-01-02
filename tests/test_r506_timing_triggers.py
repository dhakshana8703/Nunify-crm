"""Focused tests for R5-06 planning-window timing triggers."""

import json
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from unittest.mock import patch

from app import create_app
from crm_core.calendar_dates import offset_months
from crm_core.timing_triggers import (
    IN_WINDOW_UNASSIGNED_LABEL,
    in_planning_window,
    run_timing_triggers,
    timing_task_title,
    validate_planning_window,
)
from crm_store import connect
from timing_trigger_store import SqlTimingTriggerStore, load_planning_window
from worker import run_pass
from workflow_store import DEMO_PASSWORD, timestamp, transaction


class TimingTriggersCoreTest(unittest.TestCase):
    def test_validate_planning_window(self):
        self.assertEqual(validate_planning_window("4", "9"), (4, 9))
        self.assertEqual(validate_planning_window(0, 36), (0, 36))
        for bad in (("-1", "9"), ("10", "5"), ("0", "37"), ("abc", "9"), ("", "9")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_planning_window(*bad)

    def test_in_planning_window_and_title(self):
        today = date(2026, 12, 27)
        self.assertTrue(in_planning_window(offset_months(today, 4).isoformat(), today, 4, 9))
        self.assertTrue(in_planning_window(offset_months(today, 9).isoformat(), today, 4, 9))
        self.assertFalse(in_planning_window(offset_months(today, 2).isoformat(), today, 4, 9))
        self.assertFalse(in_planning_window(offset_months(today, 12).isoformat(), today, 4, 9))
        self.assertFalse(in_planning_window("2026-01-01", today, 4, 9))
        self.assertFalse(in_planning_window(None, today, 4, 9))
        self.assertEqual(
            timing_task_title("Annual Summit", "2027-06-15"),
            "Event in planning window: Annual Summit on 2027-06-15",
        )
        self.assertEqual(
            timing_task_title("", "2027-06-15"),
            "Event in planning window: Upcoming event on 2027-06-15",
        )

    def test_calendar_month_end_clamping_uses_offset_months(self):
        # Non-leap year February
        self.assertEqual(offset_months(date(2026, 8, 31), 6), date(2027, 2, 28))
        self.assertEqual(offset_months(date(2026, 10, 31), 4), date(2027, 2, 28))
        # Leap year February
        self.assertEqual(offset_months(date(2027, 8, 31), 6), date(2028, 2, 29))
        # 30-day month
        self.assertEqual(offset_months(date(2026, 5, 31), 4), date(2026, 9, 30))
        # Window check honors clamped calendar-month bounds
        aug_31 = date(2026, 8, 31)
        self.assertTrue(in_planning_window("2027-02-28", aug_31, 4, 6))
        self.assertFalse(in_planning_window("2027-03-01", aug_31, 4, 6))
        leap_aug_31 = date(2027, 8, 31)
        self.assertTrue(in_planning_window("2028-02-29", leap_aug_31, 4, 6))
        self.assertFalse(in_planning_window("2028-03-01", leap_aug_31, 4, 6))


class TimingTriggersIntegrationTest(unittest.TestCase):
    def setUp(self):
        base = Path("instance") / f"test-r506-{uuid4().hex}"
        base.mkdir(parents=True)
        self.test_dir = base
        self.database = base / "crm.sqlite3"
        self.app = create_app(self.database, demo=True)
        self.today = date(2026, 12, 27)
        self.now_utc = datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc)
        self.in_window_date = offset_months(self.today, 6).isoformat()
        self.out_window_date = offset_months(self.today, 2).isoformat()
        self.next_year_date = offset_months(self.today, 7).isoformat()
        with closing(connect(self.database)) as db:
            self.users = {
                row["email"].split("@")[0]: row["id"]
                for row in db.execute("SELECT id, email FROM users")
            }
            with transaction(db):
                self._seed(db)

    def tearDown(self):
        for path in self.test_dir.iterdir():
            path.unlink()
        self.test_dir.rmdir()

    def _add_account(self, db, key, name, event_date, *, owner_id=None, event_name=None,
                     suppressed=False, deleted=False):
        admin_id = self.users["admin"]
        deleted_at = timestamp(self.now_utc) if deleted else None
        deleted_by = admin_id if deleted else None
        acc_id = db.execute(
            "INSERT INTO accounts(identity_key, name, domain, next_event_date, deleted_at, deleted_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (key, name, f"{key}.example.org", event_date, deleted_at, deleted_by),
        ).lastrowid
        db.execute(
            "INSERT INTO account_work(account_id, stage, owner_id, assigned_at) VALUES (?, ?, ?, ?)",
            (
                acc_id,
                "assigned" if owner_id else "qualified",
                owner_id,
                timestamp(self.now_utc - timedelta(days=60)) if owner_id else None,
            ),
        )
        if event_name:
            details = json.dumps({"event_name": event_name, "start_date_iso": event_date})
            db.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                "VALUES ('cvent', ?, 'https://cvent.example/' || ?, 'fixture', ?, ?, '{}')",
                (f"evt-{key}", key, acc_id, details),
            )
        if suppressed:
            db.execute(
                "INSERT INTO suppression(kind, value, reason, created_by, created_at) "
                "VALUES ('account', ?, 'competitor', ?, ?)",
                (str(acc_id), admin_id, timestamp(self.now_utc)),
            )
        return acc_id

    def _seed(self, db):
        riya = self.users["riya"]
        self.acc_due = self._add_account(
            db, "due", "Summit Association", self.in_window_date,
            owner_id=riya, event_name="Annual Summit",
        )
        self.acc_recent = self._add_account(
            db, "recent", "Active Org", self.in_window_date,
            owner_id=riya, event_name="Active Conf",
        )
        db.execute(
            "INSERT INTO activities(account_id, actor_id, channel, outcome, direction, note, occurred_at) "
            "VALUES (?, ?, 'call', 'connected', 'outbound', 'spoke recently', ?)",
            (self.acc_recent, riya, timestamp(self.now_utc - timedelta(days=5))),
        )
        self.acc_out = self._add_account(
            db, "out", "Too Soon Org", self.out_window_date,
            owner_id=riya, event_name="Soon Conf",
        )
        self.acc_suppressed = self._add_account(
            db, "suppressed", "Blocked Org", self.in_window_date,
            owner_id=riya, event_name="Blocked Conf", suppressed=True,
        )
        self.acc_unassigned = self._add_account(
            db, "unassigned", "Pool In Window Org", self.in_window_date,
            owner_id=None, event_name="Pool Summit",
        )
        self.acc_unassigned_out = self._add_account(
            db, "unassigned-out", "Pool Too Soon Org", self.out_window_date,
            owner_id=None, event_name="Pool Soon",
        )
        self.acc_deleted = self._add_account(
            db, "deleted", "Archived Org", self.in_window_date,
            owner_id=riya, event_name="Gone Conf", deleted=True,
        )
        # Unassigned suppressed account must not receive the badge
        self.acc_unassigned_suppressed = self._add_account(
            db, "unassigned-sup", "Blocked Pool Org", self.in_window_date,
            owner_id=None, suppressed=True,
        )

    def _login(self, actor):
        client = self.app.test_client()
        client.get("/login")
        with client.session_transaction() as session:
            token = session["csrf"]
        res = client.post("/login", data={
            "csrf_token": token,
            "email": f"{actor}@example.test",
            "password": DEMO_PASSWORD,
        })
        self.assertEqual(res.status_code, 303)
        self.assertEqual(client.get("/handoffs" if actor == "ae" else "/today").status_code, 200)
        with client.session_transaction() as session:
            csrf = session["csrf"]
        return client, csrf

    def test_nightly_job_creates_single_idempotent_task_with_inactivity_gate(self):
        with closing(connect(self.database)) as db, transaction(db):
            store = SqlTimingTriggerStore(db)
            first = run_timing_triggers(
                store, today=self.today, observed_at=self.now_utc, min_months=4, max_months=9,
            )
            self.assertEqual(first, {
                "ran": True,
                "created": 1,
                "skipped_existing": 0,
                "skipped_recent_activity": 1,
            })
            tasks = db.execute("SELECT account_id, owner_id, title, kind, due_on FROM tasks").fetchall()
            self.assertEqual(len(tasks), 1)
            task = tasks[0]
            self.assertEqual(task["account_id"], self.acc_due)
            self.assertEqual(task["owner_id"], self.users["riya"])
            self.assertEqual(task["title"], f"Event in planning window: Annual Summit on {self.in_window_date}")
            self.assertEqual(task["kind"], "research")
            self.assertEqual(task["due_on"], self.today.isoformat())

            # Same-day repeated call is a no-op
            second = run_timing_triggers(
                store, today=self.today, observed_at=self.now_utc, min_months=4, max_months=9,
            )
            self.assertEqual(second["ran"], False)
            self.assertEqual(second["created"], 0)

            # Forced re-run skips existing (account_id, event_date)
            third = run_timing_triggers(
                store, today=self.today, observed_at=self.now_utc, min_months=4, max_months=9, force=True,
            )
            self.assertEqual(third["created"], 0)
            self.assertEqual(third["skipped_existing"], 1)

            # Advancing to a new event date (with facts_as_of = today) triggers one new task
            db.execute(
                "UPDATE accounts SET next_event_date = ?, facts_as_of = ? WHERE id = ?",
                (self.next_year_date, self.today.isoformat(), self.acc_due),
            )
            fourth = run_timing_triggers(
                store, today=self.today, observed_at=self.now_utc, min_months=4, max_months=9, force=True,
            )
            self.assertEqual(fourth["created"], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 2)

    def test_earlier_event_outside_window_prevents_selecting_later_in_window_event(self):
        with closing(connect(self.database)) as db, transaction(db):
            riya = self.users["riya"]
            acc_id = db.execute(
                "INSERT INTO accounts(identity_key, name, domain, next_event_date, facts_as_of) "
                "VALUES ('two-events', 'Two Events Org', 'two-events.example.org', NULL, NULL)"
            ).lastrowid
            db.execute(
                "INSERT INTO account_work(account_id, stage, owner_id, assigned_at) VALUES (?, 'assigned', ?, ?)",
                (acc_id, riya, timestamp(self.now_utc - timedelta(days=60))),
            )
            for idx, (ev_name, ev_date) in enumerate((
                ("Early Event", self.out_window_date),
                ("Later In Window Event", self.in_window_date),
            )):
                db.execute(
                    "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                    "VALUES ('cvent', ?, 'https://cvent.example/' || ?, 'fixture', ?, ?, '{}')",
                    (f"two-{idx}", f"two-{idx}", acc_id, json.dumps({"event_name": ev_name, "start_date_iso": ev_date})),
                )
            store = SqlTimingTriggerStore(db)
            candidates = store.owned_window_candidates(
                self.today.isoformat(),
                offset_months(self.today, 4).isoformat(),
                offset_months(self.today, 9).isoformat(),
            )
            self.assertNotIn(acc_id, [c["account_id"] for c in candidates])

    def test_cached_next_event_date_fallback_matches_account_for_day(self):
        with closing(connect(self.database)) as db, transaction(db):
            riya = self.users["riya"]
            yesterday = (self.today - timedelta(days=1)).isoformat()

            def seed_case(key, cached_date, facts_as_of, events):
                acc_id = db.execute(
                    "INSERT INTO accounts(identity_key, name, domain, next_event_date, facts_as_of) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (key, key, f"{key}.example.org", cached_date, facts_as_of),
                ).lastrowid
                db.execute(
                    "INSERT INTO account_work(account_id, stage, owner_id, assigned_at) VALUES (?, 'assigned', ?, ?)",
                    (acc_id, riya, timestamp(self.now_utc - timedelta(days=60))),
                )
                for idx, (ev_name, ev_date) in enumerate(events):
                    db.execute(
                        "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                        "VALUES ('cvent', ?, 'https://cvent.example/' || ?, 'fixture', ?, ?, '{}')",
                        (f"{key}-{idx}", f"{key}-{idx}", acc_id, json.dumps({"event_name": ev_name, "start_date_iso": ev_date})),
                    )
                return acc_id

            # NULL cached date -> falls back to cvent_read
            acc_null = seed_case("null-cache", None, None, [("Null Fallback Conf", self.in_window_date)])
            # Blank cached date -> falls back to cvent_read
            acc_blank = seed_case("blank-cache", "   ", yesterday, [("Blank Fallback Conf", self.in_window_date)])
            # Stale cached date (facts_as_of = yesterday) pointing outside window -> falls back to cvent_read
            acc_stale = seed_case("stale-cache", self.out_window_date, yesterday, [("Stale Fallback Conf", self.in_window_date)])
            # Invalid cached date (facts_as_of = yesterday) + invalid cvent_read date -> skips invalid, picks valid
            acc_invalid = seed_case(
                "invalid-cache", "not-a-date", yesterday,
                [("Bad Date Row", "2027-02-30"), ("Good Date Conf", self.in_window_date)],
            )
            # Fresh facts_as_of = today with NULL next_event_date -> trusts today's derived NULL (no fallback)
            acc_fresh_none = seed_case("fresh-none", None, self.today.isoformat(), [("Should Ignore", self.in_window_date)])
            # Fresh facts_as_of = today with valid in-window date and missing event name -> "Upcoming event"
            acc_no_name = seed_case("no-name", self.in_window_date, self.today.isoformat(), [])

            store = SqlTimingTriggerStore(db)
            candidates = {
                row["account_id"]: row
                for row in store.owned_window_candidates(
                    self.today.isoformat(),
                    offset_months(self.today, 4).isoformat(),
                    offset_months(self.today, 9).isoformat(),
                )
            }
            for expected_id in (acc_null, acc_blank, acc_stale, acc_invalid, acc_no_name):
                self.assertIn(expected_id, candidates)
                self.assertEqual(candidates[expected_id]["next_event"], self.in_window_date)
            self.assertNotIn(acc_fresh_none, candidates)
            self.assertIsNone(candidates[acc_no_name]["event_name"])

            # Verify missing event-name fallback creates exact title via SQL store
            result = run_timing_triggers(
                store, today=self.today, observed_at=self.now_utc, min_months=4, max_months=9, force=True,
            )
            self.assertGreaterEqual(result["created"], 1)
            no_name_task = db.execute(
                "SELECT title FROM tasks WHERE account_id = ?", (acc_no_name,),
            ).fetchone()
            self.assertEqual(
                no_name_task["title"],
                f"Event in planning window: Upcoming event on {self.in_window_date}",
            )

    def test_worker_run_pass_executes_timing_triggers_once_per_business_day(self):
        with closing(connect(self.database)) as db:
            with patch("worker.workflow_store.utcnow", return_value=self.now_utc), \
                 patch("worker.refresh_daily_account_facts"), \
                 patch("worker.run_nightly_fit_recalculation"):
                run_pass(db, self.test_dir, self.test_dir, connectors={})
                self.assertEqual(
                    db.execute("SELECT value FROM workflow_settings WHERE key = 'timing_triggers_last_day'").fetchone()["value"],
                    self.today.isoformat(),
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM tasks WHERE account_id = ?", (self.acc_due,)).fetchone()[0],
                    1,
                )
                # Add another qualifying account on the same business day; second run_pass must be a no-op
                with transaction(db):
                    acc_later = self._add_account(
                        db, "same-day-new", "Same Day Org", self.in_window_date,
                        owner_id=self.users["riya"], event_name="Late Conf",
                    )
                run_pass(db, self.test_dir, self.test_dir, connectors={})
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM tasks WHERE account_id = ?", (acc_later,)).fetchone()[0],
                    0,
                )

            # Next business day runs again and picks up the new account without duplicating acc_due
            next_day_utc = self.now_utc + timedelta(days=1)
            with patch("worker.workflow_store.utcnow", return_value=next_day_utc), \
                 patch("worker.refresh_daily_account_facts"), \
                 patch("worker.run_nightly_fit_recalculation"):
                run_pass(db, self.test_dir, self.test_dir, connectors={})
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM tasks WHERE account_id = ?", (self.acc_due,)).fetchone()[0],
                1,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM tasks WHERE account_id = ?", (acc_later,)).fetchone()[0],
                1,
            )

    def test_today_queue_honors_updated_db_planning_window_bounds(self):
        def timing_section(html):
            marker = 'aria-labelledby="today-timing">'
            start = html.index(marker)
            end = html.index("</section>", start)
            return html[start:end]

        riya, _ = self._login("riya")
        admin, csrf = self._login("admin")
        with patch("workflow_web.now", return_value=self.now_utc):
            default_timing = timing_section(riya.get("/today").get_data(as_text=True))
            self.assertIn("Summit Association", default_timing)
            self.assertNotIn("Too Soon Org", default_timing)

            res = admin.post(
                "/operations/planning-window",
                data={"min_months": "1", "max_months": "3"},
                headers={"X-CSRF-Token": csrf},
            )
            self.assertEqual(res.status_code, 303)

            updated_timing = timing_section(riya.get("/today").get_data(as_text=True))
            self.assertNotIn("Summit Association", updated_timing)
            self.assertIn("Too Soon Org", updated_timing)

    def test_assignment_screen_shows_badge_and_filters_in_window_unassigned(self):
        manager, _ = self._login("manager")
        page = manager.get("/assignment?filter=in_window_unassigned")
        self.assertEqual(page.status_code, 200)
        html = page.get_data(as_text=True)
        self.assertIn(IN_WINDOW_UNASSIGNED_LABEL, html)
        self.assertIn("Pool In Window Org", html)
        self.assertNotIn("Pool Too Soon Org", html)
        self.assertNotIn("Summit Association", html)
        self.assertNotIn("Blocked Pool Org", html)

    def test_admin_can_configure_planning_window_and_non_admin_denied(self):
        manager, m_csrf = self._login("manager")
        self.assertEqual(
            manager.post(
                "/operations/planning-window",
                data={"min_months": "1", "max_months": "3"},
                headers={"X-CSRF-Token": m_csrf},
            ).status_code,
            403,
        )

        admin, csrf = self._login("admin")
        # Invalid bounds rejected
        bad = admin.post(
            "/operations/planning-window",
            data={"min_months": "8", "max_months": "3"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(bad.status_code, 400)

        # Valid update switches which unassigned account is in window
        ok = admin.post(
            "/operations/planning-window",
            data={"min_months": "1", "max_months": "3"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(ok.status_code, 303)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(load_planning_window(db), (1, 3))
            row = db.execute(
                "SELECT entity, entity_id FROM audit_log WHERE action = 'planning_window_updated'"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual((row["entity"], row["entity_id"]), ("config", "planning_window"))

        filtered = admin.get("/assignment?filter=in_window_unassigned")
        self.assertEqual(filtered.status_code, 200)
        body = filtered.get_data(as_text=True)
        self.assertIn("Pool Too Soon Org", body)
        self.assertNotIn("Pool In Window Org", body)

        audit_page = admin.get("/audit-log")
        self.assertIn("Set planning window bounds to 1-3 months.", audit_page.get_data(as_text=True))
