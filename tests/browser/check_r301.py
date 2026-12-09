"""Signed-in R3-01 public UI checks using Edge and an offline HubSpot test catalog."""

import logging
import os
import unittest
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import test_r301_hubspot_web as web_tests
from hubspot_provider import HubSpotProvider
from test_r301_provider import KEY, NAMES, PROPERTIES, OfflineHubSpot
from workflow_store import DEMO_PASSWORD


class HubSpotBrowserTest(unittest.TestCase):
    def setUp(self):
        self.fixture = web_tests.HubSpotWebTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        server = make_server("127.0.0.1", 0, self.fixture.app, threaded=True)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.base_url = f"http://127.0.0.1:{server.server_port}"
        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        self.browser = playwright.chromium.launch(channel="msedge", headless=True)
        self.addCleanup(self.browser.close)

    def login(self, actor, width=1440):
        ctx = self.browser.new_context(base_url=self.base_url, viewport={"width": width, "height": 880})
        self.addCleanup(ctx.close)
        page = ctx.new_page()
        page.goto("/login")
        form = page.locator('form[action="/login"]')
        form.locator('[name=email]').fill(self.fixture.users[actor]["email"])
        form.locator('[name=password]').fill(DEMO_PASSWORD)
        form.get_by_role("button").click()
        expect(form).to_have_count(0)
        return page

    def test_admin_configures_deal_and_neha_then_retries_property_check(self):
        page = self.login("admin")
        page.get_by_role("link", name="HubSpot settings", exact=True).click()
        expect(page.get_by_role("heading", name="HubSpot settings", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Create missing properties")).to_have_count(0)
        key = page.get_by_label("Service Key", exact=True)
        expect(key).to_have_attribute("type", "password")
        key.fill(web_tests.FIXTURE_KEY)
        page.get_by_role("button", name="Test connection").click()
        expect(page.get_by_text("Verified HubSpot account", exact=False)).to_contain_text(web_tests.ACCOUNT)
        expect(key).to_have_value("")
        self.assertNotIn(web_tests.FIXTURE_KEY, page.content())
        self.fixture.provider.ensure_properties.assert_not_called()

        pipeline = page.get_by_label("Pipeline", exact=True)
        stage = page.get_by_label("Initial deal stage")
        template = page.get_by_label("Deal name template")
        expect(template).to_have_value("{account} - Outbound - {type}")
        pipeline.select_option(label="Enterprise")
        expect(stage.locator("option")).to_have_text(["Select a stage", "Discovery"])
        stage.select_option(label="Discovery")
        pipeline.select_option(label="Sales Pipeline")
        expect(stage.locator("option")).to_have_text(["Select a stage", "Appointment Scheduled"])
        expect(stage).to_have_value("")
        stage.select_option(label="Appointment Scheduled")
        template.fill("{account} / {type}")
        page.get_by_role("button", name="Save deal settings").click()

        mapping = page.get_by_role("form", name="Owner mapping for Neha Shah")
        mapping.get_by_label("HubSpot owner").select_option("106438801")
        mapping.get_by_label("Region").fill("India")
        mapping.get_by_role("button", name="Save AE mapping").click()
        page.reload()
        expect(pipeline).to_have_value("default")
        expect(stage).to_have_value("appointmentscheduled")
        expect(template).to_have_value("{account} / {type}")
        expect(mapping.get_by_label("HubSpot owner")).to_have_value("106438801")
        expect(mapping.get_by_label("Region")).to_have_value("India")
        self.fixture.provider.ensure_properties.assert_not_called()

        page.set_viewport_size({"width": 320, "height": 760})
        page.reload()
        button = page.get_by_role("button", name="Create missing properties")
        button.focus()
        button.press("Enter")
        expect(page.get_by_text("Outbound properties checked. 12 created. 0 already present.")).to_be_visible()
        button.click()
        page.reload()
        expect(page.get_by_text("The last check created 0 and found 12 already present.")).to_be_visible()
        self.assertEqual(self.fixture.provider.ensure_properties.call_count, 2)
        for width in (320, 1440):
            page.set_viewport_size({"width": width, "height": 900})
            for element in (key, pipeline, stage, mapping.get_by_label("Region"), button):
                expect(element).to_be_visible()
                self.assertTrue(element.evaluate("el => el.getBoundingClientRect().right <= innerWidth + 1"))
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
            if artifacts := os.environ.get("CRM_BROWSER_EVIDENCE_DIR"):
                output = Path(artifacts)
                output.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=output / f"hubspot-settings-{width}.png", full_page=True)

    def test_recovery_and_non_admin_role_visibility(self):
        page = self.login("admin", 390)
        page.get_by_role("link", name="HubSpot settings", exact=True).click()
        self.fixture.provider.catalog.side_effect = ValueError("HubSpot rejected the Service Key.")
        key = page.get_by_label("Service Key", exact=True)
        key.fill("rejected-offline-key")
        page.get_by_role("button", name="Test connection").click()
        expect(page.get_by_role("alert")).to_have_text("HubSpot rejected the Service Key.")
        expect(key).to_have_value("")
        self.assertNotIn("rejected-offline-key", page.content())
        self.fixture.provider.catalog.side_effect = None
        key.fill(web_tests.FIXTURE_KEY)
        page.get_by_role("button", name="Test connection").click()
        expect(page.get_by_role("button", name="Save deal settings")).to_be_visible()
        for role in ("manager", "riya", "ae"):
            with self.subTest(role=role):
                other = self.login(role)
                expect(other.get_by_role("link", name="HubSpot settings")).to_have_count(0)
                self.assertEqual(other.goto(web_tests.PAGE).status, 403)
                expect(other.get_by_label("Service Key", exact=True)).to_have_count(0)

    def test_rejected_property_write_shows_cause_then_retries_only_missing_properties(self):
        remote = OfflineHubSpot()
        self.fixture.app.config["HUBSPOT_PROVIDER"] = HubSpotProvider(remote)
        remote.intercept = lambda method, path, data: (
            (400, {"message": KEY}) if method == "POST" and path == PROPERTIES + "0-3" else None)
        page = self.login("admin")
        page.get_by_role("link", name="HubSpot settings", exact=True).click()
        key = page.get_by_label("Service Key", exact=True)
        key.fill(KEY)
        page.get_by_role("button", name="Test connection").click()
        provision = page.get_by_role("button", name="Create missing properties")
        provision.click()
        alert = page.get_by_role("alert")
        expect(alert).to_contain_text("HubSpot rejected the request")
        expect(alert).to_contain_text("deal property outbound_source")
        expect(key).to_have_value("")
        self.assertNotIn(KEY, page.content())
        self.assertEqual(set(remote.fields["0-2"]), NAMES)
        self.assertFalse(remote.fields["0-3"])

        remote.intercept = lambda *args: None
        remote.requests.clear()
        provision.click()
        expect(page.get_by_text("Outbound properties checked. 6 created. 6 already present.")).to_be_visible()
        self.assertEqual([path for method, path in remote.requests if method == "POST"],
                         [PROPERTIES + "0-3"] * 6)
        remote.requests.clear()
        provision.click()
        expect(page.get_by_text("Outbound properties checked. 0 created. 12 already present.")).to_be_visible()
        self.assertTrue(all(method == "GET" for method, _ in remote.requests))


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main(verbosity=2)
