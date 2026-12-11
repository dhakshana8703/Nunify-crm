"""R3-04 Admin Sync now UI, role gates, audit log and SDR suppression banner/blocks."""
from contextlib import closing, contextmanager
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from crm_store import connect
from hubspot_store import SqlHubSpotStore
from test_postgres_pilot import PostgresDatabase, TEST_URL
import test_r208_contact_handoff as fixtures
from test_r301_storage import CATALOG
from workflow_store import transaction


class UIInboundProvider:
    def __init__(self):
        self.customers = ["customer.example"]
        self.open_deals = ["handoff.example"]

    @contextmanager
    def session(self, key, expected_account_id):
        yield self

    def customer_domains(self):
        return list(self.customers)

    def open_deal_domains(self):
        return list(self.open_deals)


class SyncUiTest(unittest.TestCase):
    database_target = fixtures.ContactHandoffTest.database_target
    clean_directory = staticmethod(fixtures.ContactHandoffTest.clean_directory)
    add_person = fixtures.ContactHandoffTest.add_person
    login = fixtures.ContactHandoffTest.login
    fields = fixtures.ContactHandoffTest.fields

    def setUp(self):
        fixtures.ContactHandoffTest.setUp(self)
        self.enterContext(patch.dict("os.environ", {"CRM_HUBSPOT_ENCRYPTION_KEY": Fernet.generate_key().decode()}))
        self.provider = UIInboundProvider()
        self.app.config.update(CRM_HUBSPOT_TEST_ACCOUNT_ID="99", HUBSPOT_INBOUND_PROVIDER=self.provider)
        with closing(connect(self.database)) as db:
            admin = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id").fetchone()[0]
            SqlHubSpotStore(db).save_connection(0, "offline-fixture", dict(CATALOG, account_id="99"), admin, fixtures.NOW)
            with transaction(db):
                db.execute("UPDATE accounts SET domain='handoff.example' WHERE id=?", (self.account,))

    def test_admin_sync_now_roles_audit_and_sdr_banner_disable(self):
        admin = self.login("admin")
        page = admin.get("/suppression")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Sync now", page.data)
        self.assertIn(b"Never synced", page.data)

        for role in ("manager", "riya", "ae"):
            client = self.login(role)
            client.get("/", follow_redirects=True)
            with client.session_transaction() as session:
                token = session["csrf"]
            self.assertEqual(client.post("/suppression/hubspot-sync", data={"csrf_token": token}).status_code, 403)

        form = self.fields(page, "/suppression/hubspot-sync")
        sync_resp = admin.post("/suppression/hubspot-sync", data=form)
        self.assertEqual(sync_resp.status_code, 303)
        refreshed = admin.get("/suppression").get_data(as_text=True)
        self.assertIn("2026-12-01 09:00:00 UTC", refreshed)
        self.assertIn("customer.example", refreshed)
        self.assertIn("HubSpot", refreshed)
        self.assertIn("Synced HubSpot suppression",
                      admin.get("/audit-log").get_data(as_text=True))

        acct_page = self.rep.get(self.account_url).get_data(as_text=True)
        self.assertIn("Customer / open deal in HubSpot - do not contact", acct_page)
        self.assertNotIn("data-activity-open", acct_page)
        self.assertNotIn("Add contact", acct_page)
        self.assertNotIn("Queue AE handoff", acct_page)
        self.assertNotIn("Add follow-up", acct_page)
        with self.rep.session_transaction() as session:
            rep_csrf = session["csrf"]
        self.assertEqual(self.rep.post(self.account_url + "/activities", data={
            "csrf_token": rep_csrf, "revision": 1, "channel": "call", "outcome": "no_answer",
            "person_id": self.manual, "action_key": "hubspot-suppressed",
        }).status_code, 403)

        self.provider.open_deals = []
        form = self.fields(admin.get("/suppression"), "/suppression/hubspot-sync")
        self.assertEqual(admin.post("/suppression/hubspot-sync", data=form).status_code, 303)
        unblocked = self.rep.get(self.account_url).get_data(as_text=True)
        self.assertNotIn("Customer / open deal in HubSpot - do not contact", unblocked)
        self.assertIn("data-activity-open", unblocked)


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresSyncUiTest(PostgresDatabase, SyncUiTest):
    pass
