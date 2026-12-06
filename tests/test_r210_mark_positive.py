import json
import os
import sys
import unittest
from contextlib import closing
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from unittest.mock import patch

from crm_store import connect
from handoff_store import initialize as initialize_handoffs
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_r208_contact_handoff import NOW, ContactHandoffTest
from workflow_store import timestamp, transaction
import worker


class MailSink:
    def __init__(self):
        self.recipients = []
        self.messages = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def ehlo(self):
        return 250, b"test sink"

    def starttls(self, *, context):
        return 220, b"test sink"

    def mail(self, sender):
        self.sender = sender
        self.recipients = []
        return 250, b"accepted"

    def rcpt(self, recipient):
        self.recipients.append(recipient)
        return 250, b"accepted"

    def data(self, data):
        self.messages.append((list(self.recipients), BytesParser(policy=policy.default).parsebytes(data)))
        return 250, b"submitted to local sink"


class MarkPositiveTest(unittest.TestCase):
    database_target = ContactHandoffTest.database_target
    clean_directory = staticmethod(ContactHandoffTest.clean_directory)
    add_person = ContactHandoffTest.add_person
    login = ContactHandoffTest.login
    fields = ContactHandoffTest.fields

    def setUp(self):
        self.offline = patch.dict(os.environ, {"CRM_HANDOFF_EMAIL_ENABLED": "0"})
        self.offline.start()
        self.addCleanup(self.offline.stop)
        ContactHandoffTest.setUp(self)

    def submit(self, **patches):
        data = ContactHandoffTest.values(self, self.rep.get(self.account_url), self.manual)
        valid = dict(context="They asked for a registration product demonstration.")
        return self.rep.post(self.action, data={**data, **valid, **patches})

    def test_dialog_and_server_validation(self):
        page = self.rep.get(self.account_url).data
        self.assertIn(b'<dialog id="positive-dialog"', page)
        self.assertIn(b'name="context" required minlength="30"', page)
        response = self.submit(context="Exactly under thirty chars")
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"at least 30 characters", response.data)
        self.assertEqual(self.submit(outcome="meeting_booked").status_code, 400)
        self.assertEqual(self.submit(context="X" * 30).status_code, 303)

    def test_former_sdr_sees_only_handoffs_addressed_to_their_user_id_before_email(self):
        recipient = self.login("jordan")
        other_ae = self.login("ae")
        admin = self.login("admin")
        with closing(connect(self.database)) as db, transaction(db):
            user = db.execute("SELECT id, name, role FROM users WHERE email = ?", ("jordan@example.test",)).fetchone()
            self.assertEqual(user["role"], "sdr")
            db.execute("UPDATE users SET name = ? WHERE id = ?", (user["name"], self.ae))

        role_form = f"/team/users/{user['id']}/role"
        fields = self.fields(admin.get("/team"), role_form)
        self.assertEqual(admin.post(role_form, data={**fields, "role": "ae"}).status_code, 303)
        with patch("smtplib.SMTP") as smtp:
            submission = self.submit(ae_id=user["id"])
            self.assertEqual(submission.status_code, 303)
            detail = submission.location
            link = f'href="{detail}"'.encode()
            self.assertEqual(self.submit(ae_id=user["id"]).location, detail)
            self.assertIn(link, self.rep.get("/handoffs").data)
            for status in ("pending", "delivering", "failed", "delivered"):
                with self.subTest(status=status):
                    with closing(connect(self.database)) as db, transaction(db):
                        error = "Fixture SMTP diagnostic" if status == "failed" else None
                        db.execute("UPDATE handoffs SET status = ?, last_error = ? WHERE person_id = ?",
                                   (status, error, self.manual))
                    self.assertNotIn(link, other_ae.get("/handoffs").data)
                    self.assertEqual(other_ae.get(detail).status_code, 403)
                    page = recipient.get("/handoffs")
                    self.assertEqual(page.status_code, 200)
                    self.assertTrue(link in page.data, f"Recipient's handoff is missing while {status}")
                    view = recipient.get(detail)
                    self.assertEqual(view.status_code, 200)
                    self.assertIn(b"Discuss the demo with the AE.", view.data)
                    self.assertNotIn(b"Fixture SMTP diagnostic", view.data)
                    self.assertNotIn(b"Retry delivery", view.data)
            with recipient.session_transaction() as session:
                token = session["csrf"]
            self.assertEqual(recipient.post(detail + "/retry", data={"csrf_token": token}).status_code, 403)
            self.assertEqual(recipient.get(self.account_url).status_code, 403)
            smtp.assert_not_called()
        with closing(connect(self.database)) as db:
            rows = db.execute("SELECT ae_id, requested_by, hubspot_status, attempts, receipt FROM handoffs").fetchall()
            self.assertEqual([tuple(row) for row in rows], [(user["id"], self.owner, "pending", 0, None)])

    def test_live_worker_without_mail_keeps_handoff_pending_for_real_delivery(self):
        self.assertEqual(self.submit().status_code, 303)

        def run_once(mode):
            args = ["worker.py", "--db", str(self.database), "--once", mode]
            with patch.object(sys, "argv", args), patch.dict(os.environ, {"APOLLO_API_KEY": "fixture"}), \
                    patch("apollo_provider.ApolloProvider", autospec=True) as provider:
                worker.main()
                self.assertFalse(provider.return_value.method_calls)

        run_once("--live-apollo")
        with closing(connect(self.database)) as db:
            row = db.execute("SELECT status, attempts, receipt, hubspot_status FROM handoffs").fetchone()
            self.assertEqual(tuple(row), ("pending", 0, None, "pending"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM offline_handoff_receipts").fetchone()[0], 0)

        run_once("--offline")
        with closing(connect(self.database)) as db:
            row = db.execute("SELECT status, attempts, receipt, hubspot_status FROM handoffs").fetchone()
            self.assertEqual((row["status"], row["attempts"], row["hubspot_status"]), ("delivered", 1, "pending"))
            self.assertTrue(row["receipt"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM offline_handoff_receipts").fetchone()[0], 1)

    def test_deleted_contact_handoff_is_retained_but_no_longer_linked_from_the_account(self):
        handoff_url = self.submit().location
        link = f'href="{handoff_url}"'.encode()
        admin = self.login("admin")
        self.assertIn(link, admin.get(self.account_url).data)
        contact_url = f"{self.account_url}/contacts/{self.manual}"
        action = contact_url + "/delete"
        form = self.fields(admin.get(contact_url), action)
        self.assertEqual(admin.post(action, data=form).status_code, 303)
        self.assertNotIn(link, admin.get(self.account_url).data)
        self.assertNotIn(link, admin.get("/handoffs").data)
        self.assertEqual(admin.get(handoff_url).status_code, 404)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoffs WHERE person_id = ?", (self.manual,)).fetchone()[0], 1)

    def test_saves_pending_hubspot_and_notifies_the_staff_in_app(self):
        out = self.submit()
        self.assertEqual(out.status_code, 303)
        with closing(connect(self.database)) as db:
            self.assertEqual(tuple(db.execute("SELECT hubspot_status, status FROM handoffs").fetchone()),
                             ("pending", "pending"))
        for role in ("admin", "manager"):
            page = self.login(role).get("/handoffs").data
            self.assertIn(b"Positive handoffs awaiting HubSpot", page)
            self.assertIn(b"HubSpot status", page)
        self.assertNotIn(b"Positive handoffs awaiting HubSpot", self.rep.get("/handoffs").data)

    def test_hubspot_status_upgrade_preserves_existing_delivery_and_repeats(self):
        self.assertEqual(self.submit().status_code, 303)
        with closing(connect(self.database)) as db:
            with transaction(db):
                db.execute("UPDATE handoffs SET status = 'delivered', receipt = 'fixture-receipt'")
                db.execute("ALTER TABLE handoffs DROP COLUMN hubspot_status")
            initialize_handoffs(db)
            initialize_handoffs(db)
            self.assertEqual(tuple(db.execute("SELECT status, receipt, hubspot_status FROM handoffs").fetchone()),
                             ("delivered", "fixture-receipt", "pending"))

    def test_email_sink_receives_selected_ae_and_managers_with_required_payload(self):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE people SET title = 'Events Director', phone = '555 0100', linkedin_url = ? WHERE id = ?",
                       ("https://www.linkedin.com/in/handoff-fixture", self.manual))
            db.executemany("""
                INSERT INTO users(name, email, role, timezone, password_hash, active)
                VALUES (?, ?, 'manager', 'Asia/Kolkata', 'fixture', ?)
            """, (("Second Active Manager", "manager2@example.test", 1), ("Disabled Manager", "disabled@example.test", 0)))
            for number in range(12):
                db.execute("""
                    INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note, occurred_at)
                    VALUES (?, ?, ?, 'email', 'replied', 'inbound', ?, ?)
                """, (self.account, self.manual, self.owner, f"Fixture activity {number:02d}",
                      timestamp(NOW - timedelta(minutes=12 - number))))
        sink = MailSink()
        with patch.dict(os.environ, {"CRM_HANDOFF_EMAIL_ENABLED": "1", "CRM_HANDOFF_SMTP_HOST": "unused.example.test",
                                     "CRM_HANDOFF_SMTP_FROM": "crm@example.test"}), patch("smtplib.SMTP", return_value=sink):
            out = self.submit(outcome="meeting_booked", meeting_at="2026-12-02T11:30")
            self.assertEqual(out.status_code, 303)
            self.assertEqual(self.submit(outcome="meeting_booked", meeting_at="2026-12-02T11:30").status_code, 303)
        (recipients, message), = sink.messages
        self.assertEqual(recipients, ["ae@example.test", "manager@example.test", "manager2@example.test"])
        body = message.get_content()
        for content in ("R2-08 Handoff Test", "Events Director", "555 0100", "handoff-fixture", "Meeting booked",
                        "2026-12-02", "They asked for a registration", "Fixture activity 11", "Fixture activity 02"):
            self.assertIn(content, body)
        self.assertNotIn("Fixture activity 01", body)
        self.assertTrue(message["Message-ID"].startswith("<nunify-handoff-"))
        with closing(connect(self.database)) as db:
            self.assertEqual(tuple(db.execute("SELECT status, hubspot_status FROM handoffs").fetchone()),
                             ("delivered", "pending"))
            self.assertEqual(db.execute("SELECT stage FROM account_work WHERE account_id = ?", (self.account,)).fetchone()[0],
                             "positive")
            self.assertEqual(db.execute("SELECT outreach_status FROM people WHERE id = ?", (self.manual,)).fetchone()[0],
                             "positive")
            audit = db.execute("""
                SELECT user_id, CAST("before" AS TEXT), CAST("after" AS TEXT)
                FROM audit_log WHERE action = 'handoff_created'
            """).fetchone()
            self.assertEqual(audit[0], self.owner)
            self.assertEqual(json.loads(audit[1])["outreach_status"], "not_contacted")
            after = json.loads(audit[2])
            self.assertEqual((after["outreach_status"], after["hubspot_status"]), ("positive", "pending"))
            self.assertNotIn("context", after)
        self.assertEqual(self.login("ae").get(out.location).status_code, 200)

    def test_rejected_recipient_preserves_the_handoff_without_sending_a_partial_email(self):
        class RejectManager(MailSink):
            def rcpt(self, recipient):
                if recipient == "manager@example.test":
                    return 550, b"fixture rejection"
                return super().rcpt(recipient)

        sink = RejectManager()
        with patch.dict(os.environ, {"CRM_HANDOFF_EMAIL_ENABLED": "1", "CRM_HANDOFF_SMTP_HOST": "unused.example.test",
                                     "CRM_HANDOFF_SMTP_FROM": "crm@example.test"}), patch("smtplib.SMTP", return_value=sink):
            response = self.submit()
        self.assertEqual(response.status_code, 303)
        self.assertEqual(sink.messages, [])
        with closing(connect(self.database)) as db:
            self.assertEqual(tuple(db.execute("SELECT status, hubspot_status FROM handoffs").fetchone()),
                             ("failed", "pending"))
        self.assertIn(b"rejected a recipient before any message was sent", self.login("manager").get(response.location).data)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL handoff verification.")
class PostgresMarkPositiveTest(PostgresDatabase, MarkPositiveTest):
    pass
