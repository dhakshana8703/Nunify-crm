"""Focused acceptance tests for R5-04 manual LinkedIn and call campaign steps."""

import os
import re
import sqlite3
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import create_app
from campaign_store import CampaignStore, initialize as initialize_campaigns
from crm_core.campaign import advance_campaign_steps
from crm_store import connect, import_snapshot, initialize as initialize_crm
import worker
from workflow_store import DEMO_PASSWORD, initialize as initialize_workflow, save_suppression_rule, timestamp, transaction


class R504CampaignStepsTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(__file__).resolve().parents[1] / "instance" / f"test-r504-{uuid4().hex}"
        self.directory.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.database = self.directory / "r504.sqlite3"
        self.now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        imported = import_snapshot(self.database, {
            "a1": {"name": "Alpha Assoc", "domain": "alpha.org", "organization_type": "Association"},
            "a2": {"name": "Beta Assoc", "domain": "beta.org", "organization_type": "Association"},
            "a3": {"name": "Unassigned Assoc", "domain": "unassigned.org", "organization_type": "Association"},
        }, [
            {
                "source": "cvent", "source_id": "evt-1", "source_url": "https://example.test/e1",
                "source_file": "fixture.json", "identity_key": "a1", "reason": None,
                "details": {"event_name": "Alpha Summit", "start_date_iso": "2027-06-15"},
                "raw": {"event_name": "Alpha Summit"},
            },
            {
                "source": "cvent", "source_id": "evt-2", "source_url": "https://example.test/e2",
                "source_file": "fixture.json", "identity_key": "a2", "reason": None,
                "details": {"event_name": "Beta Summit", "start_date_iso": "2026-12-22"},
                "raw": {"event_name": "Beta Summit"},
            },
            {
                "source": "cvent", "source_id": "evt-3", "source_url": "https://example.test/e3",
                "source_file": "fixture.json", "identity_key": "a3", "reason": None,
                "details": {"event_name": "Gamma Summit", "start_date_iso": "2026-12-21"},
                "raw": {"event_name": "Gamma Summit"},
            },
        ])
        by_key = {row["identity_key"]: row["id"] for row in imported["accounts"]}
        self.account_1 = by_key["a1"]
        self.account_2 = by_key["a2"]
        self.account_unassigned = by_key["a3"]
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.app.config["CRM_CLOCK"] = lambda: self.now
        with closing(connect(self.database)) as connection, connection:
            self.admin_id = connection.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            self.manager_id = connection.execute("SELECT id FROM users WHERE email = 'manager@example.test'").fetchone()[0]
            self.riya_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            connection.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'assigned', 1, ?)
            """, (self.account_1, self.riya_id, timestamp(self.now)))
            connection.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'assigned', 1, ?)
            """, (self.account_2, self.riya_id, timestamp(self.now)))
            self.person_1 = connection.execute("""
                INSERT INTO people(account_id, name, email, persona, unlocked, email_verified, origin)
                VALUES (?, 'Alex Alpha', 'alex@alpha.org', 'P1', 1, 1, 'demo')
            """, (self.account_1,)).lastrowid
            self.person_2 = connection.execute("""
                INSERT INTO people(account_id, name, email, persona, unlocked, email_verified, origin)
                VALUES (?, 'Blair Beta', 'blair@beta.org', 'P1', 1, 1, 'demo')
            """, (self.account_2,)).lastrowid
            self.person_unassigned = connection.execute("""
                INSERT INTO people(account_id, name, email, persona, unlocked, email_verified, origin)
                VALUES (?, 'Cara Unassigned', 'cara@unassigned.org', 'P1', 1, 1, 'demo')
            """, (self.account_unassigned,)).lastrowid
            self.campaign_id = connection.execute("""
                INSERT INTO campaigns(name, created_by, owner_id, channel, status, created_at)
                VALUES ('Multi Channel Q1', ?, ?, 'multi', 'active', ?)
            """, (self.manager_id, self.manager_id, timestamp(self.now))).lastrowid
            self.paused_campaign_id = connection.execute("""
                INSERT INTO campaigns(name, created_by, owner_id, channel, status, created_at)
                VALUES ('Paused Camp', ?, ?, 'multi', 'paused', ?)
            """, (self.manager_id, self.manager_id, timestamp(self.now))).lastrowid

    def cleanup(self):
        for path in self.directory.iterdir():
            path.unlink()
        self.directory.rmdir()

    def login(self, email):
        client = self.app.test_client()
        token = re.search(rb'name="csrf_token"\s+value="([^"]+)"', client.get("/login").data)[1].decode()
        resp = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": token})
        self.assertIn(resp.status_code, (302, 303))
        return client

    def csrf_from(self, client, url):
        page = client.get(url)
        self.assertEqual(page.status_code, 200)
        return re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data)[1].decode(), page.data

    def add_member(self, campaign_id, person_id, added_at="2026-12-20T09:00:00+00:00", status="active"):
        with closing(connect(self.database)) as connection, connection:
            return connection.execute("""
                INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status)
                VALUES (?, ?, ?, ?, ?)
            """, (campaign_id, person_id, self.manager_id, added_at, status)).lastrowid

    def test_r105_shows_event_page_contact_without_changing_saved_origin(self):
        with closing(connect(self.database)) as connection, connection:
            connection.execute("UPDATE people SET origin = 'cvent' WHERE id = ?", (self.person_1,))
        sdr = self.login("riya@example.test")
        page = sdr.get(f"/accounts/{self.account_1}/contacts/{self.person_1}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Event page contact", page.data)
        self.assertIn(b"Event page contact", sdr.get("/people").data)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT origin FROM people WHERE id = ?", (self.person_1,)).fetchone()[0],
                             "cvent")

    def test_r111_events_default_to_upcoming_with_scoped_past_filter(self):
        with closing(connect(self.database)) as connection, connection:
            discovered = connection.execute("""
                INSERT INTO events(identity_key, name, start_date, observed_at)
                VALUES ('discovered-event', 'Discovered Summit', '2027-06-19', ?)
            """, (timestamp(self.now),)).lastrowid
            connection.executemany("INSERT INTO event_orgs(event_id, account_id, role) VALUES (?, ?, ?)", (
                (discovered, self.account_1, "host"), (discovered, self.account_2, "producer"),
            ))
        manager = self.login("manager@example.test")
        upcoming = manager.get("/events")
        self.assertEqual(upcoming.status_code, 200)
        self.assertIn(b"Alpha Summit", upcoming.data)
        self.assertIn(b"Beta Summit", upcoming.data)
        self.assertEqual(upcoming.data.count(b"Discovered Summit"), 1)
        self.assertNotIn(b"Gamma Summit", upcoming.data)
        past = manager.get("/events?when=past")
        self.assertIn(b"Gamma Summit", past.data)
        self.assertNotIn(b"Beta Summit", past.data)
        self.assertNotIn(b"Gamma Summit", self.login("riya@example.test").get("/events?when=past").data)
        self.assertEqual(self.login("ae@example.test").get("/events").status_code, 403)

    def test_r101_later_hold_pauses_member_and_blocks_existing_campaign_step(self):
        manager = self.login("manager@example.test")
        campaign_url = f"/campaigns/{self.campaign_id}"
        csrf, _ = self.csrf_from(manager, campaign_url)
        manager.post(f"{campaign_url}/steps", data={
            "csrf_token": csrf, "day_offset": "0", "step_type": "call", "instruction_text": "Call",
        })
        member = self.add_member(self.campaign_id, self.person_1)
        other = self.add_member(self.campaign_id, self.person_2)
        with closing(connect(self.database)) as connection:
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(CampaignStore(connection), self.now.date(), self.now), 2)
                task_id = connection.execute("SELECT id FROM tasks WHERE campaign_member_id = ?", (member,)).fetchone()[0]
                rule_id = save_suppression_rule(connection, "domain", "alpha.org", "manual", self.admin_id, self.now)
            self.assertEqual(connection.execute("SELECT status FROM campaign_members WHERE id = ?", (member,)).fetchone()[0], "paused")
            self.assertEqual(connection.execute("SELECT status FROM campaign_members WHERE id = ?", (other,)).fetchone()[0], "active")

        status_url = f"{campaign_url}/members/{member}/status"
        self.assertEqual(manager.post(status_url, data={"csrf_token": csrf, "status": "active"}).status_code, 403)
        sdr = self.login("riya@example.test")
        sdr_csrf, html = self.csrf_from(sdr, "/today")
        self.assertNotIn(f"task_id={task_id}".encode(), html)
        self.assertEqual(sdr.post(f"/tasks/{task_id}", data={"csrf_token": sdr_csrf, "action": "complete"}).status_code, 403)

        admin = self.login("admin@example.test")
        token, _ = self.csrf_from(admin, "/suppression")
        self.assertEqual(admin.post(f"/suppression/{rule_id}/remove", data={"csrf_token": token}).status_code, 303)
        self.assertNotIn(f"task_id={task_id}".encode(), sdr.get("/today").data)
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT status FROM campaign_members WHERE id = ?", (member,)).fetchone()[0], "paused")
            self.assertEqual(connection.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()[0], "open")

    def test_ac1_define_steps_same_day_offset_validation_and_permissions(self):
        manager = self.login("manager@example.test")
        csrf, _ = self.csrf_from(manager, f"/campaigns/{self.campaign_id}")
        # Two steps can share day_offset=0 with deterministic step_order.
        r1 = manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "0", "step_type": "linkedin_connect",
            "instruction_text": "Send connection request.",
        })
        r2 = manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "0", "step_type": "call",
            "instruction_text": "Intro discovery call.",
        })
        r3 = manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "3", "step_type": "linkedin_message",
            "instruction_text": "Follow-up message.",
        })
        self.assertEqual((r1.status_code, r2.status_code, r3.status_code), (303, 303, 303))

        # Validation rejects invalid step_type and negative or non-numeric day_offset.
        self.assertEqual(manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "0", "step_type": "sms", "instruction_text": "Nope",
        }).status_code, 400)
        self.assertEqual(manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "-1", "step_type": "call", "instruction_text": "Nope",
        }).status_code, 400)
        self.assertEqual(manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "abc", "step_type": "call", "instruction_text": "Nope",
        }).status_code, 400)

        # SDR cannot add steps.
        sdr = self.login("riya@example.test")
        sdr_csrf, _ = self.csrf_from(sdr, f"/campaigns/{self.campaign_id}")
        self.assertEqual(sdr.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": sdr_csrf, "day_offset": "1", "step_type": "call", "instruction_text": "Blocked",
        }).status_code, 403)

        with closing(connect(self.database)) as connection:
            steps = connection.execute(
                "SELECT step_order, day_offset, step_type, instruction_text FROM campaign_steps WHERE campaign_id = ? ORDER BY step_order",
                (self.campaign_id,),
            ).fetchall()
            self.assertEqual([tuple(row) for row in steps], [
                (1, 0, "linkedin_connect", "Send connection request."),
                (2, 0, "call", "Intro discovery call."),
                (3, 3, "linkedin_message", "Follow-up message."),
            ])
            audits = connection.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = 'campaign_step_created'"
            ).fetchone()[0]
            self.assertEqual(audits, 3)

        detail_html = manager.get(f"/campaigns/{self.campaign_id}").data.decode()
        self.assertIn("Step 1 - LinkedIn connect (Day 0)", detail_html)
        self.assertIn("Step 2 - Call (Day 0)", detail_html)
        self.assertIn("Step 3 - LinkedIn message (Day 3)", detail_html)

    def test_ac2_due_date_catchup_guards_kind_mapping_and_dedup(self):
        manager = self.login("manager@example.test")
        csrf, _ = self.csrf_from(manager, f"/campaigns/{self.campaign_id}")
        manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "2", "step_type": "linkedin_connect",
            "instruction_text": "Connect with event lead.",
        })
        manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "5", "step_type": "call",
            "instruction_text": "Call to book discovery.",
        })
        # Member joined 2026-12-20 -> step 1 due 2026-12-22, step 2 due 2026-12-25.
        m1 = self.add_member(self.campaign_id, self.person_1, added_at="2026-12-20T09:00:00+00:00")
        # Unassigned account member should never produce a task.
        self.add_member(self.campaign_id, self.person_unassigned, added_at="2026-12-10T09:00:00+00:00")
        # Suppressed member should never produce a task.
        self.add_member(self.campaign_id, self.person_2, added_at="2026-12-10T09:00:00+00:00")
        with closing(connect(self.database)) as connection, connection:
            save_suppression_rule(connection, "email", "blair@beta.org", "opt_out", self.admin_id, self.now)

        # Paused campaign member should never produce a task.
        paused_csrf, _ = self.csrf_from(manager, f"/campaigns/{self.paused_campaign_id}")
        manager.post(f"/campaigns/{self.paused_campaign_id}/steps", data={
            "csrf_token": paused_csrf, "day_offset": "0", "step_type": "call", "instruction_text": "Paused step",
        })
        # Use a distinct person on account 1? person_1 already active in campaign_1, so add as paused member.
        self.add_member(self.paused_campaign_id, self.person_1, added_at="2026-12-10T09:00:00+00:00", status="paused")

        with closing(connect(self.database)) as connection:
            store = CampaignStore(connection)
            # Before due date (2026-12-21): no task created.
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 21), self.now), 0)
            # Catch-up after due date (2026-12-23): exactly 1 task created for m1 step 1.
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 23), self.now), 1)
            # Re-running is strictly idempotent.
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 23), self.now), 0)
            rows = connection.execute("SELECT * FROM tasks ORDER BY id").fetchall()
            self.assertEqual(len(rows), 1)
            task = rows[0]
            self.assertEqual(task["owner_id"], self.riya_id)
            self.assertEqual(task["account_id"], self.account_1)
            self.assertEqual(task["person_id"], self.person_1)
            self.assertEqual(task["campaign_member_id"], m1)
            self.assertEqual(task["kind"], "linkedin")
            self.assertEqual(task["due_on"], "2026-12-22")
            self.assertEqual(task["note"], "Connect with event lead.")
            self.assertEqual(task["status"], "open")

            # Verify partial unique index prevents duplicate task at the database level.
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    INSERT INTO tasks(account_id, person_id, owner_id, title, kind, due_on, status,
                                      campaign_member_id, campaign_step_id)
                    VALUES (?, ?, ?, 'Dup', 'linkedin', '2026-12-22', 'open', ?, ?)
                """, (self.account_1, self.person_1, self.riya_id, task["campaign_member_id"], task["campaign_step_id"]))

    def test_ac3_log_activity_completes_exact_task_and_isolates_members(self):
        manager = self.login("manager@example.test")
        csrf, _ = self.csrf_from(manager, f"/campaigns/{self.campaign_id}")
        manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "0", "step_type": "linkedin_connect", "instruction_text": "Connect",
        })
        manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "0", "step_type": "call", "instruction_text": "Follow-up call",
        })
        manager.post(f"/campaigns/{self.campaign_id}/steps", data={
            "csrf_token": csrf, "day_offset": "0", "step_type": "linkedin_message", "instruction_text": "Final DM",
        })
        m1 = self.add_member(self.campaign_id, self.person_1, added_at="2026-12-22T08:00:00+00:00")
        m2 = self.add_member(self.campaign_id, self.person_2, added_at="2026-12-22T08:00:00+00:00")

        with closing(connect(self.database)) as connection:
            store = CampaignStore(connection)
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 22), self.now), 2)
            t1 = connection.execute("SELECT id, campaign_step_id FROM tasks WHERE campaign_member_id = ?", (m1,)).fetchone()
            t2 = connection.execute("SELECT id, campaign_step_id FROM tasks WHERE campaign_member_id = ?", (m2,)).fetchone()

        # SDR sees Today's Log activity link carrying task_id.
        sdr = self.login("riya@example.test")
        today_html = sdr.get("/today").data.decode()
        self.assertIn(f"task_id={t1['id']}", today_html)

        # Logging an unrelated activity (no task_id) must NOT complete the step task.
        form_url = f"/accounts/{self.account_1}/activities/new?person_id={self.person_1}"
        form_csrf, _ = self.csrf_from(sdr, form_url)
        resp = sdr.post(f"/accounts/{self.account_1}/activities", data={
            "csrf_token": form_csrf, "action_key": "unrelated-1", "revision": "1",
            "person_id": str(self.person_1), "channel": "note", "outcome": "noted", "note": "Research note",
        })
        self.assertIn(resp.status_code, (302, 303))
        with closing(connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT status FROM tasks WHERE id = ?", (t1["id"],)).fetchone()[0], "open")

        # Opening the activity form with task_id renders hidden input; submitting completes exact task atomically.
        step_form_url = f"/accounts/{self.account_1}/activities/new?person_id={self.person_1}&task_id={t1['id']}"
        step_csrf, step_html = self.csrf_from(sdr, step_form_url)
        self.assertIn(f'name="task_id" value="{t1["id"]}"'.encode(), step_html)
        resp = sdr.post(f"/accounts/{self.account_1}/activities", data={
            "csrf_token": step_csrf, "action_key": "step-done-1", "revision": "1",
            "person_id": str(self.person_1), "channel": "linkedin", "outcome": "connection_sent",
            "note": "Sent LinkedIn connect", "task_id": str(t1["id"]),
        })
        self.assertIn(resp.status_code, (302, 303))

        with closing(connect(self.database)) as connection:
            task1 = connection.execute("SELECT status, completed_at FROM tasks WHERE id = ?", (t1["id"],)).fetchone()
            task2 = connection.execute("SELECT status FROM tasks WHERE id = ?", (t2["id"],)).fetchone()
            self.assertEqual(task1["status"], "done")
            self.assertIsNotNone(task1["completed_at"])
            first_completed_at = task1["completed_at"]
            self.assertEqual(task2["status"], "open")

        # HTTP-level idempotent replay with the same action_key and task_id at a later timestamp
        # must not create a duplicate activity, overwrite completed_at, close another task, or advance twice.
        later = self.now + timedelta(hours=3)
        self.app.config["CRM_CLOCK"] = lambda: later
        replay_resp = sdr.post(f"/accounts/{self.account_1}/activities", data={
            "csrf_token": step_csrf, "action_key": "step-done-1", "revision": "1",
            "person_id": str(self.person_1), "channel": "linkedin", "outcome": "connection_sent",
            "note": "Sent LinkedIn connect", "task_id": str(t1["id"]),
        })
        self.assertIn(replay_resp.status_code, (302, 303))
        self.app.config["CRM_CLOCK"] = lambda: self.now

        with closing(connect(self.database)) as connection:
            task1_after = connection.execute("SELECT status, completed_at FROM tasks WHERE id = ?", (t1["id"],)).fetchone()
            task2_after = connection.execute("SELECT status FROM tasks WHERE id = ?", (t2["id"],)).fetchone()
            activity_count = connection.execute(
                "SELECT COUNT(*) FROM activities WHERE request_key = 'step-done-1'"
            ).fetchone()[0]
            self.assertEqual(task1_after["status"], "done")
            self.assertEqual(task1_after["completed_at"], first_completed_at)
            self.assertEqual(task2_after["status"], "open")
            self.assertEqual(activity_count, 1)
            store = CampaignStore(connection)
            # Advancing now creates Step 2 (call) ONLY once for m1; m2 stays blocked on Step 1.
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 22), self.now), 1)
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 22), self.now), 0)
            m1_tasks = connection.execute(
                "SELECT t.kind, t.status, cs.step_order FROM tasks t JOIN campaign_steps cs ON cs.id = t.campaign_step_id "
                "WHERE t.campaign_member_id = ? ORDER BY cs.step_order", (m1,)
            ).fetchall()
            self.assertEqual([tuple(r) for r in m1_tasks], [("linkedin", "done", 1), ("call", "open", 2)])
            m2_tasks = connection.execute(
                "SELECT t.kind, t.status, cs.step_order FROM tasks t JOIN campaign_steps cs ON cs.id = t.campaign_step_id "
                "WHERE t.campaign_member_id = ? ORDER BY cs.step_order", (m2,)
            ).fetchall()
            self.assertEqual([tuple(r) for r in m2_tasks], [("linkedin", "open", 1)])

            m1_step2_id = connection.execute(
                "SELECT t.id FROM tasks t JOIN campaign_steps cs ON cs.id = t.campaign_step_id "
                "WHERE t.campaign_member_id = ? AND cs.step_order = 2", (m1,)
            ).fetchone()[0]

        # Completing via /tasks/<id> (Mark complete) also advances to Step 3 (linkedin_message -> kind='linkedin').
        today_csrf, _ = self.csrf_from(sdr, "/today")
        done_resp = sdr.post(f"/tasks/{m1_step2_id}", data={
            "csrf_token": today_csrf, "action": "complete", "return_to": "/today",
        })
        self.assertIn(done_resp.status_code, (302, 303))
        with closing(connect(self.database)) as connection:
            store = CampaignStore(connection)
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 22), self.now), 1)
            m1_tasks = connection.execute(
                "SELECT t.kind, t.status, cs.step_order FROM tasks t JOIN campaign_steps cs ON cs.id = t.campaign_step_id "
                "WHERE t.campaign_member_id = ? ORDER BY cs.step_order", (m1,)
            ).fetchall()
            self.assertEqual([tuple(r) for r in m1_tasks], [
                ("linkedin", "done", 1), ("call", "done", 2), ("linkedin", "open", 3),
            ])

    def test_completion_anchored_late_shift_timezone_and_null_guard(self):
        with closing(connect(self.database)) as connection, connection:
            s1 = connection.execute("""
                INSERT INTO campaign_steps(campaign_id, step_order, day_offset, step_type, instruction_text)
                VALUES (?, 1, 0, 'linkedin_connect', 'Connect first')
            """, (self.campaign_id,)).lastrowid
            s2 = connection.execute("""
                INSERT INTO campaign_steps(campaign_id, step_order, day_offset, step_type, instruction_text)
                VALUES (?, 2, 2, 'linkedin_message', 'Message after 2 days')
            """, (self.campaign_id,)).lastrowid
            s3 = connection.execute("""
                INSERT INTO campaign_steps(campaign_id, step_order, day_offset, step_type, instruction_text)
                VALUES (?, 3, 5, 'call', 'Call after 5 days')
            """, (self.campaign_id,)).lastrowid
        # m1 joins Dec 1 10:00 UTC (Dec 1 in Asia/Kolkata).
        # m2 joins Dec 2 20:00 UTC (Dec 3 in Asia/Kolkata - tests UTC-to-IST boundary).
        m1 = self.add_member(self.campaign_id, self.person_1, added_at="2026-12-01T10:00:00+00:00")
        m2 = self.add_member(self.campaign_id, self.person_2, added_at="2026-12-02T20:00:00+00:00")
        # Unassigned account member stays skipped; naive timestamp also safely skipped.
        self.add_member(self.campaign_id, self.person_unassigned, added_at="2026-12-01T10:00:00")

        with closing(connect(self.database)) as connection:
            store = CampaignStore(connection)
            # On Dec 2: m1 Step 1 is due (Dec 1); m2 Step 1 is NOT due yet (IST Dec 3).
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 2), self.now, timezone_name="Asia/Kolkata"), 1)
            m1_t1 = connection.execute(
                "SELECT id, due_on FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?", (m1, s1)
            ).fetchone()
            self.assertEqual(m1_t1["due_on"], "2026-12-01")
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM tasks WHERE campaign_member_id = ?", (m2,)
            ).fetchone())

            # On Dec 3: m2 Step 1 becomes due with due_on = 2026-12-03 (not 2026-12-02 UTC).
            with transaction(connection):
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 3), self.now, timezone_name="Asia/Kolkata"), 1)
            m2_t1 = connection.execute(
                "SELECT id, due_on FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?", (m2, s1)
            ).fetchone()
            self.assertEqual(m2_t1["due_on"], "2026-12-03")

            # m1 completes Step 1 LATE on Dec 4 (10:00 UTC) -> Step 2 (day_offset=2) must NOT appear on Dec 5,
            # and must become due on Dec 6 (not Dec 3).
            with transaction(connection):
                connection.execute(
                    "UPDATE tasks SET status = 'done', completed_at = '2026-12-04T10:00:00+00:00' WHERE id = ?",
                    (m1_t1["id"],),
                )
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 5), self.now, timezone_name="Asia/Kolkata"), 0)
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 6), self.now, timezone_name="Asia/Kolkata"), 1)
            m1_t2 = connection.execute(
                "SELECT id, due_on FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?", (m1, s2)
            ).fetchone()
            self.assertEqual(m1_t2["due_on"], "2026-12-06")

            # Repeated completion attempt must preserve the first completed_at timestamp.
            with transaction(connection):
                connection.execute("""
                    UPDATE tasks SET status = 'done', completed_at = '2026-12-09T10:00:00+00:00'
                    WHERE id = ? AND status != 'done'
                """, (m1_t1["id"],))
            self.assertEqual(
                connection.execute("SELECT completed_at FROM tasks WHERE id = ?", (m1_t1["id"],)).fetchone()[0],
                "2026-12-04T10:00:00+00:00",
            )

            # m1 completes Step 2 on Dec 7 -> Step 3 (day_offset=5) becomes due Dec 12 (not Dec 11).
            with transaction(connection):
                connection.execute(
                    "UPDATE tasks SET status = 'done', completed_at = '2026-12-07T08:00:00+00:00' WHERE id = ?",
                    (m1_t2["id"],),
                )
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 11), self.now, timezone_name="Asia/Kolkata"), 0)
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 12), self.now, timezone_name="Asia/Kolkata"), 1)
            m1_t3 = connection.execute(
                "SELECT due_on FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?", (m1, s3)
            ).fetchone()
            self.assertEqual(m1_t3["due_on"], "2026-12-12")

            # m2 completes Step 1 with NULL completed_at -> Step 2 must be skipped safely (no fallback to added_at).
            with transaction(connection):
                connection.execute("UPDATE tasks SET status = 'done', completed_at = NULL WHERE id = ?", (m2_t1["id"],))
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 20), self.now, timezone_name="Asia/Kolkata"), 0)
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?", (m2, s2)
            ).fetchone())

            # Naive completed_at timestamp must also be skipped safely.
            with transaction(connection):
                connection.execute(
                    "UPDATE tasks SET completed_at = '2026-12-04T10:00:00' WHERE id = ?", (m2_t1["id"],)
                )
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 20), self.now, timezone_name="Asia/Kolkata"), 0)
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?", (m2, s2)
            ).fetchone())

            # Late-UTC completed_at crossing Asia/Kolkata midnight:
            # 2026-12-04T20:00:00+00:00 is 2026-12-05 01:30 IST, so Step 2 (day_offset=2)
            # must stay blocked on Dec 6 and become due on Dec 7 (not Dec 6).
            with transaction(connection):
                connection.execute(
                    "UPDATE tasks SET completed_at = '2026-12-04T20:00:00+00:00' WHERE id = ?", (m2_t1["id"],)
                )
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 6), self.now, timezone_name="Asia/Kolkata"), 0)
                self.assertEqual(advance_campaign_steps(store, date(2026, 12, 7), self.now, timezone_name="Asia/Kolkata"), 1)
            m2_t2 = connection.execute(
                "SELECT due_on FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?", (m2, s2)
            ).fetchone()
            self.assertEqual(m2_t2["due_on"], "2026-12-07")

    def test_worker_run_pass_creates_due_step_task(self):
        with closing(connect(self.database)) as connection, connection:
            connection.execute("""
                INSERT INTO campaign_steps(campaign_id, step_order, day_offset, step_type, instruction_text)
                VALUES (?, 1, 0, 'call', 'Worker-created call')
            """, (self.campaign_id,))
        self.add_member(self.campaign_id, self.person_1, added_at="2026-12-22T06:00:00+00:00")
        with closing(connect(self.database)) as connection:
            with patch.object(worker.workflow_store, "utcnow", return_value=self.now):
                worker.run_pass(connection, self.directory, self.directory)
            row = connection.execute(
                "SELECT kind, note, owner_id FROM tasks WHERE campaign_member_id IS NOT NULL"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual((row["kind"], row["note"], row["owner_id"]), ("call", "Worker-created call", self.riya_id))

    def test_sqlite_upgrade_adds_campaign_steps_and_task_links_idempotently(self):
        legacy_db = self.directory / "legacy.sqlite3"
        initialize_crm(legacy_db)
        with closing(connect(legacy_db)) as connection:
            initialize_workflow(connection)
            initialize_campaigns(connection)
            initialize_campaigns(connection)
            task_cols = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
            self.assertIn("campaign_member_id", task_cols)
            self.assertIn("campaign_step_id", task_cols)
            step_cols = {row[1] for row in connection.execute("PRAGMA table_info(campaign_steps)")}
            self.assertEqual(step_cols, {"id", "campaign_id", "step_order", "day_offset", "step_type", "instruction_text"})


@unittest.skipUnless(os.environ.get("CRM_TEST_POSTGRES_URL"), "Set CRM_TEST_POSTGRES_URL to test PostgreSQL.")
class PostgresR504CampaignStepsTest(unittest.TestCase):
    def test_campaign_steps_and_task_links_idempotent_on_postgres(self):
        from test_postgres_pilot import PostgresDatabase

        helper = PostgresDatabase()
        helper.addCleanup = self.addCleanup
        helper.fail = self.fail
        dsn = helper.database_target()
        initialize_crm(dsn)
        with closing(connect(dsn)) as connection:
            initialize_workflow(connection)
            initialize_campaigns(connection)
            initialize_campaigns(connection)
            with connection:
                actor_id = connection.execute(
                    "INSERT INTO users(name, email, role, timezone, password_hash) VALUES ('M', 'r504@test.invalid', 'manager', 'UTC', 'h') RETURNING id"
                ).fetchone()[0]
                owner_id = connection.execute(
                    "INSERT INTO users(name, email, role, timezone, password_hash) VALUES ('S', 'r504s@test.invalid', 'sdr', 'UTC', 'h') RETURNING id"
                ).fetchone()[0]
                acct_id = connection.execute(
                    "INSERT INTO accounts(identity_key, name, domain, organization_type) VALUES ('r504-pg', 'Org PG', 'org504.test', 'Association')"
                ).lastrowid
                connection.execute(
                    "INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'assigned', 1, '2026-12-20T00:00:00+00:00')",
                    (acct_id, owner_id),
                )
                person_id = connection.execute(
                    "INSERT INTO people(account_id, name, email, origin) VALUES (?, 'P', 'p@org504.test', 'demo')", (acct_id,)
                ).lastrowid
                cid = connection.execute(
                    "INSERT INTO campaigns(name, created_by, owner_id, channel, status, created_at) VALUES ('PG Camp', ?, ?, 'multi', 'active', '2026-12-20T00:00:00+00:00')",
                    (actor_id, actor_id),
                ).lastrowid
                mid = connection.execute(
                    "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, '2026-12-20T00:00:00+00:00', 'active') RETURNING id",
                    (cid, person_id, actor_id),
                ).fetchone()[0]
            store = CampaignStore(connection)
            with transaction(connection):
                step_id, order = store.create_campaign_step(
                    cid, day_offset=0, step_type="linkedin_connect", instruction_text="PG connect",
                )
                step2_id, order2 = store.create_campaign_step(
                    cid, day_offset=2, step_type="call", instruction_text="PG call",
                )
                self.assertEqual((order, order2), (1, 2))
                self.assertIsNotNone(step_id)
                self.assertIsNotNone(step2_id)
                created_1 = advance_campaign_steps(
                    store, date(2026, 12, 20), datetime(2026, 12, 20, 10, tzinfo=timezone.utc), timezone_name="UTC"
                )
                created_2 = advance_campaign_steps(
                    store, date(2026, 12, 20), datetime(2026, 12, 20, 10, tzinfo=timezone.utc), timezone_name="UTC"
                )
            self.assertEqual((created_1, created_2), (1, 0))
            row = connection.execute(
                "SELECT id, campaign_member_id, campaign_step_id, kind, status FROM tasks WHERE campaign_member_id = ?",
                (mid,),
            ).fetchone()
            self.assertEqual((row["campaign_member_id"], row["campaign_step_id"], row["kind"], row["status"]),
                             (mid, step_id, "linkedin", "open"))
            # Complete Step 1 on Dec 22 -> Step 2 (day_offset=2) must NOT appear on Dec 23, appears on Dec 24.
            with transaction(connection):
                connection.execute(
                    "UPDATE tasks SET status = 'done', completed_at = '2026-12-22T12:00:00+00:00' WHERE id = ?",
                    (row["id"],),
                )
                early = advance_campaign_steps(
                    store, date(2026, 12, 23), datetime(2026, 12, 23, 10, tzinfo=timezone.utc), timezone_name="UTC"
                )
                due = advance_campaign_steps(
                    store, date(2026, 12, 24), datetime(2026, 12, 24, 10, tzinfo=timezone.utc), timezone_name="UTC"
                )
            self.assertEqual((early, due), (0, 1))
            row2 = connection.execute(
                "SELECT due_on, kind, status FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?",
                (mid, step2_id),
            ).fetchone()
            self.assertEqual((row2["due_on"], row2["kind"], row2["status"]), ("2026-12-24", "call", "open"))


if __name__ == "__main__":
    unittest.main()
