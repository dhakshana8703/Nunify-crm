"""Drive signed-in Edge screens for R3-04 HubSpot inbound suppression sync."""

from contextlib import closing, contextmanager
import logging
import unittest

import check_r302
from crm_store import connect
from hubspot_store import SqlHubSpotStore
from test_r301_storage import CATALOG, NOW
from workflow_store import save_suppression_rule, transaction


class BrowserInboundProvider:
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


class HubSpotSuppressionSyncBrowserTest(unittest.TestCase):
    sign_in = check_r302.HubSpotHandoffBrowserTest.sign_in
    capture = check_r302.HubSpotHandoffBrowserTest.capture

    def setUp(self):
        check_r302.HubSpotHandoffBrowserTest.setUp(self)
        self.inbound = BrowserInboundProvider()
        self.case.app.config["HUBSPOT_INBOUND_PROVIDER"] = self.inbound
        with closing(connect(self.case.database)) as db:
            admin = db.execute("SELECT id FROM users WHERE active=1 AND role='admin' ORDER BY id").fetchone()[0]
            with transaction(db):
                db.execute("UPDATE accounts SET domain='handoff.example' WHERE id=?", (self.case.account,))
                save_suppression_rule(db, "domain", "manual.example", "manual", admin, NOW, source="manual")

    def test_admin_sync_now_blocks_sdr_account_and_removal_restores_outreach(self):
        from playwright.sync_api import expect

        admin = self.sign_in("admin")
        admin.goto("/suppression")
        expect(admin.get_by_text("Never synced")).to_be_visible()
        admin.get_by_role("button", name="Sync now").click()
        expect(admin.get_by_text("2 added, 0 updated, 0 removed", exact=True)).to_be_visible()
        expect(admin.get_by_text("handoff.example")).to_be_visible()
        expect(admin.get_by_text("manual.example")).to_be_visible()
        self.capture(admin, "r304-admin-suppression.png")

        rep = self.sign_in("riya")
        rep.goto(self.case.account_url)
        expect(rep.get_by_text("Customer / open deal in HubSpot - do not contact")).to_be_visible()
        expect(rep.get_by_role("link", name="Log activity")).to_have_count(0)
        expect(rep.get_by_role("button", name="Add contact")).to_have_count(0)
        expect(rep.get_by_role("button", name="Queue AE handoff")).to_have_count(0)
        self.capture(rep, "r304-sdr-blocked.png")

        self.inbound.open_deals = []
        admin.goto("/suppression")
        admin.get_by_role("button", name="Sync now").click()
        expect(admin.get_by_text("0 added, 0 updated, 1 removed", exact=True)).to_be_visible()
        expect(admin.get_by_text("manual.example")).to_be_visible()

        rep.reload()
        expect(rep.get_by_text("Customer / open deal in HubSpot - do not contact")).to_have_count(0)
        expect(rep.get_by_role("link", name="Log activity")).to_be_visible()

        admin.goto("/audit-log")
        expect(admin.get_by_text("Synced HubSpot suppression (2 added, 0 updated, 0 removed).")).to_be_visible()


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main(verbosity=2)
