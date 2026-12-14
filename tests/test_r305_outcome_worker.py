"""Nightly sync through the worker, followed by rendered SDR and Manager flows."""

from contextlib import closing, nullcontext
from datetime import timedelta
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

from assignment_history_store import add_assignment
from crm_core.hubspot_outcomes import DealOutcome
from crm_store import connect
from hubspot_store import SqlHubSpotStore
from test_postgres_pilot import PostgresDatabase, TEST_URL
import test_r208_contact_handoff as fixtures
from test_r301_storage import CATALOG
import worker
from workflow_store import timestamp, transaction


class OutcomeWorkerTest(unittest.TestCase):
    database_target = fixtures.ContactHandoffTest.database_target
    clean_directory = staticmethod(fixtures.ContactHandoffTest.clean_directory)
    add_person = fixtures.ContactHandoffTest.add_person
    login = fixtures.ContactHandoffTest.login
    fields = fixtures.ContactHandoffTest.fields

    def setUp(self):
        fixtures.ContactHandoffTest.setUp(self)
        self.app.config["CRM_HUBSPOT_TEST_ACCOUNT_ID"] = ""
        self.enterContext(patch.dict("os.environ", {
            "CRM_HUBSPOT_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "CRM_HANDOFF_EMAIL_ENABLED": "0",
        }))
        self.db = self.enterContext(closing(connect(self.database)))
        self.at = fixtures.NOW
        self.app.config["CRM_CLOCK"] = lambda: self.at
        admin = self.db.execute("SELECT id FROM users WHERE role='admin'").fetchone()[0]
        self.new_sdr = self.db.execute("SELECT id FROM users WHERE email='jordan@example.test'").fetchone()[0]
        SqlHubSpotStore(self.db).save_connection(0, "offline", dict(CATALOG, account_id="99"), admin, self.at)

        response = self.rep.post(self.action, data=fixtures.ContactHandoffTest.values(
            self, self.rep.get(self.account_url), self.manual,
        ))
        self.assertEqual(response.status_code, 303)
        self.handoff_id = int(response.location.rsplit("/", 1)[-1])
        with transaction(self.db):
            self.db.execute("UPDATE handoffs SET hubspot_status='pushed', hubspot_deal_id='101' WHERE id=?",
                            (self.handoff_id,))
            self.db.execute("UPDATE hubspot_deliveries SET portal='99', deal_id='101' WHERE handoff_id=?",
                            (self.handoff_id,))
            self.db.execute("UPDATE account_work SET stage='handed_off' WHERE account_id=?", (self.account,))
            add_assignment(self.db, self.account, self.owner, admin, timestamp(self.at - timedelta(days=100)))
            self.db.execute("INSERT INTO tasks(account_id,owner_id,title,due_on) VALUES (?,?,?,?)",
                            (self.account, self.owner, "Saved follow-up", self.at.date().isoformat()))
        self.close_date = self.at.date() - timedelta(days=89)

    def session(self, key, portal):
        return nullcontext(self)

    def customer_domains(self):
        return []

    def open_deal_domains(self):
        return []

    def fetch_deals(self, key, portal, deal_ids):
        self.assertEqual((portal, deal_ids), ("99", ["101"]))
        return {"101": DealOutcome("closedlost", "500.00", "USD", self.close_date, "lost")}

    def pass_once(self):
        with patch.object(worker.workflow_store, "utcnow", lambda: self.at):
            worker.run_pass(self.db, None, None, connectors={}, hubspot_inbound=self,
                            hubspot_outcomes=self, hubspot_portal="99")

    def test_newer_pending_and_failed_handoff_preserves_positive_stage_and_owner(self):
        with transaction(self.db):
            self.db.execute("UPDATE account_work SET stage='working' WHERE account_id=?", (self.account,))
        response = self.rep.post(self.action, data=fixtures.ContactHandoffTest.values(
            self, self.rep.get(self.account_url), self.locked,
        ))
        self.assertEqual(response.status_code, 303)
        newer = int(response.location.rsplit("/", 1)[-1])
        for status in ("pending", "failed"):
            with self.subTest(status=status):
                with transaction(self.db):
                    self.db.execute("UPDATE handoffs SET hubspot_status=? WHERE id=?", (status, newer))
                self.pass_once()
                work = self.db.execute("SELECT stage,owner_id FROM account_work WHERE account_id=?",
                                       (self.account,)).fetchone()
                self.assertEqual(tuple(work), ("positive", self.owner))
                self.assertEqual(self.db.execute(
                    "SELECT outcome FROM handoff_deal_outcomes WHERE handoff_id=?", (self.handoff_id,),
                ).fetchone()[0], "lost")
            self.at += timedelta(days=1)

        # HubSpot can attach a new handoff to the same existing deal.
        with transaction(self.db):
            self.db.execute("UPDATE handoffs SET hubspot_status='pushed', hubspot_deal_id='101' WHERE id=?",
                            (newer,))
            self.db.execute("UPDATE hubspot_deliveries SET portal='99', deal_id='101' WHERE handoff_id=?",
                            (newer,))
        self.pass_once()
        self.assertEqual(tuple(self.db.execute(
            "SELECT stage,owner_id FROM account_work WHERE account_id=?", (self.account,),
        ).fetchone()), ("nurture", None))
        self.assertEqual(self.db.execute(
            "SELECT outcome FROM handoff_deal_outcomes WHERE handoff_id=?", (newer,),
        ).fetchone()[0], "lost")

    def test_older_unenrolled_handoff_allows_loss_and_recycling(self):
        with transaction(self.db):
            older = self.db.execute("""
                INSERT INTO handoffs(account_id,person_id,ae_id,requested_by,outcome,context,next_step,
                                     payload,idempotency_key,created_at)
                SELECT account_id,?,ae_id,requested_by,outcome,context,next_step,payload,'older-legacy',?
                FROM handoffs WHERE id=?
            """, (self.locked, timestamp(self.at - timedelta(days=1)), self.handoff_id)).lastrowid
        for expected_stage, expected_owner in (("lost", self.owner), ("nurture", None)):
            self.pass_once()
            work = self.db.execute("SELECT stage,owner_id FROM account_work WHERE account_id=?",
                                   (self.account,)).fetchone()
            self.assertEqual(tuple(work), (expected_stage, expected_owner))
            self.at += timedelta(days=1)
        self.assertIsNone(self.db.execute(
            "SELECT handoff_id FROM hubspot_deliveries WHERE handoff_id=?", (older,),
        ).fetchone())

    def test_recycled_account_appears_in_the_sdr_pool_and_can_be_reassigned(self):
        pool_entry = b"<h3>R2-08 Handoff Test</h3>"
        self.pass_once()
        old_owner = self.rep.get(self.account_url)
        self.assertEqual(old_owner.status_code, 200)
        self.assertIn(b">Lost<", old_owner.data)
        self.assertNotIn(b'<summary>Mark Positive</summary>', old_owner.data)
        contact_url = f"{self.account_url}/contacts/{self.locked}"
        self.assertNotIn(b">Mark Positive</a>", self.rep.get(contact_url).data)
        with self.rep.session_transaction() as session:
            csrf = session["csrf"]
        revision = self.db.execute("SELECT revision FROM account_work WHERE account_id=?",
                                   (self.account,)).fetchone()[0]
        blocked = self.rep.post(self.action, data={
            "csrf_token": csrf, "revision": revision, "person_id": self.locked, "ae_id": self.ae,
            "outcome": "demo_requested", "context": "The prospect asked about event registration.",
            "next_step": "Review the request.",
        })
        self.assertEqual(blocked.status_code, 403)
        self.assertFalse(pool_entry in self.rep.get("/my-accounts?filter=pool").data)

        self.at += timedelta(days=1)
        self.pass_once()
        self.assertEqual(self.rep.get(self.account_url).status_code, 403)
        self.assertTrue(pool_entry in self.rep.get("/my-accounts?filter=pool").data)
        manager = self.login("manager")
        assignment = f"/assignment/{self.account}?filter=unassigned"
        form = manager.get("/assignment?filter=unassigned")
        self.assertIn(b">Nurture<", form.data)
        self.assertEqual(manager.post(assignment, data={
            **self.fields(form, assignment), "owner_id": self.new_sdr,
        }).status_code, 303)
        self.assertEqual(self.login("jordan").get(self.account_url).status_code, 200)
        self.assertFalse(pool_entry in self.rep.get("/my-accounts?filter=pool").data)

        self.at += timedelta(days=1)
        self.pass_once()
        work = self.db.execute("SELECT owner_id, stage FROM account_work WHERE account_id=?",
                               (self.account,)).fetchone()
        self.assertEqual(tuple(work), (self.new_sdr, "nurture"))
        self.assertEqual(self.db.execute("SELECT owner_id FROM tasks WHERE account_id=?", (self.account,)).fetchone()[0],
                         self.new_sdr)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 1)


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresOutcomeWorkerTest(PostgresDatabase, OutcomeWorkerTest):
    pass
