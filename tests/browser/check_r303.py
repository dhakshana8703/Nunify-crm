"""Drive real signed-in Edge screens using synthetic CRM users and an offline HubSpot provider."""

import logging
import re
import unittest
from contextlib import closing

from playwright.sync_api import expect

import check_r302
from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_store import connect
from hubspot_store import SqlHubSpotStore
from test_r301_storage import CATALOG, NOW
from test_r302_delivery_core import Provider
from workflow_store import transaction


class RoutingProvider(Provider):
    def __init__(self):
        super().__init__()
        self.owner_updates = []

    def set_deal_owner(self, deal_id, company_id, owner_id):
        companies = [row[3] for row in self.writes if row[0] == "companies"]
        deals = [row[3] for row in self.writes if row[0] == "deals"]
        if company_id not in companies or deal_id not in deals:
            raise AssertionError("Attempt to reroute an unknown synthetic deal or company")
        self.owner_updates.append((deal_id, owner_id))


class AERoutingBrowserTest(unittest.TestCase):
    sign_in = check_r302.HubSpotHandoffBrowserTest.sign_in
    capture = check_r302.HubSpotHandoffBrowserTest.capture

    def setUp(self):
        check_r302.HubSpotHandoffBrowserTest.setUp(self)
        self.remote = RoutingProvider()
        self.case.app.config["HUBSPOT_DELIVERY_PROVIDER"] = self.remote
        with closing(connect(self.case.database)) as db, transaction(db):
            self.original_name = db.execute("SELECT name FROM users WHERE id=?", (self.case.ae,)).fetchone()[0]
            self.second = db.execute("SELECT id FROM users WHERE email='jordan@example.test'").fetchone()[0]
            db.execute("UPDATE users SET role='ae' WHERE id=?", (self.second,))
        with closing(connect(self.case.database)) as db:
            admin = db.execute("SELECT id FROM users WHERE active=1 AND role='admin' ORDER BY id").fetchone()[0]
            store = SqlHubSpotStore(db)
            catalog = dict(CATALOG, account_id="99", owners=[
                {"id": "889", "label": "First owner"}, {"id": "890", "label": "Second owner"}])
            store.save_connection(store.public_state()["revision"], "offline-fixture", catalog, admin, NOW)
            store.save_settings(store.public_state()["revision"], "sales", "scheduled",
                                "{account} - Outbound - {type}",
                                {self.case.ae: ("889", "India"), self.second: ("890", "US")}, admin, NOW)

    def submit(self, rep, person, suggestion=None):
        rep.goto(f"{self.case.account_url}/contacts/{person}")
        rep.get_by_role("link", name="Mark Positive").click()
        dialog = rep.get_by_role("dialog", name="Mark Positive")
        suggested = dialog.get_by_role("combobox", name="Receiving AE", exact=True)
        expect(suggested).to_have_value("")
        self.assertFalse(suggested.evaluate("field => field.required"))
        if suggestion is not None:
            suggested.select_option(str(suggestion))
        dialog.get_by_role("combobox", name="Outcome", exact=True).select_option("demo_requested")
        dialog.get_by_label("Conversation context").fill("The synthetic buyer requested a registration product demo.")
        dialog.get_by_label("Promised next step").fill("Schedule the synthetic product review.")
        dialog.get_by_role("button", name="Queue AE handoff").click()
        expect(rep.get_by_role("heading", name="Handoff details")).to_be_visible()
        return rep.locator('dt:text-is("Receiving AE") + dd').inner_text()

    def test_automatic_region_rotation_and_explicit_suggestion(self):
        self.case.app.config["CRM_HUBSPOT_TEST_ACCOUNT_ID"] = ""
        with closing(connect(self.case.database)) as db, transaction(db):
            db.execute("UPDATE accounts SET region='India' WHERE id=?", (self.case.account,))
            db.execute("UPDATE hubspot_ae_mappings SET region='India' WHERE user_id=?", (self.second,))
            next_person = self.case.add_person(db, "Second Contact", "second@example.test", "manual")
            third_person = self.case.add_person(db, "Third Contact", "third@example.test", "manual")
        rep = self.sign_in("riya")
        first = self.submit(rep, self.case.manual)
        explicit = self.submit(rep, next_person, self.second)
        third = self.submit(rep, third_person)
        self.assertCountEqual((first, third), (self.original_name, "Jordan Lee"))
        self.assertEqual(explicit, "Jordan Lee")

    def test_default_selection_follows_handoff_through_manager_reroutes(self):
        admin = self.sign_in("admin")
        admin.goto("/admin/hubspot")
        default = admin.get_by_role("combobox", name="Default AE", exact=True)
        expect(default).to_be_visible(timeout=2000)
        default.select_option(str(self.case.ae))
        admin.get_by_role("button", name="Save default AE", exact=True).click()
        admin.reload()
        expect(default).to_have_value(str(self.case.ae))

        # Force a definite, offline rejection before any remote company or deal is created.
        self.remote.fail_for = "companies"
        self.remote.error = SafeHubSpotFailure("rate_limit")
        rep = self.sign_in("riya")
        self.assertEqual(self.submit(rep, self.case.manual), self.original_name)
        receiving = 'dt:text-is("Receiving AE") + dd'
        expect(rep.locator(receiving)).to_have_text(self.original_name)
        expect(rep.get_by_text("HubSpot status Failed", exact=False)).to_be_visible()
        expect(rep.get_by_role("button", name="Reroute handoff")).to_have_count(0)
        detail = rep.url
        self.assertEqual(self.remote.writes, [])

        first_ae = self.sign_in("ae")
        first_ae.goto(detail)
        expect(first_ae.locator(receiving)).to_have_text(self.original_name)
        expect(first_ae.get_by_role("button", name="Reroute handoff")).to_have_count(0)
        manager = self.sign_in("manager")
        manager.goto(detail)
        new_ae = manager.get_by_role("combobox", name="New receiving AE")
        reroute = manager.get_by_role("button", name="Reroute handoff")
        new_ae.select_option(str(self.second))
        reroute.click()
        manager.reload()
        expect(manager.locator(receiving)).to_have_text("Jordan Lee")
        self.assertEqual(first_ae.goto(detail).status, 403)
        second_ae = self.sign_in("jordan")
        second_ae.goto(detail)
        expect(second_ae.locator(receiving)).to_have_text("Jordan Lee")
        self.assertEqual(self.remote.writes, [])
        self.assertEqual(self.remote.owner_updates, [])

        self.remote.fail_for = None
        admin.goto(detail)
        admin.get_by_role("button", name="Retry push").click()
        expect(admin.get_by_text("HubSpot status Pushed", exact=False)).to_be_visible()
        deal, = [row for row in self.remote.writes if row[0] == "deals"]
        self.assertEqual(deal[1]["hubspot_owner_id"], "890")

        manager.reload()
        new_ae.select_option(str(self.case.ae))
        reroute.click()
        manager.reload()
        expect(manager.locator(receiving)).to_have_text(self.original_name)
        expect(manager.get_by_text("HubSpot status Pushed", exact=False)).to_contain_text("Deal ID " + deal[3])
        self.assertIn((deal[3], "889"), self.remote.owner_updates)
        self.assertEqual(sum(row[0] == "deals" for row in self.remote.writes), 1)
        self.assertEqual(second_ae.goto(detail).status, 403)
        self.assertEqual(first_ae.goto(detail).status, 200)
        self.capture(manager, "r303-manager-rerouted.png")
        admin.goto("/audit-log")
        expect(admin.get_by_text(f"Set HubSpot default AE to {self.original_name}.")).to_be_visible()
        expect(admin.get_by_text(f"Marked positive and created a handoff for {self.original_name} (default AE).")).to_be_visible()
        expect(admin.get_by_text(f"Rerouted handoff from {self.original_name} to Jordan Lee.")).to_be_visible()
        expect(admin.get_by_text(f"Rerouted handoff from Jordan Lee to {self.original_name}.")).to_be_visible()
        self.capture(admin, "r303-audit.png")


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main(verbosity=2)
