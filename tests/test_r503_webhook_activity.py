"""Focused acceptance tests for R5-03 webhook activity logging."""

import hashlib
import hmac
import json
import os
import re
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import create_app
from campaign_store import CampaignStore, initialize as initialize_campaigns
from crm_core.campaign import record_sequence_event
from crm_store import connect, import_snapshot, initialize as initialize_crm
from workflow_store import DEMO_PASSWORD, initialize as initialize_workflow, save_suppression_rule, timestamp, transaction


class R503WebhookActivityTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(__file__).resolve().parents[1] / "instance" / f"test-r503-{uuid4().hex}"
        self.directory.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.database = self.directory / "r503.sqlite3"
        self.now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        self.secret = "r503-offline-webhook-secret"
        imported = import_snapshot(self.database, {
            "acct": {"name": "Assoc One", "domain": "assocone.org", "organization_type": "Association"},
        }, [{
            "source": "cvent", "source_id": "evt-1", "source_url": "https://example.test/e1",
            "source_file": "fixture.json", "identity_key": "acct", "reason": None,
            "details": {"event_name": "Summit", "start_date_iso": "2027-06-15"},
            "raw": {"event_name": "Summit"},
        }])
        self.account_id = imported["accounts"][0]["id"]
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.app.config["CRM_CLOCK"] = lambda: self.now
        self.app.config["CRM_SEQ_WEBHOOK_SECRET"] = self.secret
        with closing(connect(self.database)) as connection, connection:
            self.riya_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            self.admin_id = connection.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            connection.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'assigned', 1, ?)
            """, (self.account_id, self.riya_id, timestamp(self.now)))
            self.person_id = connection.execute("""
                INSERT INTO people(account_id, name, email, persona, unlocked, email_verified, outreach_status, status, origin)
                VALUES (?, 'Taylor Lead', 'taylor@assocone.org', 'P1', 1, 1, 'in_sequence', 'in_sequence', 'demo')
            """, (self.account_id,)).lastrowid
            self.bounce_person_id = connection.execute("""
                INSERT INTO people(account_id, name, email, persona, unlocked, email_verified, outreach_status, status, origin)
                VALUES (?, 'Bounce Lead', 'bounce@assocone.org', 'P1', 1, 1, 'in_sequence', 'in_sequence', 'demo')
            """, (self.account_id,)).lastrowid
            self.unsub_person_id = connection.execute("""
                INSERT INTO people(account_id, name, email, persona, unlocked, email_verified, outreach_status, status, origin)
                VALUES (?, 'Unsub Lead', 'unsub@assocone.org', 'P1', 1, 1, 'in_sequence', 'in_sequence', 'demo')
            """, (self.account_id,)).lastrowid
            c1 = connection.execute("INSERT INTO campaigns(name, created_by, created_at) VALUES ('Camp 1', ?, ?)", (self.admin_id, timestamp(self.now))).lastrowid
            c2 = connection.execute("INSERT INTO campaigns(name, created_by, created_at) VALUES ('Camp 2', ?, ?)", (self.admin_id, timestamp(self.now))).lastrowid
            c3 = connection.execute("INSERT INTO campaigns(name, created_by, created_at) VALUES ('Camp 3', ?, ?)", (self.admin_id, timestamp(self.now))).lastrowid
            self.member_id = connection.execute(
                "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, ?, 'active')",
                (c1, self.person_id, self.riya_id, timestamp(self.now)),
            ).lastrowid
            self.finished_member_id = connection.execute(
                "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, ?, 'finished')",
                (c2, self.person_id, self.riya_id, timestamp(self.now)),
            ).lastrowid
            self.removed_member_id = connection.execute(
                "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status, removed_reason) VALUES (?, ?, ?, ?, 'removed', 'Old reason')",
                (c3, self.person_id, self.riya_id, timestamp(self.now)),
            ).lastrowid
            self.bounce_member_id = connection.execute(
                "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, ?, 'active')",
                (c1, self.bounce_person_id, self.riya_id, timestamp(self.now)),
            ).lastrowid
            self.unsub_member_id = connection.execute(
                "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, ?, 'active')",
                (c1, self.unsub_person_id, self.riya_id, timestamp(self.now)),
            ).lastrowid
            # Add an overdue task on same account to prove reply sorts above tasks on Today.
            connection.execute("""
                INSERT INTO tasks(account_id, owner_id, title, due_on, status)
                VALUES (?, ?, 'Overdue task', '2026-12-20', 'open')
            """, (self.account_id, self.riya_id))

    def cleanup(self):
        for path in self.directory.iterdir():
            path.unlink()
        self.directory.rmdir()

    def post_signed(self, payload, *, secret=None, signature=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
        key = self.secret if secret is None else secret
        sig = signature if signature is not None else ("sha256=" + hmac.new(key.encode("utf-8"), body, hashlib.sha256).hexdigest())
        return self.app.test_client().post(
            "/api/sequencer/events",
            data=body,
            content_type="application/json",
            headers={"X-Nunify-Signature": sig} if sig else {},
        )

    def login(self, email):
        client = self.app.test_client()
        token = re.search(rb'name="csrf_token"\s+value="([^"]+)"', client.get("/login").data)[1].decode()
        resp = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": token})
        self.assertIn(resp.status_code, (302, 303))
        return client

    def test_signature_validation_and_missing_secret(self):
        event = {"event_id": "sig-1", "member_id": self.member_id, "type": "sent"}
        self.assertEqual(self.post_signed(event, signature="").status_code, 401)
        self.assertEqual(self.post_signed(event, signature="sha256=invalid").status_code, 401)
        self.assertEqual(self.post_signed(b"{not-json", secret=self.secret).status_code, 400)
        self.app.config["CRM_SEQ_WEBHOOK_SECRET"] = ""
        with patch.dict(os.environ, {"CRM_SEQ_WEBHOOK_SECRET": ""}):
            self.assertEqual(self.post_signed(event).status_code, 503)

    def test_all_six_events_counters_today_priority_historical_pause_and_idempotency(self):
        # 1) sent -> outbound webhook activity, stage working, 0 opens/clicks
        r_sent = self.post_signed({"event_id": "ev-sent-1", "member_id": self.member_id, "type": "sent"})
        self.assertEqual(r_sent.status_code, 201)
        # 2) opened -> increments open_count only, NO activity
        r_open_1 = self.post_signed({"event_id": "ev-open-1", "member_id": self.member_id, "type": "opened"})
        r_open_dup = self.post_signed({"event_id": "ev-open-1", "member_id": self.member_id, "type": "opened"})
        r_open_2 = self.post_signed({"event_id": "ev-open-2", "member_id": self.member_id, "type": "opened"})
        self.assertEqual((r_open_1.status_code, r_open_dup.get_json(), r_open_2.status_code),
                         (201, {"status": "already_recorded"}, 201))
        # Conflicting payload for existing event_id returns 409 and changes nothing.
        self.assertEqual(
            self.post_signed({"event_id": "ev-open-1", "member_id": self.member_id, "type": "clicked"}).status_code,
            409,
        )
        # 3) clicked -> increments click_count only, NO activity
        r_click = self.post_signed({"event_id": "ev-click-1", "member_id": self.member_id, "type": "clicked"})
        r_click_dup = self.post_signed({"event_id": "ev-click-1", "member_id": self.member_id, "type": "clicked"})
        self.assertEqual((r_click.status_code, r_click_dup.get_json()), (201, {"status": "already_recorded"}))

        with closing(connect(self.database)) as connection:
            member = connection.execute(
                "SELECT open_count, click_count, status FROM campaign_members WHERE id = ?", (self.member_id,)
            ).fetchone()
            self.assertEqual((member["open_count"], member["click_count"], member["status"]), (2, 1, "active"))
            activities = connection.execute("SELECT outcome, direction, source FROM activities WHERE person_id = ?", (self.person_id,)).fetchall()
            self.assertEqual([tuple(a) for a in activities], [("sent", "outbound", "webhook")])
            stage = connection.execute("SELECT stage FROM account_work WHERE account_id = ?", (self.account_id,)).fetchone()[0]
            self.assertEqual(stage, "working")

        # 4) replied -> inbound webhook activity, status=replied, top of Today queue, pauses ACTIVE ONLY
        r_reply = self.post_signed({"event_id": "ev-reply-1", "member_id": self.member_id, "type": "replied", "note": "Interested"})
        r_reply_dup = self.post_signed({"event_id": "ev-reply-1", "member_id": self.member_id, "type": "replied", "note": "Interested"})
        self.assertEqual((r_reply.status_code, r_reply_dup.get_json()), (201, {"status": "already_recorded"}))

        with closing(connect(self.database)) as connection:
            statuses = {
                row["id"]: (row["status"], row["removed_reason"])
                for row in connection.execute("SELECT id, status, removed_reason FROM campaign_members WHERE person_id = ?", (self.person_id,))
            }
            self.assertEqual(statuses[self.member_id], ("paused", ""))
            # Historical rows MUST remain untouched!
            self.assertEqual(statuses[self.finished_member_id], ("finished", ""))
            self.assertEqual(statuses[self.removed_member_id], ("removed", "Old reason"))
            person_status = connection.execute("SELECT outreach_status FROM people WHERE id = ?", (self.person_id,)).fetchone()[0]
            self.assertEqual(person_status, "replied")
            acts = connection.execute("SELECT outcome, direction, source FROM activities WHERE person_id = ? ORDER BY id", (self.person_id,)).fetchall()
            self.assertEqual([tuple(a) for a in acts], [("sent", "outbound", "webhook"), ("replied", "inbound", "webhook")])

        riya = self.login("riya@example.test")
        today_html = riya.get("/today").data.decode("utf-8")
        self.assertIn("Replies and inbound needing response", today_html)
        self.assertLess(today_html.index("Unanswered reply"), today_html.index("Overdue task"))

        # 5) bounced -> bounced + do_not_contact
        self.assertEqual(self.post_signed({"event_id": "ev-bounce-1", "member_id": self.bounce_member_id, "type": "bounced"}).status_code, 201)
        # 6) unsubscribed -> opted_out + do_not_contact + suppression; late bounce preserves opted_out
        self.assertEqual(self.post_signed({"event_id": "ev-unsub-1", "member_id": self.unsub_member_id, "type": "unsubscribed"}).status_code, 201)
        self.assertEqual(self.post_signed({"event_id": "ev-unsub-1", "member_id": self.unsub_member_id, "type": "unsubscribed"}).get_json(), {"status": "already_recorded"})
        self.assertEqual(self.post_signed({"event_id": "ev-late-bounce", "member_id": self.unsub_member_id, "type": "bounced"}).status_code, 201)

        with closing(connect(self.database)) as connection:
            b = connection.execute("SELECT outreach_status, do_not_contact FROM people WHERE id = ?", (self.bounce_person_id,)).fetchone()
            self.assertEqual((b["outreach_status"], b["do_not_contact"]), ("bounced", 1))
            u = connection.execute("SELECT outreach_status, do_not_contact FROM people WHERE id = ?", (self.unsub_person_id,)).fetchone()
            self.assertEqual((u["outreach_status"], u["do_not_contact"]), ("opted_out", 1))
            unsub_rule = connection.execute("SELECT reason, source FROM suppression WHERE kind = 'email' AND value = 'unsub@assocone.org'").fetchall()
            self.assertEqual([tuple(r) for r in unsub_rule], [("opt_out", "sequencer")])

    def test_reply_bounce_unsub_enqueue_durable_stop_intents_and_retry(self):
        from crm_core.sequencer import SequencerCredential, StopResult
        from crm_core.sequencer_stops import MAX_STOP_ATTEMPTS, process_stop_intents
        from sequencer_store import SqlStopIntentStore

        with closing(connect(self.database)) as connection, connection:
            c1 = connection.execute("SELECT campaign_id FROM campaign_members WHERE id = ?", (self.member_id,)).fetchone()[0]
            connection.execute("UPDATE campaigns SET sequencer_sequence_id = 'seq-apollo-1' WHERE id = ?", (c1,))

        # Invalid external_contact_id type rejected cleanly.
        self.assertEqual(
            self.post_signed({"event_id": "ev-bad-ext", "member_id": self.member_id, "type": "replied", "external_contact_id": 123}).status_code,
            400,
        )

        # Reply WITHOUT external_contact_id enqueues pending intent -> skipped_no_external_id visibly on campaign page.
        self.assertEqual(
            self.post_signed({"event_id": "ev-reply-noext", "member_id": self.member_id, "type": "replied", "note": "Ping"}).status_code,
            201,
        )
        # Duplicate delivery does NOT duplicate stop intent.
        self.assertEqual(
            self.post_signed({"event_id": "ev-reply-noext", "member_id": self.member_id, "type": "replied", "note": "Ping"}).get_json(),
            {"status": "already_recorded"},
        )
        # Bounce WITH external_contact_id pauses via SequencerAdapter.remove_or_pause_contact.
        self.assertEqual(
            self.post_signed({
                "event_id": "ev-bounce-ext",
                "member_id": self.bounce_member_id,
                "type": "bounced",
                "external_contact_id": "apollo-cnt-2",
            }).status_code,
            201,
        )
        # Unsubscribe WITH external_contact_id exercises retry -> permanent failure after MAX_STOP_ATTEMPTS.
        self.assertEqual(
            self.post_signed({
                "event_id": "ev-unsub-ext",
                "member_id": self.unsub_member_id,
                "type": "unsubscribed",
                "external_contact_id": "apollo-cnt-3",
            }).status_code,
            201,
        )

        class OfflinePauseAdapter:
            def __init__(self):
                self.calls = []

            def remove_or_pause_contact(self, credential, sequence_id, contact_id, *, action="pause"):
                self.calls.append((sequence_id, contact_id, action))
                if contact_id == "apollo-cnt-3":
                    raise RuntimeError("Apollo 503 temporary outage")
                return StopResult(sequence_id=sequence_id, contact_ids=(contact_id,), action=action, provider_mode="mark_as_finished")

        adapter = OfflinePauseAdapter()
        cred = SequencerCredential(api_key="offline-double-key")
        with closing(connect(self.database)) as connection, connection:
            stop_store = SqlStopIntentStore(connection)
            # Only active rows paused by webhook should enqueue (never finished/removed historical rows).
            reasons = {
                row["member_id"]: (row["reason"], row["external_contact_id"], row["external_sequence_id"], row["state"])
                for row in connection.execute("SELECT member_id, reason, external_contact_id, external_sequence_id, state FROM sequencer_stop_intents")
            }
            self.assertEqual(reasons, {
                self.member_id: ("replied", "", "seq-apollo-1", "pending"),
                self.bounce_member_id: ("bounced", "apollo-cnt-2", "seq-apollo-1", "pending"),
                self.unsub_member_id: ("unsubscribed", "apollo-cnt-3", "seq-apollo-1", "pending"),
            })
            first = process_stop_intents(stop_store, adapter, clock=lambda: self.now, credential=cred)
            self.assertEqual(first, {"sent": 1, "skipped": 1, "retried": 1, "failed": 0})
            self.assertEqual(adapter.calls[:2], [
                ("seq-apollo-1", "apollo-cnt-2", "pause"),
                ("seq-apollo-1", "apollo-cnt-3", "pause"),
            ])
            # Exhaust remaining retries for apollo-cnt-3.
            for _ in range(MAX_STOP_ATTEMPTS - 1):
                res = process_stop_intents(stop_store, adapter, clock=lambda: self.now, credential=cred)
            self.assertEqual(res, {"sent": 0, "skipped": 0, "retried": 0, "failed": 1})
            states = {
                row["member_id"]: row["state"]
                for row in connection.execute("SELECT member_id, state FROM sequencer_stop_intents")
            }
            self.assertEqual(states, {
                self.member_id: "skipped_no_external_id",
                self.bounce_member_id: "sent",
                self.unsub_member_id: "failed",
            })

        # Both skipped_no_external_id and failed remain visible on /campaigns/<id>.
        admin = self.login("admin@example.test")
        html = admin.get(f"/campaigns/{c1}").data.decode("utf-8")
        self.assertIn("Unresolved external sequence stops", html)
        self.assertIn("Taylor Lead", html)
        self.assertIn("Unsub Lead", html)
        self.assertNotIn("Bounce Lead</td>", html)

    def test_rollback_leaves_counters_and_sequence_events_unchanged(self):
        with closing(connect(self.database)) as connection:
            class FailingCounterStore(CampaignStore):
                def save_event(self, *args, **kwargs):
                    super().save_event(*args, **kwargs)
                    raise RuntimeError("simulated mid-transaction failure")

            with self.assertRaises(RuntimeError):
                with transaction(connection):
                    record_sequence_event(
                        FailingCounterStore(connection),
                        {"event_id": "ev-rollback", "member_id": self.member_id, "type": "opened"},
                        self.now,
                    )
            member = connection.execute("SELECT open_count, click_count FROM campaign_members WHERE id = ?", (self.member_id,)).fetchone()
            self.assertEqual((member["open_count"], member["click_count"]), (0, 0))
            self.assertIsNone(connection.execute("SELECT 1 FROM sequence_events WHERE id = 'ev-rollback'").fetchone())

    def test_additive_sqlite_upgrade_from_r502_adds_zero_counters(self):
        legacy_db = self.directory / "r502.sqlite3"
        initialize_crm(legacy_db)
        with closing(connect(legacy_db)) as connection:
            initialize_workflow(connection)
            actor_id = connection.execute(
                "INSERT INTO users(name, email, role, timezone, password_hash) VALUES ('A', 'a@test.invalid', 'admin', 'UTC', 'h')"
            ).lastrowid
            acct_id = connection.execute(
                "INSERT INTO accounts(identity_key, name, domain, organization_type) VALUES ('k', 'Org', 'org.test', 'Association')"
            ).lastrowid
            person_id = connection.execute(
                "INSERT INTO people(account_id, name, email, origin) VALUES (?, 'P', 'p@org.test', 'demo')", (acct_id,)
            ).lastrowid
            connection.executescript("""
                CREATE TABLE sales_views (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    organization_type TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '' CHECK (platform IN ('', 'cvent', 'unknown', 'none', 'unknown_or_none')),
                    created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL,
                    is_play INTEGER NOT NULL DEFAULT 0 CHECK (is_play IN (0, 1)),
                    description TEXT NOT NULL DEFAULT '', message_angle TEXT NOT NULL DEFAULT '',
                    min_members BIGINT CHECK (min_members IS NULL OR min_members >= 0),
                    event_window TEXT NOT NULL DEFAULT '' CHECK (event_window IN ('', '0-3', '4-9', '10-18', 'none')),
                    seed_key TEXT UNIQUE
                );
                CREATE TABLE campaigns (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    view_id INTEGER REFERENCES sales_views(id), created_by INTEGER NOT NULL REFERENCES users(id),
                    created_at TEXT NOT NULL, channel TEXT NOT NULL DEFAULT 'email',
                    sequencer_sequence_id TEXT NOT NULL DEFAULT '', owner_id INTEGER REFERENCES users(id),
                    status TEXT NOT NULL DEFAULT 'draft'
                );
                CREATE TABLE campaign_members (
                    id INTEGER PRIMARY KEY, campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
                    person_id INTEGER NOT NULL REFERENCES people(id), added_by INTEGER NOT NULL REFERENCES users(id),
                    added_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'finished', 'removed')),
                    removed_reason TEXT NOT NULL DEFAULT '', UNIQUE(campaign_id, person_id)
                );
                CREATE UNIQUE INDEX one_active_campaign ON campaign_members(person_id) WHERE status = 'active';
                CREATE TABLE sequence_events (
                    id TEXT PRIMARY KEY, member_id INTEGER NOT NULL REFERENCES campaign_members(id),
                    event_type TEXT NOT NULL, payload_hash TEXT NOT NULL,
                    activity_id INTEGER REFERENCES activities(id), occurred_at TEXT NOT NULL, received_at TEXT NOT NULL
                );
            """)
            with connection:
                cid = connection.execute("INSERT INTO campaigns(name, created_by, created_at) VALUES ('C', ?, '2026-01-01T00:00:00+00:00')", (actor_id,)).lastrowid
                mid = connection.execute("INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at) VALUES (?, ?, ?, '2026-01-01T00:00:00+00:00')", (cid, person_id, actor_id)).lastrowid
            initialize_campaigns(connection)
            initialize_campaigns(connection)
            row = connection.execute("SELECT open_count, click_count FROM campaign_members WHERE id = ?", (mid,)).fetchone()
            self.assertEqual((row["open_count"], row["click_count"]), (0, 0))


@unittest.skipUnless(os.environ.get("CRM_TEST_POSTGRES_URL"), "Set CRM_TEST_POSTGRES_URL for PostgreSQL verification.")
class PostgresR503WebhookActivityTest(unittest.TestCase):
    def test_additive_counters_migration_idempotent_on_postgres(self):
        from test_postgres_pilot import PostgresDatabase

        helper = PostgresDatabase()
        helper.addCleanup = self.addCleanup
        helper.fail = self.fail
        dsn = helper.database_target()
        initialize_crm(dsn)
        with closing(connect(dsn)) as connection:
            initialize_workflow(connection)
            with connection:
                actor_id = connection.execute(
                    "INSERT INTO users(name, email, role, timezone, password_hash) VALUES ('A', 'r503@test.invalid', 'admin', 'UTC', 'h') RETURNING id"
                ).fetchone()[0]
                acct_id = connection.execute(
                    "INSERT INTO accounts(identity_key, name, domain, organization_type) VALUES ('r503-pg', 'Org PG', 'orgpg.test', 'Association')"
                ).lastrowid
                person_id = connection.execute(
                    "INSERT INTO people(account_id, name, email, origin) VALUES (?, 'P', 'p@orgpg.test', 'demo')", (acct_id,)
                ).lastrowid
            initialize_campaigns(connection)
            # Simulate pre-R5-03 table lacking counter columns.
            with connection:
                cid = connection.execute("INSERT INTO campaigns(name, created_by, created_at) VALUES ('C PG', ?, '2026-01-01T00:00:00+00:00')", (actor_id,)).lastrowid
                mid = connection.execute("INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at) VALUES (?, ?, ?, '2026-01-01T00:00:00+00:00') RETURNING id", (cid, person_id, actor_id)).fetchone()[0]
            with connection:
                connection.execute("ALTER TABLE campaign_members DROP COLUMN open_count")
                connection.execute("ALTER TABLE campaign_members DROP COLUMN click_count")
            initialize_campaigns(connection)
            initialize_campaigns(connection)
            row = connection.execute("SELECT open_count, click_count FROM campaign_members WHERE id = ?", (mid,)).fetchone()
            self.assertEqual((row["open_count"], row["click_count"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
