"""Focused verification for R5-01 Apollo sequencer adapter, settings, and webhook boundary."""

import hashlib
import hmac
import json
import os
import re
import unittest
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet

from app import create_app
from crm_core.audit_history import project_event
from crm_core.sequencer import (
    APOLLO_WEBHOOK_CAPABILITIES,
    ConnectionSnapshot,
    MailboxSummary,
    SequenceSummary,
    SequencerContact,
    SequencerCredential,
    SequencerError,
    build_custom_fields,
    first_name_from_full_name,
    platform_label,
    validate_custom_field_map,
    verify_hmac_webhook,
)
from crm_store import connect, import_snapshot
from growth_store import initialize as initialize_growth
from sequencer_provider import ApolloSequencerAdapter
from sequencer_store import SqlSequencerStore, initialize as initialize_sequencer
from workflow_store import DEMO_PASSWORD, timestamp


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self._body = json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else body

    def read(self, _limit=-1):
        return self._body

    def close(self):
        return None


class FakeConnection:
    def __init__(self, queue, recorded):
        self._queue = queue
        self._recorded = recorded
        self._next = None

    def request(self, method, path, headers=None, body=None):
        self._recorded.append({
            "method": method,
            "path": path,
            "headers": dict(headers or {}),
            "body": json.loads(body.decode("utf-8")) if body else None,
        })
        if not self._queue:
            raise AssertionError(f"Unexpected HTTP call: {method} {path}")
        item = self._queue.pop(0)
        if isinstance(item, Exception):
            raise item
        self._next = item

    def getresponse(self):
        return self._next

    def close(self):
        return None


def make_adapter(queue, recorded, sleeps=None):
    def factory(_host, timeout=15):
        assert timeout > 0
        return FakeConnection(queue, recorded)

    return ApolloSequencerAdapter(
        connection_factory=factory,
        sleep_fn=(sleeps.append if sleeps is not None else (lambda _s: None)),
    )


class SequencerCoreAndAdapterTest(unittest.TestCase):
    def test_custom_fields_and_helpers_map_all_seven_fields(self):
        fields = build_custom_fields({
            "person_name": "  Dr. Priya   Patel ",
            "account_name": "AARP",
            "organization_type": "Association",
            "platform": "other_detected",
            "platform_detail": "Swoogo",
            "next_event_name": "Annual Summit",
            "next_event_date": "2027-05-14",
            "sdr_name": "Riya Rao",
        })
        self.assertEqual(fields.as_dict(), {
            "first_name": "Dr.",
            "account_name": "AARP",
            "account_type": "Association",
            "platform": "Swoogo",
            "next_event_name": "Annual Summit",
            "next_event_date": "2027-05-14",
            "sdr_name": "Riya Rao",
        })
        self.assertEqual(first_name_from_full_name("   "), "")
        self.assertEqual(platform_label("cvent"), "Cvent")
        self.assertEqual(platform_label("none"), "None")
        self.assertEqual(platform_label("other_detected", ""), "Other detected")
        self.assertEqual(platform_label(None), "Unknown")
        self.assertEqual(validate_custom_field_map({"account_name": "cf_1", "sdr_name": ""}), {"account_name": "cf_1"})
        with self.assertRaises(SequencerError):
            validate_custom_field_map({"unknown_field": "cf_1"})
        with self.assertRaises(SequencerError):
            validate_custom_field_map({"account_name": "bad id"}, allowed_ids={"cf_1"})

    def test_apollo_test_connection_paginates_and_uses_header_auth(self):
        recorded = []
        queue = [
            FakeResponse(200, {
                "emailer_campaigns": [{"id": "seq-1", "name": "Associations", "active": True, "num_steps": 4}],
                "pagination": {"page": 1, "total_pages": 2},
            }),
            FakeResponse(200, {
                "emailer_campaigns": [{"id": "seq-2", "name": "Corporate", "active": False, "num_steps": 2, "archived": True}],
                "pagination": {"page": 2, "total_pages": 2},
            }),
            FakeResponse(200, {
                "email_accounts": [{"id": "box-1", "email": "riya@example.test", "active": True}],
            }),
            FakeResponse(200, {
                "typed_custom_fields": [{"id": "cf-event", "name": "Next Event", "modality": "contact", "type": "string"}],
            }),
        ]
        adapter = make_adapter(queue, recorded)
        snapshot = adapter.test_connection(SequencerCredential(api_key="offline-apollo-secret"))
        self.assertEqual([s.id for s in snapshot.sequences], ["seq-1", "seq-2"])
        self.assertEqual(snapshot.sequences[0].num_steps, 4)
        self.assertTrue(snapshot.sequences[1].archived)
        self.assertEqual([m.id for m in snapshot.mailboxes], ["box-1"])
        self.assertTrue(snapshot.custom_fields_available)
        self.assertEqual(len(snapshot.custom_fields), 1)
        for call in recorded:
            self.assertEqual(call["headers"]["X-Api-Key"], "offline-apollo-secret")
            self.assertNotIn("offline-apollo-secret", call["path"])
        self.assertEqual(recorded[0]["path"], "/api/v1/emailer_campaigns/search")
        self.assertEqual(recorded[2]["path"], "/api/v1/email_accounts")
        self.assertEqual(recorded[3]["path"], "/api/v1/typed_custom_fields")

    def test_apollo_test_connection_tolerates_403_custom_fields_only(self):
        recorded = []
        queue = [
            FakeResponse(200, {"emailer_campaigns": [], "pagination": {"total_pages": 1}}),
            FakeResponse(200, {"email_accounts": []}),
            FakeResponse(403, {"error": "forbidden"}),
        ]
        snapshot = make_adapter(queue, recorded).test_connection(SequencerCredential(api_key="scoped-key"))
        self.assertFalse(snapshot.custom_fields_available)
        self.assertEqual(snapshot.custom_fields, ())

        recorded_401 = []
        queue_401 = [
            FakeResponse(200, {"emailer_campaigns": [], "pagination": {"total_pages": 1}}),
            FakeResponse(200, {"email_accounts": []}),
            FakeResponse(401, {"error": "revoked"}),
        ]
        with self.assertRaises(SequencerError) as err:
            make_adapter(queue_401, recorded_401).test_connection(SequencerCredential(api_key="revoked-key"))
        self.assertEqual(err.exception.status, 401)

    def test_apollo_add_pause_remove_and_no_mutation_retries(self):
        recorded = []
        fields = build_custom_fields({
            "person_name": "Jordan Lee",
            "account_name": "Acme Assoc",
            "organization_type": "Association",
            "platform": "cvent",
            "next_event_name": "Annual Expo",
            "next_event_date": "2027-06-01",
            "sdr_name": "Riya Rao",
        })
        contact = SequencerContact(contact_id="c-123", email="jordan@example.test", custom_fields=fields, member_id=7)
        cred = SequencerCredential(
            api_key="apollo-test-key",
            default_email_account_id="box-1",
            custom_field_map={"account_name": "cf_acct", "next_event_name": "cf_ev"},
        )
        queue = [
            FakeResponse(200, {"contact": {"id": "c-123"}}),
            FakeResponse(200, {"contacts": [{"id": "c-123"}], "skipped_contact_ids": []}),
            FakeResponse(200, {"contacts": [{"id": "c-123"}]}),
            FakeResponse(200, {"contacts": [{"id": "c-123"}]}),
        ]
        adapter = make_adapter(queue, recorded)
        enrolled = adapter.add_contact(cred, "seq-99", contact)
        self.assertTrue(enrolled.custom_fields_updated)
        self.assertEqual(enrolled.added_contact_ids, ("c-123",))
        self.assertEqual(recorded[0]["method"], "PATCH")
        self.assertEqual(recorded[0]["path"], "/api/v1/contacts/c-123")
        self.assertEqual(recorded[0]["body"]["first_name"], "Jordan")
        self.assertEqual(
            recorded[0]["body"]["typed_custom_fields"],
            {"cf_acct": "Acme Assoc", "cf_ev": "Annual Expo"},
        )
        self.assertEqual(recorded[1]["method"], "POST")
        self.assertEqual(recorded[1]["path"], "/api/v1/emailer_campaigns/seq-99/add_contact_ids")
        self.assertEqual(recorded[1]["body"]["send_email_from_email_account_id"], "box-1")
        self.assertFalse(recorded[1]["body"]["add_without_email"])
        self.assertFalse(recorded[1]["body"]["add_unverified_email"])

        paused = adapter.remove_or_pause_contact(cred, "seq-99", "c-123", action="pause")
        self.assertEqual((paused.action, paused.provider_mode), ("pause", "finished"))
        self.assertEqual(recorded[2]["path"], "/api/v1/emailer_campaigns/remove_or_stop_contact_ids")
        self.assertEqual(recorded[2]["body"]["mode"], "finished")

        removed = adapter.remove_or_pause_contact(cred, "seq-99", "c-123", action="remove")
        self.assertEqual((removed.action, removed.provider_mode), ("remove", "removed"))
        self.assertEqual(recorded[3]["body"]["mode"], "removed")

        with self.assertRaises(SequencerError):
            adapter.remove_or_pause_contact(cred, "seq-99", "c-123", action="delete")

        # Missing contact ID or mailbox fails before any HTTP request.
        no_calls = []
        with self.assertRaises(SequencerError):
            make_adapter([], no_calls).add_contact(
                SequencerCredential(api_key="k"),
                "seq-99",
                SequencerContact(contact_id="", email="a@b.test", custom_fields=fields),
            )
        with self.assertRaises(SequencerError):
            make_adapter([], no_calls).add_contact(SequencerCredential(api_key="k"), "seq-99", contact)
        self.assertEqual(no_calls, [])

        # Transient 429 retries on read-only search, never on mutating add_contact.
        sleeps = []
        retry_calls = []
        retry_queue = [
            FakeResponse(429, {"error": "rate limit"}),
            FakeResponse(200, {"emailer_campaigns": [{"id": "s1", "name": "Retry OK", "active": True}]}),
        ]
        seqs = make_adapter(retry_queue, retry_calls, sleeps=sleeps).list_sequences(cred)
        self.assertEqual([s.id for s in seqs], ["s1"])
        self.assertEqual(len(retry_calls), 2)
        self.assertEqual(len(sleeps), 1)

        no_retry_calls = []
        with self.assertRaises(SequencerError) as err:
            make_adapter([FakeResponse(503, {"error": "down"})], no_retry_calls).add_contact(
                SequencerCredential(api_key="k", default_email_account_id="box-1"), "seq-1", contact
            )
        self.assertEqual(len(no_retry_calls), 1)
        self.assertNotIn("k", str(err.exception))

    def test_apollo_error_sanitization_and_webhook_hmac(self):
        secret = "super-secret-apollo-key-123"
        for status, expected_phrase in (
            (401, "API key"),
            (403, "Master API key"),
            (302, "redirect"),
        ):
            recorded = []
            with self.assertRaises(SequencerError) as err:
                make_adapter([FakeResponse(status, {"echo": secret})], recorded).list_sequences(
                    SequencerCredential(api_key=secret)
                )
            self.assertIn(expected_phrase, str(err.exception))
            self.assertNotIn(secret, str(err.exception))

        # Secret echoed in 200 body must be rejected.
        with self.assertRaises(SequencerError):
            make_adapter([FakeResponse(200, {"emailer_campaigns": [], "debug": secret})], []).list_sequences(
                SequencerCredential(api_key=secret)
            )
        # Network exception retries read-only requests and returns safe error.
        net_calls = []
        with self.assertRaises(SequencerError):
            make_adapter([HTTPException("boom")] * 3, net_calls).list_sequences(
                SequencerCredential(api_key=secret)
            )
        self.assertEqual(len(net_calls), 3)

        body = json.dumps({"event_id": "e1", "member_id": 1, "type": "replied"}).encode("utf-8")
        sig = "sha256=" + hmac.new(b"wh-sec", body, hashlib.sha256).hexdigest()
        events = verify_hmac_webhook(body, {"X-Nunify-Signature": sig}, "wh-sec")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["type"], "replied")
        with self.assertRaises(SequencerError) as bad_sig:
            verify_hmac_webhook(body, {"X-Nunify-Signature": "sha256=wrong"}, "wh-sec")
        self.assertEqual(bad_sig.exception.status, 401)
        with self.assertRaises(SequencerError) as unconfigured:
            verify_hmac_webhook(body, {}, "")
        self.assertEqual(unconfigured.exception.status, 503)


class StubSequencerAdapter:
    provider_name = "apollo"

    def __init__(self, snapshot=None, error=None):
        self.snapshot = snapshot or ConnectionSnapshot(
            sequences=(SequenceSummary(id="seq-a", name="Displacement", active=True, num_steps=3),),
            mailboxes=(MailboxSummary(id="box-a", email="sales@example.test", active=True),),
            custom_fields=({"id": "cf_1", "name": "Next Event Name", "modality": "contact", "type": "string"},),
        )
        self.error = error
        self.seen_keys = []

    def test_connection(self, credential):
        self.seen_keys.append(credential.api_key)
        if self.error is not None:
            raise self.error
        return self.snapshot

    def verify_and_parse_webhook(self, raw_body, headers, webhook_secret):
        return verify_hmac_webhook(raw_body, headers, webhook_secret)


class SequencerSettingsAndPersonalizationTest(unittest.TestCase):
    def setUp(self):
        self.directory = Path(__file__).resolve().parents[1] / "instance" / f"test-r501-{uuid4().hex}"
        self.directory.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.database = self.directory / "r501.sqlite3"
        self.account_id = import_snapshot(self.database, {
            "aarp": {"name": "AARP", "domain": "aarp.org", "organization_type": "Association"},
        }, [{
            "source": "cvent", "source_id": "evt-cvent-future", "source_url": "https://example.test/e1",
            "source_file": "fixture.json", "identity_key": "aarp", "reason": None,
            "details": {"event_name": "Cvent Future Forum", "start_date_iso": "2027-08-20"},
            "raw": {"event_name": "Cvent Future Forum"},
        }])["accounts"][0]["id"]
        self.fernet_key = Fernet.generate_key().decode("ascii")
        self.app = create_app(self.database, demo=True)
        self.app.testing = True
        self.now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
        self.app.config["CRM_CLOCK"] = lambda: self.now
        with closing(connect(self.database)) as connection, connection:
            initialize_growth(connection)
            riya_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            connection.execute("""
                UPDATE accounts SET platform = 'cvent', platform_detail = NULL, next_event_date = '2027-08-20'
                WHERE id = ?
            """, (self.account_id,))
            connection.execute("""
                INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at)
                VALUES (?, ?, 'assigned', 1, ?)
            """, (self.account_id, riya_id, timestamp(self.now)))
            self.person_id = connection.execute("""
                INSERT INTO people(account_id, name, title, email, unlocked, email_verified, origin)
                VALUES (?, 'Alex Rivera', 'VP Events', 'alex@example.test', 1, 1, 'demo')
            """, (self.account_id,)).lastrowid
            # Add an earlier crawled host event and verify it wins over the later Cvent event.
            crawl_event_id = connection.execute("""
                INSERT INTO events(identity_key, name, start_date, source, observed_at)
                VALUES ('crawl:1', 'Crawled Spring Summit', '2027-03-10', 'website_crawl', ?)
            """, (timestamp(self.now),)).lastrowid
            connection.execute(
                "INSERT INTO event_orgs(event_id, account_id, role) VALUES (?, ?, 'host')",
                (crawl_event_id, self.account_id),
            )
            # Past event must be ignored.
            past_event_id = connection.execute("""
                INSERT INTO events(identity_key, name, start_date, source, observed_at)
                VALUES ('crawl:past', 'Past Event', '2026-01-05', 'website_crawl', ?)
            """, (timestamp(self.now),)).lastrowid
            connection.execute(
                "INSERT INTO event_orgs(event_id, account_id, role) VALUES (?, ?, 'host')",
                (past_event_id, self.account_id),
            )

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

    def test_migration_idempotent_and_personalization_source_picks_earliest_upcoming_event(self):
        with closing(connect(self.database)) as connection:
            initialize_sequencer(connection)
            initialize_sequencer(connection)
            source = SqlSequencerStore(connection).personalization_source(self.person_id, "2026-12-22")
            self.assertEqual(build_custom_fields(source).as_dict(), {
                "first_name": "Alex",
                "account_name": "AARP",
                "account_type": "Association",
                "platform": "Cvent",
                "next_event_name": "Crawled Spring Summit",
                "next_event_date": "2027-03-10",
                "sdr_name": "Riya Rao",
            })

    def test_admin_permissions_env_key_encryption_revision_audit_and_webhook_secret(self):
        stub = StubSequencerAdapter()
        self.app.config["SEQUENCER_ADAPTER"] = stub
        admin = self.login("admin@example.test")
        manager = self.login("manager@example.test")
        sdr = self.login("riya@example.test")
        ae = self.login("ae@example.test")

        for client in (manager, sdr, ae):
            self.assertEqual(client.get("/admin/sequencer").status_code, 403)
            token = self.csrf(client.get("/handoffs" if client is ae else "/today"))
            self.assertEqual(
                client.post("/admin/sequencer/connection", data={"csrf_token": token, "revision": "0"}).status_code,
                403,
            )

        # 1) Test connection using server APOLLO_API_KEY without encryption key configured.
        with patch.dict(os.environ, {"APOLLO_API_KEY": "env-apollo-key-abc", "CRM_SEQUENCER_ENCRYPTION_KEY": ""}):
            page = admin.get("/admin/sequencer")
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.headers["Cache-Control"], "no-store")
            self.assertEqual(page.headers["Referrer-Policy"], "no-referrer")
            self.assertIn(b"Server APOLLO_API_KEY environment variable", page.data)
            self.assertNotIn(b"env-apollo-key-abc", page.data)
            res = admin.post("/admin/sequencer/connection", data={
                "csrf_token": self.csrf(page), "revision": "0", "api_key": "", "webhook_secret": "",
            }, follow_redirects=True)
            self.assertEqual(res.status_code, 200)
            self.assertIn(b"Displacement", res.data)
            self.assertEqual(stub.seen_keys, ["env-apollo-key-abc"])
            with closing(connect(self.database)) as connection:
                row = connection.execute("SELECT * FROM sequencer_settings WHERE singleton = 1").fetchone()
                self.assertEqual(row["credential_source"], "env")
                self.assertIsNone(row["api_key_encrypted"])
                self.assertEqual(row["revision"], 1)

        # 2) Saving encrypted API key and webhook secret requires valid Fernet key.
        with patch.dict(os.environ, {"CRM_SEQUENCER_ENCRYPTION_KEY": ""}):
            page = admin.get("/admin/sequencer")
            bad = admin.post("/admin/sequencer/connection", data={
                "csrf_token": self.csrf(page), "revision": "1",
                "api_key": "db-apollo-key-xyz", "webhook_secret": "db-webhook-secret",
            })
            self.assertEqual(bad.status_code, 400)
            self.assertIn(b"CRM_SEQUENCER_ENCRYPTION_KEY", bad.data)

        # 3) Save Fernet-encrypted credentials, confirm blank password fields and secret-free audit.
        with patch.dict(os.environ, {"CRM_SEQUENCER_ENCRYPTION_KEY": self.fernet_key}):
            page = admin.get("/admin/sequencer")
            ok = admin.post("/admin/sequencer/connection", data={
                "csrf_token": self.csrf(page), "revision": "1",
                "api_key": "db-apollo-key-xyz", "webhook_secret": "db-webhook-secret",
            }, follow_redirects=True)
            self.assertEqual(ok.status_code, 200)
            self.assertIn(b"Saved encrypted credential", ok.data)
            self.assertNotIn(b"db-apollo-key-xyz", ok.data)
            self.assertNotIn(b"db-webhook-secret", ok.data)
            with closing(connect(self.database)) as connection:
                row = connection.execute("SELECT * FROM sequencer_settings WHERE singleton = 1").fetchone()
                self.assertEqual(row["credential_source"], "encrypted")
                self.assertNotEqual(row["api_key_encrypted"], "db-apollo-key-xyz")
                self.assertNotEqual(row["webhook_secret_encrypted"], "db-webhook-secret")
                self.assertEqual(Fernet(self.fernet_key.encode()).decrypt(row["api_key_encrypted"].encode()).decode(), "db-apollo-key-xyz")
                audits = connection.execute(
                    "SELECT action, details, created_at FROM audit_events WHERE action = 'sequencer_connection_verified' ORDER BY id DESC"
                ).fetchall()
                self.assertEqual(len(audits), 2)
                for entry in audits:
                    self.assertNotIn("db-apollo-key-xyz", entry["details"])
                    self.assertNotIn("db-webhook-secret", entry["details"])
                    entity, entity_id, _before, after = project_event(
                        entry["action"], None, json.loads(entry["details"]), 1, entry["created_at"]
                    )
                    self.assertEqual((entity, entity_id), ("config", "sequencer"))
                    self.assertIn("credential_source", after)

            # 4) Failed test preserves saved credentials and revision.
            self.app.config["SEQUENCER_ADAPTER"] = StubSequencerAdapter(error=SequencerError("Apollo denied access."))
            page = admin.get("/admin/sequencer")
            failed = admin.post("/admin/sequencer/connection", data={
                "csrf_token": self.csrf(page), "revision": "2",
                "api_key": "bad-replacement-key", "webhook_secret": "",
            })
            self.assertEqual(failed.status_code, 400)
            self.assertIn(b"Apollo denied access.", failed.data)
            with closing(connect(self.database)) as connection:
                row = connection.execute("SELECT revision, api_key_encrypted FROM sequencer_settings WHERE singleton = 1").fetchone()
                self.assertEqual(row["revision"], 2)
                self.assertEqual(Fernet(self.fernet_key.encode()).decrypt(row["api_key_encrypted"].encode()).decode(), "db-apollo-key-xyz")

            # 5) Stale revision rejected with 409.
            self.app.config["SEQUENCER_ADAPTER"] = stub
            stale = admin.post("/admin/sequencer/connection", data={
                "csrf_token": self.csrf(page), "revision": "0", "api_key": "", "webhook_secret": "",
            })
            self.assertEqual(stale.status_code, 409)

            # 6) Save preferences (default mailbox + custom field ID map).
            prefs = admin.post("/admin/sequencer/preferences", data={
                "csrf_token": self.csrf(page), "revision": "2",
                "default_email_account_id": "box-a",
                "field_next_event_name": "cf_1",
            }, follow_redirects=True)
            self.assertEqual(prefs.status_code, 200)
            with closing(connect(self.database)) as connection:
                state = SqlSequencerStore(connection, self.fernet_key).public_state()
                self.assertEqual(state["default_email_account_id"], "box-a")
                self.assertEqual(state["custom_field_map"], {"next_event_name": "cf_1"})

            # 7) Webhook route uses the saved encrypted webhook secret.
            with closing(connect(self.database)) as connection, connection:
                campaign_id = connection.execute(
                    "INSERT INTO campaigns(name, created_by, created_at) VALUES ('R501 Test', 1, ?)",
                    (timestamp(self.now),),
                ).lastrowid
                member_id = connection.execute(
                    "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at) VALUES (?, ?, 1, ?)",
                    (campaign_id, self.person_id, timestamp(self.now)),
                ).lastrowid
            payload = json.dumps({"event_id": "r501-ev-1", "member_id": member_id, "type": "sent"}).encode("utf-8")
            bad_sig = admin.post("/api/sequencer/events", data=payload, content_type="application/json",
                                 headers={"X-Nunify-Signature": "sha256=bad"})
            self.assertEqual(bad_sig.status_code, 401)
            good_sig = "sha256=" + hmac.new(b"db-webhook-secret", payload, hashlib.sha256).hexdigest()
            ok_ev = admin.post("/api/sequencer/events", data=payload, content_type="application/json",
                               headers={"X-Nunify-Signature": good_sig})
            self.assertEqual(ok_ev.status_code, 201)
            dup_ev = admin.post("/api/sequencer/events", data=payload, content_type="application/json",
                                headers={"X-Nunify-Signature": good_sig})
            self.assertEqual(dup_ev.get_json(), {"status": "already_recorded"})

        # 8) Wrong encryption key fails safely without leaking plaintext.
        wrong_key = Fernet.generate_key().decode("ascii")
        with patch.dict(os.environ, {"CRM_SEQUENCER_ENCRYPTION_KEY": wrong_key}):
            with closing(connect(self.database)) as connection:
                with self.assertRaises(SequencerError) as err:
                    SqlSequencerStore(connection).stored_credentials()
                self.assertIn("CRM_SEQUENCER_ENCRYPTION_KEY", str(err.exception))
            blocked = admin.post("/api/sequencer/events", data=payload, content_type="application/json")
            self.assertEqual(blocked.status_code, 503)

    def test_webhook_capabilities_metadata_documents_apollo_gap(self):
        self.assertFalse(APOLLO_WEBHOOK_CAPABILITIES["direct_webhooks_supported"])
        self.assertEqual(APOLLO_WEBHOOK_CAPABILITIES["events_contract"], "POST /api/sequencer/events")
        self.assertEqual(
            APOLLO_WEBHOOK_CAPABILITIES["required_events"],
            ("sent", "opened", "clicked", "replied", "bounced", "unsubscribed"),
        )


@unittest.skipUnless(os.environ.get("CRM_TEST_POSTGRES_URL"), "Set CRM_TEST_POSTGRES_URL for PostgreSQL verification.")
class PostgresR501SequencerTest(unittest.TestCase):
    def test_sequencer_settings_schema_is_idempotent_on_postgres(self):
        from test_postgres_pilot import PostgresDatabase
        from crm_store import initialize as initialize_crm
        from workflow_store import initialize as initialize_workflow

        helper = PostgresDatabase()
        helper.addCleanup = self.addCleanup
        helper.fail = self.fail
        dsn = helper.database_target()
        initialize_crm(dsn)
        with closing(connect(dsn)) as connection:
            initialize_workflow(connection)
            initialize_sequencer(connection)
            initialize_sequencer(connection)
            state = SqlSequencerStore(connection, Fernet.generate_key().decode("ascii")).public_state()
            self.assertEqual(state["revision"], 0)
            self.assertFalse(state["connected"])


if __name__ == "__main__":
    unittest.main()
