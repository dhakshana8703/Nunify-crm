"""Signed-in assignment checks on a disposable local database."""

import logging
from contextlib import closing
from threading import Thread
import unittest

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from crm_store import connect
import test_bulk_assignment as bulk
from workflow_store import DEMO_PASSWORD, timestamp


class AssignmentScreensTest(unittest.TestCase):
    def setUp(self):
        case = bulk.BulkAssignmentTest("test_r211_first_load_is_the_qualified_unassigned_pool")
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.case = case
        with closing(connect(case.database)) as db, db:
            db.execute("INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')", (case.directory,))
            db.execute("UPDATE accounts SET region = 'Europe' WHERE id = ?", (case.directory,))
            db.execute("INSERT INTO account_work(account_id, stage) VALUES (?, 'qualified')", (case.both,))
            db.execute("UPDATE accounts SET region = 'Europe' WHERE id = ?", (case.both,))
            db.execute(
                "INSERT INTO qualifications(account_id, score, signals, observed_at) VALUES (?, 80, '[]', '2026-11-20')",
                (case.both,),
            )
            db.execute(
                "INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'qualified')",
                (case.cvent, case.users["riya@example.test"]),
            )
            db.execute(
                "INSERT INTO qualifications(account_id, score, signals, observed_at) VALUES (?, 75, '[]', '2026-11-20')",
                (case.cvent,),
            )
            riya = case.users["riya@example.test"]
            db.executemany(
                "INSERT INTO tasks(account_id, owner_id, title, due_on, status) VALUES (?, ?, ?, '2026-11-20', ?)",
                [(case.cvent, riya, "Call again", "open"), (case.cvent, riya, "First call", "done")],
            )
            db.execute("""
                INSERT INTO activities(account_id, actor_id, channel, outcome, direction, occurred_at)
                VALUES (?, ?, 'call', 'no_answer', 'outbound', ?)
            """, (case.cvent, riya, timestamp(case.app.config["CRM_CLOCK"]())))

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

    def sign_in(self, user, *, viewport=None):
        context = self.browser.new_context(base_url=self.url, viewport=viewport)
        self.addCleanup(context.close)
        page = context.new_page()
        page.goto("/login")
        form = page.locator('form[action="/login"]')
        form.locator('[name="email"]').fill(f"{user}@example.test")
        form.locator('[name="password"]').fill(DEMO_PASSWORD)
        form.locator('[type="submit"]').click()
        expect(form).to_have_count(0)
        return page

    def test_manager_default_reassignment_roles_preview_and_responsive_layout(self):
        manager = self.sign_in("manager", viewport={"width": 1440, "height": 900})
        manager.goto("/assignment")
        expect(manager.get_by_role("heading", name="Qualified account pool")).to_be_visible()
        owner_status = manager.get_by_role("combobox", name="Owner status")
        expect(owner_status).to_have_value("qualified_unassigned")
        results = manager.locator("#assignment-results")
        expect(results.get_by_role("link", name="Alpine Society")).to_be_visible()
        expect(results.get_by_role("link", name="Boreal Institute")).to_be_visible()
        expect(results.get_by_role("link", name="Coastal Events")).to_have_count(0)
        expect(results.get_by_role("link", name="Extra Organization 00")).to_have_count(0)
        riya_workload = manager.locator(".workload-grid > div").filter(
            has=manager.get_by_role("heading", name="Riya Rao"),
        )
        for label in ("Owned", "Open tasks", "Outbound touches - 7 days"):
            expect(riya_workload.get_by_text(label, exact=True).locator("+ dd")).to_have_text("1")

        pool = manager.locator(".assignment-pool")
        desktop = manager.evaluate(
            """() => {
                const pool = document.querySelector('.assignment-pool').getBoundingClientRect();
                const work = document.querySelector('.assignment-workload').getBoundingClientRect();
                return {poolLeft: pool.left, poolRight: pool.right, workLeft: work.left, workRight: work.right};
            }"""
        )
        self.assertLess(desktop["poolLeft"], desktop["workLeft"], desktop)
        self.assertLessEqual(desktop["poolRight"], desktop["workLeft"] + 2, desktop)

        manager.set_viewport_size({"width": 320, "height": 720})
        pool.scroll_into_view_if_needed()
        narrow = manager.evaluate(
            """() => {
                const pool = document.querySelector('.assignment-pool').getBoundingClientRect();
                const work = document.querySelector('.assignment-workload').getBoundingClientRect();
                return {poolTop: pool.top + scrollY, workTop: work.top + scrollY,
                        poolLeft: pool.left, poolRight: pool.right,
                        viewport: document.documentElement.clientWidth,
                        bodyOverflow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1};
            }"""
        )
        self.assertLess(narrow["poolTop"], narrow["workTop"], narrow)
        self.assertGreaterEqual(narrow["poolLeft"], 0, narrow)
        self.assertLessEqual(narrow["poolRight"], narrow["viewport"] + 1, narrow)
        self.assertFalse(narrow["bodyOverflow"], narrow)

        manager.set_viewport_size({"width": 1440, "height": 900})
        owner_status.select_option("assigned")
        expect(results.get_by_role("link", name="Coastal Events")).to_be_visible()
        expect(manager.get_by_role("heading", name="Account owner review")).to_be_visible()
        manager.get_by_role("button", name="Apply", exact=True).click()
        expect(manager.get_by_role("link", name="Coastal Events")).to_be_visible()
        expect(manager.get_by_role("button", name="Transfer")).to_be_visible()

        manager.goto("/assignment")
        manager.get_by_role("checkbox", name="Select Alpine Society").check()
        manager.get_by_role("checkbox", name="Select Boreal Institute").check()
        manager.get_by_text("Distribute across SDRs").click()
        reps = manager.locator('input[name="rep_id"]')
        self.assertGreaterEqual(reps.count(), 2)
        reps.nth(0).check()
        reps.nth(1).check()
        manager.get_by_role("spinbutton", name="Max accounts per SDR").fill("5")
        manager.get_by_role("button", name="Preview allocation").click()
        expect(manager.get_by_role("heading", name="Preview round-robin allocation")).to_be_visible()
        expect(manager.get_by_role("heading", name="Proposed assignments")).to_be_visible()
        expect(manager.get_by_text("Alpine Society", exact=True)).to_be_visible()
        expect(manager.get_by_text("Boreal Institute", exact=True)).to_be_visible()
        manager.get_by_role("button", name="Confirm allocation").click()
        expect(manager.get_by_text("Distributed 2 accounts across SDRs.")).to_be_visible()

        admin = self.sign_in("admin")
        admin.goto("/assignment?filter=assigned")
        expect(admin.get_by_role("heading", name="Account owner review")).to_be_visible()
        expect(admin.get_by_role("heading", name="Rep workload")).to_be_visible()

        sdr = self.sign_in("riya")
        response = sdr.goto("/assignment")
        self.assertEqual(response.status, 403)


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main(verbosity=2)
