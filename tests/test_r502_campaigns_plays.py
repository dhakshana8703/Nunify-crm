"""Focused verification for R5-02 campaigns, plays, eligibility, permissions, and migrations."""

import json
import os
import re
import unittest
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from app import create_app
from campaign_store import CampaignStore, initialize as initialize_campaigns
from crm_core.campaign import (
    SEEDED_PLAYS,
    CampaignError,
    eligibility_reason,
    enroll,
    matches_view,
)
from crm_core.sequencer import ConnectionSnapshot, MailboxSummary, SequenceSummary
from crm_store import connect, import_snapshot, initialize as initialize_crm
from sequencer_store import SqlSequencerStore, initialize as initialize_sequencer
from workflow_store import DEMO_PASSWORD, initialize as initialize_workflow, save_suppression_rule, timestamp


class R502CampaignsPlaysTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(__file__).resolve().parents[1] / "instance" / f"test-r502-{uuid4().hex}"
        self.directory.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.database = self.directory / "r502.sqlite3"
        self.now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        self.today = date(2026, 12, 22)
        imported = import_snapshot(self.database, {
            "assoc_cvent": {"name": "Assoc Cvent", "domain": "assoccvent.org", "organization_type": "Association"},
            "corp_cvent": {"name": "Corp Cvent", "domain": "corpcvent.com", "organization_type": "Corporate"},
            "agency_one": {"name": "Agency One", "domain": "agencyone.io", "organization_type": "Agency"},
            "greenfield": {"name": "Big Greenfield Assoc", "domain": "greenfieldassoc.org", "organization_type": "Association"},
            "timing_only": {"name": "Timing Summit Org", "domain": "timingsummit.org", "organization_type": "Corporate"},
            "unassigned": {"name": "Unassigned Assoc", "domain": "unassignedassoc.org", "organization_type": "Association"},
            "handed_off": {"name": "Handed Off Assoc", "domain": "handedoff.org", "organization_type": "Association"},
        }, [{
            "source": "cvent", "source_id": "evt-assoc-cvent", "source_url": "https://example.test/e1",
            "source_file": "fixture.json", "identity_key": "assoc_cvent", "reason": None,
            "details": {"event_name": "Assoc Annual", "start_date_iso": "2027-06-15"},
            "raw": {"event_name": "Assoc Annual"},
        }, {
            "source": "cvent", "source_id": "evt-corp-cvent", "source_url": "https://example.test/e2",
            "source_file": "fixture.json", "identity_key": "corp_cvent", "reason": None,
            "details": {"event_name": "Corp Conf", "start_date_iso": "2027-09-01"},
            "raw": {"event_name": "Corp Conf"},
        }])
        self.accounts = {row["identity_key"]: row["id"] for row in imported["accounts"]}
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.app.config["CRM_CLOCK"] = lambda: self.now
        with closing(connect(self.database)) as connection, connection:
            self.admin_id = connection.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()[0]
            self.manager_id = connection.execute("SELECT id FROM users WHERE email = 'manager@example.test'").fetchone()[0]
            self.riya_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            self.jordan_id = connection.execute("SELECT id FROM users WHERE email = 'jordan@example.test'").fetchone()[0]
            # Configure account facts matching the 5 seeded plays.
            connection.execute("UPDATE accounts SET platform='cvent', members=5000, next_event_date='2027-06-15' WHERE id=?", (self.accounts["assoc_cvent"],))
            connection.execute("UPDATE accounts SET platform='cvent', next_event_date='2027-09-01' WHERE id=?", (self.accounts["corp_cvent"],))
            connection.execute("UPDATE accounts SET platform='unknown', members=15000 WHERE id=?", (self.accounts["greenfield"],))
            connection.execute("UPDATE accounts SET platform='none', next_event_date='2027-06-01', facts_as_of=? WHERE id=?", (self.today.isoformat(), self.accounts["timing_only"]))
            connection.execute("UPDATE accounts SET platform='cvent' WHERE id=?", (self.accounts["unassigned"],))
            connection.execute("UPDATE accounts SET platform='cvent' WHERE id=?", (self.accounts["handed_off"],))
            # Ownership
            connection.execute("INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'assigned', 1, ?)", (self.accounts["assoc_cvent"], self.riya_id, timestamp(self.now)))
            connection.execute("INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'positive', 1, ?)", (self.accounts["corp_cvent"], self.riya_id, timestamp(self.now)))
            connection.execute("INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'assigned', 1, ?)", (self.accounts["agency_one"], self.jordan_id, timestamp(self.now)))
            connection.execute("INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'assigned', 1, ?)", (self.accounts["greenfield"], self.riya_id, timestamp(self.now)))
            connection.execute("INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, 'handed_off', 1, ?)", (self.accounts["handed_off"], self.riya_id, timestamp(self.now)))
            # Contacts covering persona tiers & all 6 eligibility rules
            self.p1_assoc = self._add_person(connection, "assoc_cvent", "Priya P1", "priya@assoccvent.org", persona="P1")
            self.p2_assoc = self._add_person(connection, "assoc_cvent", "Sam P2", "sam@assoccvent.org", persona="P2")
            self.other_assoc = self._add_person(connection, "assoc_cvent", "Pat Other", "pat@assoccvent.org", persona="")
            self.locked_assoc = self._add_person(connection, "assoc_cvent", "Locked Person", "locked@assoccvent.org", unlocked=0)
            self.unverified_assoc = self._add_person(connection, "assoc_cvent", "Unverified Person", "unv@assoccvent.org", email_verified=0)
            self.dnc_assoc = self._add_person(connection, "assoc_cvent", "DNC Person", "dnc@assoccvent.org", do_not_contact=1)
            self.suppressed_assoc = self._add_person(connection, "assoc_cvent", "Blocked Email", "blocked@assoccvent.org")
            save_suppression_rule(connection, "email", "blocked@assoccvent.org", "opt_out", self.admin_id, self.now)
            self.positive_corp = self._add_person(connection, "corp_cvent", "Corp Positive", "pos@corpcvent.com", persona="P1")
            self.unassigned_p1 = self._add_person(connection, "unassigned", "Unassigned P1", "u@unassignedassoc.org", persona="P1")
            self.handed_off_p1 = self._add_person(connection, "handed_off", "Handed Off P1", "h@handedoff.org", persona="P1")
            self.peer_agency = self._add_person(connection, "agency_one", "Peer Contact", "peer@agencyone.io", persona="P1")
        # Seed R5-01 cached sequences outside the implicit fixture transaction.
        with closing(connect(self.database)) as connection:
            SqlSequencerStore(connection).save_connection(
                0, "apollo", None, None,
                ConnectionSnapshot(
                    sequences=(SequenceSummary(id="seq-123", name="Assoc Displacement Seq", active=True, num_steps=4),),
                    mailboxes=(MailboxSummary(id="box-1", email="riya@example.test", active=True),),
                ),
                self.admin_id, self.now,
                credential_source="env", email_account_id="box-1", custom_field_map={},
            )

    def _add_person(self, connection, acct_key, name, email, *, persona="P1", unlocked=1, email_verified=1, do_not_contact=0):
        return connection.execute("""
            INSERT INTO people(account_id, name, email, persona, unlocked, email_verified, do_not_contact, origin)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'demo')
        """, (self.accounts[acct_key], name, email, persona, unlocked, email_verified, do_not_contact)).lastrowid

    def cleanup(self):
        for path in self.directory.iterdir():
            path.unlink()
        self.directory.rmdir()

    def csrf(self, page):
        token = re.search(rb'name="csrf_token"\s+value="([^"]+)"', page.data)
        self.assertIsNotNone(token)
        return token[1].decode()

    def login(self, email):
        client = self.app.test_client()
        token = self.csrf(client.get("/login"))
        result = client.post("/login", data={"email": email, "password": DEMO_PASSWORD, "csrf_token": token})
        self.assertIn(result.status_code, (302, 303))
        return client

    def test_seeded_plays_idempotent_preserve_edits_and_match_filters(self):
        with closing(connect(self.database)) as connection:
            store = CampaignStore(connection)
            plays = [dict(row) for row in store.views(plays_only=True)]
            self.assertEqual(
                {row["name"] for row in plays},
                {play["name"] for play in SEEDED_PLAYS},
            )
            self.assertIn("Timing window", {row["name"] for row in plays})
            by_key = {row["seed_key"]: row for row in plays}
            self.assertTrue(matches_view(store, {"id": self.accounts["assoc_cvent"], "organization_type": "Association", "platform": "cvent", "members": 5000}, by_key["displacement-associations"]))
            self.assertTrue(matches_view(store, {"id": self.accounts["corp_cvent"], "organization_type": "Corporate", "platform": "cvent"}, by_key["displacement-corporate"]))
            self.assertTrue(matches_view(store, {"id": self.accounts["agency_one"], "organization_type": "Agency", "platform": "unknown"}, by_key["agency-multiplier"]))
            self.assertTrue(matches_view(store, {"id": self.accounts["greenfield"], "organization_type": "Association", "platform": "unknown", "members": 15000}, by_key["greenfield-associations"]))
            self.assertFalse(matches_view(store, {"id": self.accounts["assoc_cvent"], "organization_type": "Association", "platform": "unknown", "members": 5000}, by_key["greenfield-associations"]))
            self.assertTrue(matches_view(store, {"id": self.accounts["timing_only"], "organization_type": "Corporate", "platform": "none", "next_event": "2027-06-01"}, by_key["timing-window"], today=self.today))
            self.assertFalse(matches_view(store, {"id": self.accounts["timing_only"], "organization_type": "Corporate", "platform": "none", "next_event": "2027-01-10"}, by_key["timing-window"], today=self.today))

            # Admin edit survives repeat initialization.
            with connection:
                connection.execute(
                    "UPDATE sales_views SET message_angle = 'Edited angle' WHERE seed_key = 'agency-multiplier'"
                )
            initialize_campaigns(connection)
            updated = connection.execute("SELECT message_angle FROM sales_views WHERE seed_key = 'agency-multiplier'").fetchone()[0]
            self.assertEqual(updated, "Edited angle")
            self.assertEqual(len(store.views(plays_only=True)), 5)

    def test_campaign_lifecycle_play_bulk_persona_enrollment_and_account_contact_adds(self):
        manager = self.login("manager@example.test")
        riya = self.login("riya@example.test")
        jordan = self.login("jordan@example.test")
        token = self.csrf(manager.get("/campaigns"))

        # Mark a custom saved view as a play with metadata.
        view_resp = manager.post("/campaigns/views", data={
            "csrf_token": token, "name": "Custom segment", "organization_type": "Association",
            "platform": "cvent", "is_play": "0",
        })
        self.assertEqual(view_resp.status_code, 303)
        view_id = int(view_resp.location.rsplit("/", 1)[-1])
        edit_resp = manager.post(f"/campaigns/views/{view_id}/play", data={
            "csrf_token": token, "name": "Custom play", "is_play": "1",
            "description": "Custom description", "message_angle": "Custom angle",
        }, follow_redirects=True)
        self.assertEqual(edit_resp.status_code, 200)
        self.assertIn(b"Custom angle", edit_resp.data)
        self.assertEqual(riya.post(f"/campaigns/views/{view_id}/play", data={
            "csrf_token": self.csrf(riya.get("/campaigns")), "name": "Hacked", "is_play": "1",
        }).status_code, 403)

        # Create campaign from seeded Displacement - associations play linked to R5-01 Apollo sequence.
        with closing(connect(self.database)) as connection:
            assoc_play_id = connection.execute(
                "SELECT id FROM sales_views WHERE seed_key = 'displacement-associations'"
            ).fetchone()[0]
            corp_play_id = connection.execute(
                "SELECT id FROM sales_views WHERE seed_key = 'displacement-corporate'"
            ).fetchone()[0]
        camp_resp = manager.post("/campaigns", data={
            "csrf_token": token, "name": "Q1 Assoc Displacement", "view_id": str(assoc_play_id),
            "channel": "multi", "status": "active", "owner_id": str(self.manager_id),
            "sequencer_sequence_id": "seq-123",
        })
        self.assertEqual(camp_resp.status_code, 303)
        camp_id = int(camp_resp.location.rsplit("/", 1)[-1])
        detail_page = manager.get(f"/campaigns/{camp_id}")
        self.assertIn(b"Assoc Displacement Seq", detail_page.data)
        self.assertIn(b"Local CRM membership only", detail_page.data)

        # Update campaign settings.
        self.assertEqual(manager.post(f"/campaigns/{camp_id}/settings", data={
            "csrf_token": token, "channel": "email", "status": "paused",
            "owner_id": str(self.manager_id), "sequencer_sequence_id": "seq-123",
        }).status_code, 303)

        # SDR cannot bulk-enroll from play.
        self.assertEqual(riya.post(f"/campaigns/{camp_id}/enroll-play", data={
            "csrf_token": self.csrf(riya.get("/campaigns")), "persona_tiers": ["P1"],
        }).status_code, 403)

        # Bulk-enroll P1 only -> adds Priya P1 ONLY (excludes P2, Other, locked, unverified, DNC, suppressed, unassigned, handed_off).
        bulk = manager.post(f"/campaigns/{camp_id}/enroll-play", data={
            "csrf_token": token, "persona_tiers": ["P1"],
        }, follow_redirects=True)
        self.assertEqual(bulk.status_code, 200)
        self.assertIn(b"1 added", bulk.data)
        with closing(connect(self.database)) as connection:
            members = connection.execute("SELECT person_id, status FROM campaign_members WHERE campaign_id = ?", (camp_id,)).fetchall()
            self.assertEqual([(m["person_id"], m["status"]) for m in members], [(self.p1_assoc, "active")])
            priya_member_id = connection.execute("SELECT id FROM campaign_members WHERE person_id = ?", (self.p1_assoc,)).fetchone()[0]

        # Positive-stage corporate account IS eligible (per R5-02 decision).
        corp_camp = manager.post("/campaigns", data={
            "csrf_token": token, "name": "Corp Positive Allowed", "view_id": str(corp_play_id),
            "channel": "email", "status": "active", "owner_id": str(self.manager_id),
        })
        corp_camp_id = int(corp_camp.location.rsplit("/", 1)[-1])
        self.assertEqual(riya.post(f"/campaigns/{corp_camp_id}/members", data={
            "csrf_token": self.csrf(riya.get("/campaigns")), "person_id": str(self.positive_corp), "return_to": "contact",
        }).status_code, 303)

        # Account & Contact pages show campaign controls for SDR's own account and forbid peer SDR.
        acct_page = riya.get(f"/accounts/{self.accounts['assoc_cvent']}")
        self.assertEqual(acct_page.status_code, 200)
        self.assertIn(b"Q1 Assoc Displacement", acct_page.data)
        contact_page = riya.get(f"/accounts/{self.accounts['assoc_cvent']}/contacts/{self.p2_assoc}")
        self.assertEqual(contact_page.status_code, 200)
        self.assertIn(b"Add to Q1 Assoc Displacement", contact_page.data)
        add_from_contact = riya.post(f"/campaigns/{camp_id}/members", data={
            "csrf_token": self.csrf(contact_page), "person_id": str(self.p2_assoc), "return_to": "contact",
        })
        self.assertEqual(add_from_contact.status_code, 303)
        self.assertTrue(add_from_contact.location.endswith(f"/accounts/{self.accounts['assoc_cvent']}/contacts/{self.p2_assoc}"))
        # Peer SDR denied.
        self.assertEqual(jordan.post(f"/campaigns/{camp_id}/members", data={
            "csrf_token": self.csrf(jordan.get("/campaigns")), "person_id": str(self.other_assoc),
        }).status_code, 403)
        # Ineligible contacts rejected server-side.
        for bad_person in (self.locked_assoc, self.unverified_assoc, self.dnc_assoc, self.suppressed_assoc, self.handed_off_p1):
            resp = riya.post(f"/campaigns/{camp_id}/members", data={
                "csrf_token": self.csrf(riya.get("/campaigns")), "person_id": str(bad_person),
            })
            self.assertEqual(resp.status_code, 403)
        # Unassigned account cannot be enrolled.
        self.assertEqual(manager.post(f"/campaigns/{camp_id}/members", data={
            "csrf_token": token, "person_id": str(self.unassigned_p1),
        }).status_code, 409)

        # Removal requires a reason, preserves member ID, and allows re-enrollment in same or another campaign.
        self.assertEqual(manager.post(f"/campaigns/{camp_id}/members/{priya_member_id}/status", data={
            "csrf_token": token, "status": "removed", "removed_reason": "",
        }).status_code, 400)
        self.assertEqual(manager.post(f"/campaigns/{camp_id}/members/{priya_member_id}/status", data={
            "csrf_token": token, "status": "removed", "removed_reason": "Wrong timing",
        }).status_code, 303)
        with closing(connect(self.database)) as connection:
            row = connection.execute("SELECT id, status, removed_reason FROM campaign_members WHERE id = ?", (priya_member_id,)).fetchone()
            self.assertEqual((row["id"], row["status"], row["removed_reason"]), (priya_member_id, "removed", "Wrong timing"))
        # Re-enroll same person into same campaign -> reactivates SAME row ID (preserves sequence_events FK!).
        self.assertEqual(riya.post(f"/campaigns/{camp_id}/members", data={
            "csrf_token": self.csrf(riya.get("/campaigns")), "person_id": str(self.p1_assoc),
        }).status_code, 303)
        with closing(connect(self.database)) as connection:
            row = connection.execute("SELECT id, status, removed_reason FROM campaign_members WHERE person_id = ?", (self.p1_assoc,)).fetchone()
            self.assertEqual((row["id"], row["status"], row["removed_reason"]), (priya_member_id, "active", ""))
            # Second campaign rejects active member with 409.
        other_camp = manager.post("/campaigns", data={
            "csrf_token": token, "name": "Second Assoc Camp", "view_id": str(assoc_play_id),
            "channel": "email", "status": "active", "owner_id": str(self.manager_id),
        })
        other_camp_id = int(other_camp.location.rsplit("/", 1)[-1])
        self.assertEqual(riya.post(f"/campaigns/{other_camp_id}/members", data={
            "csrf_token": self.csrf(riya.get("/campaigns")), "person_id": str(self.p1_assoc),
        }).status_code, 409)

        # R3-02 HubSpot play attribution still reads sales_views.name via campaigns.view_id!
        with closing(connect(self.database)) as connection:
            play_name = connection.execute("""
                SELECT v.name FROM campaign_members m JOIN campaigns c ON c.id = m.campaign_id
                JOIN sales_views v ON v.id = c.view_id WHERE m.person_id = ? AND m.status = 'active'
            """, (self.p1_assoc,)).fetchone()[0]
            self.assertEqual(play_name, "Displacement - associations")

    def test_sqlite_upgrade_from_pre_r502_preserves_ids_and_foreign_keys(self):
        legacy_db = self.directory / "legacy.sqlite3"
        initialize_crm(legacy_db)
        with closing(connect(legacy_db)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            initialize_workflow(connection)
            actor_id = connection.execute("""
                INSERT INTO users(name, email, role, timezone, password_hash)
                VALUES ('Mgr', 'mgr@example.test', 'manager', 'UTC', 'hash')
            """).lastrowid
            acct_id = connection.execute("""
                INSERT INTO accounts(identity_key, name, domain, organization_type)
                VALUES ('legacy', 'Legacy Org', 'legacy.org', 'Association')
            """).lastrowid
            person_id = connection.execute("""
                INSERT INTO people(account_id, name, email, unlocked, email_verified, origin)
                VALUES (?, 'Legacy Person', 'lp@legacy.org', 1, 1, 'demo')
            """, (acct_id,)).lastrowid
            # Create pre-R5-02 tables manually.
            connection.executescript("""
                CREATE TABLE sales_views (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    organization_type TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '' CHECK (platform IN ('', 'cvent', 'unknown')),
                    created_by INTEGER NOT NULL REFERENCES users(id),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE campaigns (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    view_id INTEGER REFERENCES sales_views(id),
                    created_by INTEGER NOT NULL REFERENCES users(id),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE campaign_members (
                    id INTEGER PRIMARY KEY,
                    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
                    person_id INTEGER NOT NULL REFERENCES people(id),
                    added_by INTEGER NOT NULL REFERENCES users(id),
                    added_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
                    UNIQUE(campaign_id, person_id)
                );
                CREATE UNIQUE INDEX one_active_campaign ON campaign_members(person_id) WHERE status = 'active';
                CREATE TABLE sequence_events (
                    id TEXT PRIMARY KEY,
                    member_id INTEGER NOT NULL REFERENCES campaign_members(id),
                    event_type TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    activity_id INTEGER REFERENCES activities(id),
                    occurred_at TEXT NOT NULL,
                    received_at TEXT NOT NULL
                );
            """)
            with connection:
                view_id = connection.execute(
                    "INSERT INTO sales_views(name, organization_type, platform, created_by, created_at) VALUES ('Old View', 'Association', 'cvent', ?, '2026-01-01T00:00:00+00:00')",
                    (actor_id,),
                ).lastrowid
                camp_id = connection.execute(
                    "INSERT INTO campaigns(name, view_id, created_by, created_at) VALUES ('Old Camp', ?, ?, '2026-01-01T00:00:00+00:00')",
                    (view_id, actor_id),
                ).lastrowid
                mem_id = connection.execute(
                    "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) VALUES (?, ?, ?, '2026-01-01T00:00:00+00:00', 'active')",
                    (camp_id, person_id, actor_id),
                ).lastrowid
                connection.execute(
                    "INSERT INTO sequence_events(id, member_id, event_type, payload_hash, occurred_at, received_at) VALUES ('ev-1', ?, 'sent', 'abc', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
                    (mem_id,),
                )
            initialize_campaigns(connection)
            initialize_campaigns(connection)
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            camp = connection.execute("SELECT id, view_id, owner_id, channel, status FROM campaigns WHERE id = ?", (camp_id,)).fetchone()
            self.assertEqual((camp["id"], camp["view_id"], camp["owner_id"], camp["channel"], camp["status"]), (camp_id, view_id, actor_id, "email", "draft"))
            ev = connection.execute("SELECT member_id FROM sequence_events WHERE id = 'ev-1'").fetchone()[0]
            self.assertEqual(ev, mem_id)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM sales_views WHERE is_play = 1").fetchone()[0], 5)


@unittest.skipUnless(os.environ.get("CRM_TEST_POSTGRES_URL"), "Set CRM_TEST_POSTGRES_URL for PostgreSQL verification.")
class PostgresR502CampaignsPlaysTest(unittest.TestCase):
    def _dsn(self):
        from test_postgres_pilot import PostgresDatabase

        helper = PostgresDatabase()
        helper.addCleanup = self.addCleanup
        helper.fail = self.fail
        return helper.database_target()

    def test_campaign_migration_and_seeded_plays_idempotent_on_postgres(self):
        dsn = self._dsn()
        initialize_crm(dsn)
        with closing(connect(dsn)) as connection:
            initialize_workflow(connection)
            initialize_campaigns(connection)
            initialize_campaigns(connection)
            plays = CampaignStore(connection).views(plays_only=True)
            self.assertEqual(len(plays), 5)

    def test_postgres_upgrade_from_pre_r502_preserves_ids_and_expands_checks(self):
        dsn = self._dsn()
        initialize_crm(dsn)
        with closing(connect(dsn)) as connection:
            initialize_workflow(connection)
            with connection:
                actor_id = connection.execute("""
                    INSERT INTO users(name, email, role, timezone, password_hash)
                    VALUES ('Mgr', 'mgr-pg@example.test', 'manager', 'UTC', 'hash') RETURNING id
                """).fetchone()[0]
                acct_id = connection.execute("""
                    INSERT INTO accounts(identity_key, name, domain, organization_type)
                    VALUES ('legacy-pg', 'Legacy PG Org', 'legacypg.org', 'Association')
                """).lastrowid
                person_id = connection.execute("""
                    INSERT INTO people(account_id, name, email, unlocked, email_verified, origin)
                    VALUES (?, 'Legacy PG Person', 'lppg@legacypg.org', 1, 1, 'demo')
                """, (acct_id,)).lastrowid
            connection.executescript("""
                CREATE TABLE sales_views (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    organization_type TEXT NOT NULL DEFAULT '',
                    platform TEXT NOT NULL DEFAULT '' CHECK (platform IN ('', 'cvent', 'unknown')),
                    created_by INTEGER NOT NULL REFERENCES users(id),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE campaigns (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    view_id INTEGER REFERENCES sales_views(id),
                    created_by INTEGER NOT NULL REFERENCES users(id),
                    created_at TEXT NOT NULL
                );
                CREATE TABLE campaign_members (
                    id INTEGER PRIMARY KEY,
                    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
                    person_id INTEGER NOT NULL REFERENCES people(id),
                    added_by INTEGER NOT NULL REFERENCES users(id),
                    added_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
                    UNIQUE(campaign_id, person_id)
                );
                CREATE UNIQUE INDEX one_active_campaign ON campaign_members(person_id) WHERE status = 'active';
                CREATE TABLE sequence_events (
                    id TEXT PRIMARY KEY,
                    member_id INTEGER NOT NULL REFERENCES campaign_members(id),
                    event_type TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    activity_id INTEGER REFERENCES activities(id),
                    occurred_at TEXT NOT NULL,
                    received_at TEXT NOT NULL
                );
            """)
            with connection:
                view_id = connection.execute("""
                    INSERT INTO sales_views(name, organization_type, platform, created_by, created_at)
                    VALUES ('Old PG View', 'Association', 'cvent', ?, '2026-01-01T00:00:00+00:00')
                """, (actor_id,)).lastrowid
                camp_id = connection.execute("""
                    INSERT INTO campaigns(name, view_id, created_by, created_at)
                    VALUES ('Old PG Camp', ?, ?, '2026-01-01T00:00:00+00:00')
                """, (view_id, actor_id)).lastrowid
                mem_id = connection.execute("""
                    INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status)
                    VALUES (?, ?, ?, '2026-01-01T00:00:00+00:00', 'active') RETURNING id
                """, (camp_id, person_id, actor_id)).fetchone()[0]
                connection.execute("""
                    INSERT INTO sequence_events(id, member_id, event_type, payload_hash, occurred_at, received_at)
                    VALUES ('ev-pg-1', ?, 'sent', 'abc', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')
                """, (mem_id,))
            initialize_campaigns(connection)
            initialize_campaigns(connection)
            camp = connection.execute(
                "SELECT id, view_id, owner_id, channel, status FROM campaigns WHERE id = ?", (camp_id,)
            ).fetchone()
            self.assertEqual((camp["id"], camp["view_id"], camp["owner_id"], camp["channel"], camp["status"]),
                             (camp_id, view_id, actor_id, "email", "draft"))
            # Verify expanded CHECK constraints accept 'removed' + 'unknown_or_none'.
            with connection:
                connection.execute(
                    "UPDATE campaign_members SET status = 'removed', removed_reason = 'PG check' WHERE id = ?",
                    (mem_id,),
                )
            self.assertEqual(len(CampaignStore(connection).views(plays_only=True)), 5)
            ev = connection.execute("SELECT member_id FROM sequence_events WHERE id = 'ev-pg-1'").fetchone()[0]
            self.assertEqual(ev, mem_id)


if __name__ == "__main__":
    unittest.main()
