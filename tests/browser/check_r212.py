"""Signed-in Admin audit filters and keyboard checks on disposable CRM data."""

import logging
import unittest
from contextlib import closing
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from crm_store import connect
import test_r212_audit_log_ui as audit_tests
from workflow_store import DEMO_PASSWORD, transaction


class AuditScreensTest(unittest.TestCase):
    def setUp(self):
        fixture = audit_tests.AuditLogUiTest("test_r2123_admin_navigation_and_server_role_boundary")
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.users = fixture.users
        with closing(connect(fixture.database)) as db, transaction(db):
            db.execute("UPDATE users SET timezone = 'Asia/Kolkata' WHERE id = ?", (self.users["admin"]["id"],))
            fixture.add_row(db, 801, "demo-deleted", "2026-12-02T08:00:00.000000+00:00",
                            before={"deleted_at": None}, after={"deleted_at": "2026-12-02T08:00:00Z"})
            fixture.add_row(db, 802, "manager-deleted", "2026-12-02T08:15:00.000000+00:00", actor="manager")
            fixture.add_row(db, 803, "previous-day", "2026-12-01T08:00:00.000000+00:00")
            fixture.add_row(db, 804, "source-policy", "2026-12-02T08:00:00.000000+00:00",
                            action="source_policy_changed", after={"types": ["Association" * 15]})
        self.server = make_server("127.0.0.1", 0, fixture.app, threaded=True)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        self.browser = playwright.chromium.launch(channel="msedge", headless=True)
        self.addCleanup(self.browser.close)

    def sign_in(self, actor):
        context = self.browser.new_context(base_url=self.url, viewport={"width": 1440, "height": 900})
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto("/login")
        form = page.locator('form[action="/login"]')
        form.locator('[name="email"]').fill(self.users[actor]["email"])
        form.locator('[name="password"]').fill(DEMO_PASSWORD)
        form.locator('[type="submit"]').click()
        expect(form).to_have_count(0)
        return page

    def test_filters_snapshot_and_role_boundary(self):
        page = self.sign_in("admin")
        page.get_by_role("link", name="Assignments", exact=True).click()
        with page.expect_download() as download:
            page.get_by_role("button", name="Export accounts (CSV)", exact=True).click()
        self.assertTrue(download.value.suggested_filename.endswith(".csv"))
        page.get_by_role("link", name="Audit log", exact=True).click()
        page.get_by_role("combobox", name="Action", exact=True).select_option("account_csv_export")
        page.get_by_role("button", name="Apply").click()
        export = page.locator("main .workflow-row")
        expect(export).to_have_count(1)
        export.locator("summary").click()
        expect(export.locator("pre")).to_contain_text('"scope": "all"')
        for width in (1440, 320):
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": 800})
                page.goto("/audit-log")
                user = page.get_by_role("combobox", name="User", exact=True)
                action = page.get_by_role("combobox", name="Action", exact=True)
                user.select_option(str(self.users["admin"]["id"]))
                action.select_option("account_deleted")
                page.get_by_label("From", exact=True).fill("2026-12-02")
                page.get_by_label("Through", exact=True).fill("2026-12-02")
                page.get_by_role("button", name="Apply").click()
                rows = page.locator("main .workflow-row")
                expect(rows).to_have_count(1)
                expect(rows).to_contain_text("demo-deleted")
                expect(rows.locator("time")).to_have_text("2026-12-02 13:30:00+05:30")
                page.reload()
                expect(user).to_have_value(str(self.users["admin"]["id"]))
                expect(action).to_have_value("account_deleted")
                expect(rows).to_have_count(1)
                summary = rows.locator("summary")
                summary.focus()
                summary.press("Enter")
                expect(rows.locator("pre")).to_have_count(2)
                expect(rows.locator("pre").first).to_be_visible()
                summary.press("Enter")
                expect(rows.locator("pre").first).to_be_hidden()
                action.select_option("source_policy_changed")
                page.get_by_role("button", name="Apply").click()
                rows.locator("summary").click()
                snapshot = rows.locator("pre")
                expect(snapshot).to_be_visible()
                self.assertTrue(snapshot.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))

        for actor in ("manager", "riya", "ae"):
            with self.subTest(actor=actor):
                restricted = self.sign_in(actor)
                expect(restricted.get_by_role("link", name="Audit log", exact=True)).to_have_count(0)
                self.assertEqual(restricted.goto("/audit-log?action=account_deleted").status, 403)
                expect(restricted.get_by_text("demo-deleted")).to_have_count(0)


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main(verbosity=2)
