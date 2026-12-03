"""Structured audit evidence through successful, refused and failed HTTP actions."""

import csv
import io
import re
import unittest
from contextlib import closing
from unittest.mock import patch

import test_r212_audit_history as history
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


class AuditProducerTest(unittest.TestCase):
    setUp = history.AuditHistoryTest.setUp
    database_target = history.AuditHistoryTest.database_target
    login = history.AuditHistoryTest.login
    post = history.AuditHistoryTest.post
    entries = history.AuditHistoryTest.entries

    def test_source_report_export_records_actual_scope_and_downloaded_row_count(self):
        with closing(connect(self.database)) as db, transaction(db):
            account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('export', 'Export fixture', 'export.example.org')
            """).lastrowid
            for source in ("cvent", "directory"):
                db.execute("""
                    INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json)
                    VALUES (?, 'one', '', 'fixture', ?, '{}', '{}')
                """, (source, account))
        self.assertEqual(self.post(self.login("manager"), "/operations/source-report").status_code, 403)
        self.assertEqual(self.entries("source_report_export"), [])
        result = self.post(self.login("admin"), "/operations/source-report")
        self.assertEqual(result.status_code, 200)
        data_rows = list(csv.reader(io.StringIO(result.get_data(as_text=True))))[1:]
        self.assertCountEqual([row[0] for row in data_rows], ["cvent", "directory"])
        entry, = self.entries("source_report_export")
        self.assertEqual(entry[1:7], (self.users["admin"], "source_report_export", "export", "source_report",
                                     None, {"scope": "all", "rows": len(data_rows)}))

    def test_export_formatting_failure_rolls_back_both_audit_records(self):
        admin = self.login("admin")
        with patch("growth_ops.csv.writer", side_effect=RuntimeError("CSV formatting failed")):
            with self.assertRaisesRegex(RuntimeError, "CSV formatting failed"):
                self.post(admin, "/operations/source-report")
        self.assertEqual(self.entries("source_report_export"), [])
        with closing(connect(self.database, read_only=True)) as db:
            raw = db.execute("SELECT COUNT(*) FROM audit_events WHERE action='source_report_export'").fetchone()
            self.assertEqual(raw[0], 0)

    def test_soft_delete_rolls_back_if_structured_audit_cannot_be_saved(self):
        with closing(connect(self.database)) as db, transaction(db):
            account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('keep', 'Keep fixture', 'keep.example.org')
            """).lastrowid
        admin = self.login("admin")
        with patch("workflow_store.append_audit_log", side_effect=RuntimeError("audit write failed")):
            with self.assertRaisesRegex(RuntimeError, "audit write failed"):
                self.post(admin, f"/accounts/{account}/delete")
        with closing(connect(self.database, read_only=True)) as db:
            self.assertIsNone(db.execute("SELECT deleted_at FROM accounts WHERE id=?", (account,)).fetchone()[0])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_events WHERE action='account_deleted'").fetchone()[0], 0)
        self.assertEqual(self.entries("account_deleted"), [])

    def test_source_key_activation_rotation_and_repeated_revocation(self):
        admin = self.login("admin")
        slug = "audit-source"
        for previous_state in (False, True):
            self.assertEqual(self.post(admin, "/sources/keys", name="Audit source", slug=slug).status_code, 200)
            entry = self.entries("source_key_rotated")[-1]
            self.assertEqual(entry[1:7], (self.users["admin"], "source_key_rotated", "source", slug,
                                          {"key_active": previous_state}, {"key_active": True}))
        for _ in range(2):
            self.assertEqual(self.post(admin, f"/sources/{slug}/keys/revoke").status_code, 303)
        revoked, = self.entries("source_key_revoked")
        self.assertEqual(revoked[3:7], ("source", slug, {"key_active": True}, {"key_active": False}))

    def test_merge_snapshot_only_after_confirmation_and_no_second_log_on_replay(self):
        with closing(connect(self.database)) as db, transaction(db):
            accounts = [
                db.execute("INSERT INTO accounts(identity_key, name, domain) VALUES (?, ?, ?)",
                           (key, key, f"{key}.example.org")).lastrowid
                for key in ("first", "second")
            ]
            person = db.execute("INSERT INTO people(account_id, name) VALUES (?, 'Audit fixture')",
                                (accounts[1],)).lastrowid
        admin = self.login("admin")
        preview = self.post(admin, "/account-merges/preview", first_account_id=accounts[1],
                            second_account_id=accounts[0])
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(self.entries("account_merge"), [])
        token = re.search(rb'name="merge_preview" value="([^"]+)"', preview.data)
        self.assertIsNotNone(token)
        payload = {"merge_preview": token[1].decode()}
        self.assertEqual(self.post(admin, "/account-merges/confirm", **payload).status_code, 303)
        self.assertEqual(self.post(admin, "/account-merges/confirm", **payload).status_code, 409)
        entry, = self.entries("account_merge")
        self.assertEqual(entry[1:5], (self.users["admin"], "account_merge", "account", str(accounts[0])))
        self.assertEqual(entry[5]["from_ids"], [accounts[1]])
        self.assertEqual(entry[6]["to_id"], accounts[0])
        with closing(connect(self.database, read_only=True)) as db:
            owner = db.execute("SELECT account_id FROM people WHERE id=?", (person,)).fetchone()
            self.assertEqual(owner[0], entry[6]["to_id"])

    def test_positive_snapshot_matches_saved_person_stage_and_excludes_context(self):
        with closing(connect(self.database)) as db, transaction(db):
            account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('positive', 'Positive fixture', 'positive.example.org')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id, revision, stage) VALUES (?, ?, 1, 'working')",
                       (account, self.users["riya"]))
            person = db.execute("""
                INSERT INTO people(account_id, name, persona, email) VALUES (?, 'Contact', 'P1', 'redacted@example.org')
            """, (account,)).lastrowid
        values = dict(revision=1, person_id=person, ae_id=self.users["ae"], outcome="meeting_booked",
                      meeting_at="2026-11-25T16:00", context="The team agreed to meet. This context stays private.",
                      next_step="Arrange the follow-up")
        endpoint = f"/accounts/{account}/handoffs"
        self.assertEqual(self.post(self.login("jordan"), endpoint, **values).status_code, 403)
        self.assertEqual(self.entries("handoff_created"), [])
        rep = self.login("riya")
        self.assertEqual(self.post(rep, endpoint, **values).status_code, 303)
        self.assertEqual(self.post(rep, endpoint, **values).status_code, 303)
        entry, = self.entries("handoff_created")
        with closing(connect(self.database, read_only=True)) as db:
            handoff = db.execute("SELECT id FROM handoffs WHERE account_id=?", (account,)).fetchone()[0]
            stage = db.execute("SELECT stage FROM account_work WHERE account_id=?", (account,)).fetchone()[0]
            outreach = db.execute("SELECT outreach_status FROM people WHERE id=?", (person,)).fetchone()[0]
        self.assertEqual(entry[1:5], (self.users["riya"], "handoff_created", "handoff", str(handoff)))
        self.assertEqual(entry[5]["account_stage"], "working")
        self.assertEqual((entry[6]["person_id"], entry[6]["account_stage"], entry[6]["outreach_status"]),
                         (person, stage, outreach))
        self.assertNotIn(values["context"], repr(entry))
        self.assertNotIn("redacted@example.org", repr(entry))


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL audit producer verification.")
class PostgresAuditProducerTest(PostgresDatabase, AuditProducerTest):
    pass
