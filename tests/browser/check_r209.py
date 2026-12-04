"""Signed-in R2-09 screen check. Run explicitly with Playwright and installed Edge."""

import logging
import math
from pathlib import Path
from threading import Thread
import unittest

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import test_r209_daily_quota as quota
from workflow_store import DEMO_PASSWORD


VIEWPORTS = {"desktop": 1440, "tablet": 768, "phone": 320, "zoom-layout": 640}
PROOF = Path(__file__).resolve().parents[2] / "instance" / "r209-visual"


class QuotaScreenTest(unittest.TestCase):
    def setUp(self):
        case = quota.DailyQuotaTest("test_admin_edits_from_team_and_nonadmins_are_denied")
        self.addCleanup(case.doCleanups)
        case.setUp()
        route, _ = case.seed_enrichment()
        self.account_url = route.removesuffix("/enrich")
        self.enrich_url = route
        case.app.config.update(APOLLO_WEB_ENABLED=False, SOURCE_CONNECTORS={})
        self.server = make_server("127.0.0.1", 0, case.app, threaded=True)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        self.browser = driver.chromium.launch(channel="msedge", headless=True)
        self.addCleanup(self.browser.close)
        PROOF.mkdir(parents=True, exist_ok=True)

    def session(self, user):
        context = self.browser.new_context(base_url=self.url)
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto("/login")
        form = page.locator('form[action="/login"]')
        form.locator('[name="email"]').fill(f"{user}@example.test")
        form.locator('[name="password"]').fill(DEMO_PASSWORD)
        form.locator('[type="submit"]').click()
        expect(form).to_have_count(0)
        return page

    def fits(self, page, locator, owner):
        locator.scroll_into_view_if_needed()
        expect(locator).to_be_in_viewport()
        observed = locator.evaluate("""(target, selector) => {
            const rect = target.getBoundingClientRect();
            const parent = target.closest(selector).getBoundingClientRect();
            return {x: rect.left, right: rect.right, width: rect.width,
                leftLimit: Math.max(0, parent.left),
                rightLimit: Math.min(document.documentElement.clientWidth, parent.right),
                unclipped: target.scrollWidth <= target.clientWidth + 1,
                hit: target.contains(document.elementFromPoint(rect.left + rect.width/2,
                    rect.top + rect.height/2))};
        }""", owner)
        self.assertGreaterEqual(observed["x"], observed["leftLimit"] - 1, observed)
        self.assertLessEqual(observed["right"], observed["rightLimit"] + 1, observed)
        self.assertTrue(observed["unclipped"] and observed["hit"], observed)
        return math.floor(observed["width"])

    def test_team_responsive_controls(self):
        admin = self.session("admin")
        admin.get_by_role("link", name="Team", exact=True).click()
        quota_input = admin.get_by_role("spinbutton", name="Daily unlock quota for Riya Rao")
        row = admin.get_by_role("listitem").filter(has=quota_input)
        save = row.get_by_role("button", name="Save quota")
        expect(quota_input).to_have_value("25")
        for name, width in VIEWPORTS.items():
            admin.set_viewport_size({"width": width, "height": 900})
            with self.subTest(role="admin", viewport=name):
                self.fits(admin, row.get_by_text("Riya Rao", exact=True), "li")
                self.fits(admin, row.get_by_label("Role for Riya Rao"), "li")
                self.fits(admin, row.get_by_role("button", name="Save role"), "li")
                self.fits(admin, quota_input.locator(".."), "li")
                field_width = self.fits(admin, quota_input, "li")
                button_width = self.fits(admin, save, "li")
                print(name, "quota input / save widths", field_width, button_width)
                row.screenshot(path=PROOF / f"team-{name}.png")
                lines = save.evaluate("""button => {
                    const range = document.createRange();
                    range.selectNodeContents(button);
                    return range.getClientRects().length;
                }""")
                self.assertEqual(lines, 1, f"Save quota wraps at {width}px")

    def test_team_edit_header_and_denials(self):
        admin = self.session("admin")
        admin.get_by_role("link", name="Team", exact=True).click()
        quota_input = admin.get_by_role("spinbutton", name="Daily unlock quota for Riya Rao")
        quota_input.fill("0")
        admin.get_by_role("listitem").filter(has=quota_input).get_by_role("button", name="Save quota").click()
        expect(admin.get_by_text("Daily unlock quota updated.")).to_be_visible()
        admin.reload()
        expect(quota_input).to_have_value("0")
        for page in (admin, self.session("manager"), self.session("ae")):
            expect(page.locator("#daily-quota-remaining")).to_have_count(0)

        riya = self.session("riya")
        badge = riya.locator(".credit-badge").filter(has=riya.locator("#daily-quota-remaining"))
        reset = "2026-11-21 00:00 (Asia/Kolkata)"
        for page_name, href in (("Today", "/today"), ("My Accounts", "/my-accounts")):
            riya.get_by_role("link", name=page_name, exact=True).first.click()
            self.assertTrue(riya.url.endswith(href), riya.url)
            expect(badge).to_contain_text(f"0 remaining. Resets {reset}")
            for name, width in VIEWPORTS.items():
                riya.set_viewport_size({"width": width, "height": 900})
                with self.subTest(role="sdr", page=href, viewport=name):
                    print(name, href, "quota badge width", self.fits(riya, badge, "header, .workspace-credit-header"))
                    riya.screenshot(path=PROOF / f"{href[1:]}-{name}.png")
        riya.goto(self.account_url)
        contact = riya.get_by_role("region", name="Contacts", exact=True).get_by_role("listitem").filter(
            has=riya.get_by_role("link", name="Fixture lead 0", exact=True))
        expect(contact).to_contain_text(f"0 credits remaining. Resets at {reset}.")
        expect(contact.get_by_role("button")).to_have_count(0)
        with riya.expect_response(lambda r: r.url == self.url + self.enrich_url and r.request.method == "POST") as response:
            riya.get_by_role("button", name="Queue contact search", exact=True).click()
        self.assertEqual(response.value.status, 409)
        details = riya.locator('section[aria-label="Details"] p').first
        expect(details).to_contain_text("0 credits remaining")
        expect(details).to_contain_text(reset)
        riya.set_viewport_size({"width": 320, "height": 900})
        self.fits(riya, details, "section")
        riya.screenshot(path=PROOF / "denial-Queue.png")


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main(verbosity=2)
