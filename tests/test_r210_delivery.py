"""R2-10.4 email dispatch, disclosure and recovery with disposable records."""

import os
import unittest
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

from crm_core.handoffs import deliver_pending_handoff
from crm_store import connect
from handoff_email import HandoffEmailDelivery
from handoff_store import OfflineAEProvider, SqlHandoffStore
from test_postgres_pilot import PostgresDatabase, TEST_URL
import test_r210_mark_positive as fixtures
from workflow_store import timestamp, transaction


class DeliveryRecoveryTest(unittest.TestCase):
    setUp = fixtures.MarkPositiveTest.setUp
    database_target = fixtures.MarkPositiveTest.database_target
    clean_directory = staticmethod(fixtures.MarkPositiveTest.clean_directory)
    add_person = fixtures.MarkPositiveTest.add_person
    login = fixtures.MarkPositiveTest.login
    fields = fixtures.MarkPositiveTest.fields
    submit = fixtures.MarkPositiveTest.submit

    def smtp_environment(self):
        return patch.dict(os.environ, {
            "CRM_HANDOFF_EMAIL_ENABLED": "1", "CRM_HANDOFF_SMTP_HOST": "unused.example.test",
            "CRM_HANDOFF_SMTP_PORT": "587", "CRM_HANDOFF_SMTP_FROM": "crm@example.test", "CRM_HANDOFF_SMTP_USERNAME": "",
            "CRM_HANDOFF_SMTP_PASSWORD": "",
        })

    def test_expired_smtp_after_acceptance_requires_staff_review_without_redelivery(self):
        class InterruptedAfterAcceptance(HandoffEmailDelivery):
            def deliver(self, key, payload):
                super().deliver(key, payload)
                raise SystemExit("Simulated interruption after SMTP accepted DATA")

        response = self.submit()
        self.assertEqual(response.status_code, 303)
        sink = fixtures.MailSink()
        later = lambda: fixtures.NOW + timedelta(minutes=2)
        with self.smtp_environment(), patch("smtplib.SMTP", return_value=sink), closing(connect(self.database)) as db:
            store = SqlHandoffStore(db)
            with self.assertRaises(SystemExit):
                deliver_pending_handoff(store, InterruptedAfterAcceptance(store), clock=lambda: fixtures.NOW)
            self.assertEqual(len(sink.messages), 1)
            result = deliver_pending_handoff(store, HandoffEmailDelivery(store), clock=later)
            self.assertEqual(result["status"], "failed")
            self.assertIsNone(deliver_pending_handoff(store, HandoffEmailDelivery(store), clock=later))
            self.assertEqual(len(sink.messages), 1)
            state = db.execute("SELECT status, attempts, last_error, idempotency_key FROM handoffs").fetchone()
            self.assertEqual((state["status"], state["attempts"]), ("failed", 1))
            self.assertIn(state["idempotency_key"], state["last_error"])
            self.assertIn(state["idempotency_key"], str(sink.messages[0][1]["Message-ID"]))
            self.assertIn(b"Retry delivery", self.login("manager").get(response.location).data)

    def test_expired_delivery_with_an_offline_receipt_settles_without_smtp(self):
        response = self.submit()
        self.assertEqual(response.status_code, 303)
        with closing(connect(self.database)) as db:
            store = SqlHandoffStore(db)
            saved = db.execute("SELECT id, idempotency_key FROM handoffs").fetchone()
            with transaction(db):
                store.claim_handoff(saved["id"], "interrupted", fixtures.NOW - timedelta(seconds=1))
            receipt = OfflineAEProvider(db).deliver(saved["idempotency_key"], {})
            with self.smtp_environment(), patch("smtplib.SMTP", return_value=fixtures.MailSink()) as smtp:
                result = deliver_pending_handoff(store, HandoffEmailDelivery(store), clock=lambda: fixtures.NOW)
            self.assertEqual(result["status"], "delivered")
            smtp.assert_not_called()
            row = db.execute("SELECT receipt, attempts FROM handoffs").fetchone()
            self.assertEqual(tuple(row), (receipt, 1))

    def test_immediate_delivery_uses_only_the_new_handoff_and_its_contact_history(self):
        old = self.submit()
        self.assertEqual(old.status_code, 303)
        with closing(connect(self.database)) as db, transaction(db):
            for number in range(11):
                db.execute("""
                    INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note, occurred_at)
                    VALUES (?, ?, ?, 'email', 'replied', 'inbound', ?, ?)
                """, (self.account, self.locked, self.owner, f"Selected contact {number:02d}", timestamp(fixtures.NOW)))
            db.execute("""
                INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note, occurred_at)
                VALUES (?, ?, ?, 'email', 'replied', 'inbound', 'Other contact private note', ?)
            """, (self.account, self.manual, self.owner, timestamp(fixtures.NOW)))
        sink = fixtures.MailSink()
        with self.smtp_environment(), patch("smtplib.SMTP", return_value=sink):
            self.assertEqual(self.submit(person_id=self.locked).status_code, 303)
        (recipients, message), = sink.messages
        body = message.get_content()
        self.assertEqual(recipients, ["ae@example.test", "manager@example.test"])
        self.assertIn("Contact: Locked Candidate", body)
        self.assertIn("Email: Unavailable", body)
        self.assertNotIn("Other contact private note", body)
        self.assertNotIn("Selected contact 00", body)
        self.assertEqual([line for line in body.splitlines() if line.startswith("Selected contact ")],
                         [f"Selected contact {i:02d}" for i in range(10, 0, -1)])
        with closing(connect(self.database)) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT status FROM handoffs ORDER BY id")],
                             ["pending", "delivered"])


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to verify PostgreSQL handoff delivery.")
class PostgresDeliveryRecoveryTest(PostgresDatabase, DeliveryRecoveryTest):
    pass
