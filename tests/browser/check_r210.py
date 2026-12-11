"""Signed-in R2-10 screen checks on a disposable CRM with simulated mail delivery."""

import logging
import os
from pathlib import Path
from threading import Thread
import unittest
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import test_r210_mark_positive as positive
from workflow_store import DEMO_PASSWORD


PROOF = Path(__file__).resolve().parents[2] / "instance" / "r210-visual"
SIZES = {"phone": (320, 640), "zoom-layout": (640, 600), "tablet": (768, 900), "desktop": (1440, 900)}
NOTIFICATION = "Positive handoffs awaiting HubSpot"


class PositiveScreensTest(unittest.TestCase):
    def setUp(self):
        case = positive.MarkPositiveTest("test_dialog_and_server_validation")
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.account = case.account_url
        self.person = str(case.manual)
        self.contact = f"{self.account}/contacts/{self.person}"
        self.ae = str(case.ae)
        case.app.config.update(APOLLO_WEB_ENABLED=False, SOURCE_CONNECTORS={})
        self.server = make_server("127.0.0.1", 0, case.app, threaded=True)
        self.addCleanup(self.server.server_close)
        server_thread = Thread(target=self.server.serve_forever, daemon=True)
        server_thread.start()
        self.addCleanup(server_thread.join)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        self.browser = driver.chromium.launch(channel="msedge", headless=True)
        self.addCleanup(self.browser.close)
        PROOF.mkdir(parents=True, exist_ok=True)

    def sign_in(self, username):
        browser_context = self.browser.new_context(base_url=self.url)
        self.addCleanup(browser_context.close)
        page = browser_context.new_page()
        page.goto("/login")
        form = page.locator('form[action="/login"]')
        form.locator('[name="email"]').fill(f"{username}@example.test")
        form.locator('[name="password"]').fill(DEMO_PASSWORD)
        form.locator('[type="submit"]').click()
        expect(form).to_have_count(0)
        return page

    def test_company_modal_keyboard_required_fields_and_layout(self):
        page = self.sign_in("riya")
        page.goto(self.account)
        # The summary element itself is the keyboard trigger.
        trigger = page.locator("summary", has_text="Mark Positive")
        trigger.focus()
        page.keyboard.press("Enter")
        dialog = page.get_by_role("dialog", name="Mark Positive")
        expect(dialog).to_be_visible()
        contact = dialog.get_by_role("combobox", name="Contact", exact=True)
        expect(contact).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(trigger).to_be_focused()
        trigger.click()
        outcome = dialog.get_by_role("combobox", name="Outcome", exact=True)
        meeting = dialog.get_by_label("Meeting time", exact=False)
        note = dialog.get_by_label("Conversation context", exact=False)
        ae = dialog.get_by_role("combobox", name="Receiving AE", exact=True)
        save = dialog.get_by_role("button", name="Queue AE handoff")
        for field in (contact, outcome, note):
            self.assertTrue(field.evaluate("el => el.required && !el.checkValidity()"))
        self.assertTrue(ae.evaluate("el => !el.required && el.checkValidity()"))
        self.assertCountEqual(outcome.locator("option").all_text_contents(),
                              ["Choose an outcome", "Meeting booked", "Demo requested", "Pricing requested"])
        for value, required in (("meeting_booked", True), ("demo_requested", False), ("pricing_requested", False)):
            outcome.select_option(value)
            self.assertEqual(meeting.evaluate("el => el.required"), required)
        outcome.select_option("meeting_booked")
        note.fill("x" * 29)
        self.assertTrue(note.evaluate("el => el.validity.tooShort"))
        note.fill("x" * 30)
        self.assertTrue(note.evaluate("el => el.checkValidity()"))
        with self.subTest(field="meeting timezone"):
            expect(meeting.locator("..")).to_contain_text("Asia/Kolkata", timeout=1200)
        for name, (width, height) in SIZES.items():
            with self.subTest(viewport=name):
                page.set_viewport_size({"width": width, "height": height})
                for field in (contact, outcome, ae, meeting, note, save):
                    field.scroll_into_view_if_needed()
                    expect(field).to_be_in_viewport()
                    fits = field.evaluate("""el => {
                        const box = el.getBoundingClientRect();
                        const dialog = el.closest("dialog").getBoundingClientRect();
                        return box.left >= dialog.left + 4 && box.right <= dialog.right - 4 &&
                            box.left >= 0 && box.right <= window.innerWidth + 1 &&
                            el.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2));
                    }""")
                    self.assertTrue(fits, f"{field} is clipped or obscured at {width}px")
                dialog.evaluate("el => el.scrollTo(0, 0)")
                dialog.screenshot(path=PROOF / f"modal-{name}.png")

    def test_promoted_ae_can_read_own_handoff_while_mail_is_pending(self):
        admin = self.sign_in("admin")
        admin.goto("/team")
        jordan = admin.get_by_role("listitem").filter(has_text="jordan@example.test")
        role = jordan.get_by_role("combobox", name="Role for Jordan Lee")
        expect(role).to_have_value("sdr")
        role.select_option("ae")
        jordan.get_by_role("button", name="Save role").click()
        expect(admin.get_by_text("Role updated.", exact=True)).to_be_visible()

        rep = self.sign_in("riya")
        rep.goto(self.contact)
        rep.get_by_role("link", name="Mark Positive").click()
        dialog = rep.get_by_role("dialog", name="Mark Positive")
        dialog.get_by_role("combobox", name="Outcome", exact=True).select_option("demo_requested")
        dialog.get_by_role("combobox", name="Receiving AE", exact=True).select_option(label="Jordan Lee")
        dialog.get_by_label("Conversation context").fill("The buyer requested a demo for the registration team.")
        next_step = "Prepare a registration demo for the buyer."
        dialog.get_by_label("Promised next step").fill(next_step)
        with patch("smtplib.SMTP") as smtp:
            dialog.get_by_role("button", name="Queue AE handoff").click()
            expect(rep.get_by_role("heading", name="Handoff details")).to_be_visible()
            detail = rep.url
            recipient = self.sign_in("jordan")
            expect(recipient).to_have_url(self.url + "/handoffs")
            row = recipient.get_by_role("row", name="R2-08 Handoff Test - Manual Contact", exact=False)
            expect(row.get_by_role("cell")).to_have_text(["Demo requested", "Jordan Lee", "Pending delivery", "Pending"])
            row.get_by_role("link").click()
            expect(recipient).to_have_url(detail)
            recipient.reload()
            expect(recipient.get_by_text(next_step, exact=True)).to_be_visible()
            other_ae = self.sign_in("ae")
            expect(other_ae.get_by_role("link", name="R2-08 Handoff Test - Manual Contact")).to_have_count(0)
            self.assertEqual(other_ae.goto(detail).status, 403)
            smtp.assert_not_called()

    def test_contact_handoff_persists_and_reaches_the_correct_people(self):
        rep = self.sign_in("riya")
        admin = self.sign_in("admin")
        manager = self.sign_in("manager")
        ae = self.sign_in("ae")
        for page in (admin, manager, ae, rep):
            expect(page.get_by_role("link", name=NOTIFICATION)).to_have_count(0)
        rep.bring_to_front()
        rep.goto(self.contact)
        rep.get_by_role("link", name="Mark Positive").click()
        dialog = rep.get_by_role("dialog", name="Mark Positive")
        expect(dialog.get_by_role("combobox", name="Contact", exact=True)).to_have_value(self.person)
        outcome = dialog.get_by_role("combobox", name="Outcome", exact=True)
        expect(outcome).to_be_focused()
        outcome.select_option("meeting_booked")
        dialog.get_by_role("combobox", name="Receiving AE", exact=True).select_option(self.ae)
        dialog.get_by_label("Meeting time", exact=False).fill("2026-12-03T14:30")
        dialog.get_by_label("Conversation context", exact=False).fill("The decision maker booked a demonstration of the event workflow.")
        dialog.get_by_label("Promised next step").fill("Send the internal meeting details to the AE.")
        mail = positive.MailSink()
        with patch.dict(os.environ, {"CRM_HANDOFF_EMAIL_ENABLED": "1", "CRM_HANDOFF_SMTP_HOST": "localhost",
                                     "CRM_HANDOFF_SMTP_FROM": "crm@example.test", "CRM_HANDOFF_SMTP_USERNAME": "",
                                     "CRM_HANDOFF_SMTP_PASSWORD": ""}), patch("smtplib.SMTP", return_value=mail):
            dialog.get_by_role("button", name="Queue AE handoff").click()
            expect(rep.get_by_role("heading", name="Handoff details")).to_be_visible()
        self.assertEqual(len(mail.messages), 1)
        detail = rep.url
        for page in (admin, manager):
            page.reload()
            notice = page.get_by_role("status").filter(has=page.get_by_role("link", name=NOTIFICATION))
            expect(notice.locator(".count-tag")).to_have_text("1")
            notice.get_by_role("link").click()
            table = page.get_by_role("table", name="AE handoff statuses")
            row = table.get_by_role("row", name="R2-08 Handoff Test - Manual Contact", exact=False)
            expect(row.get_by_role("cell")).to_have_text(["Meeting booked", "Alex AE", "Delivered", "Pending"])
            for heading in ("Local delivery", "HubSpot status"):
                expect(table.get_by_role("columnheader", name=heading)).to_be_visible()
        manager.set_viewport_size({"width": 320, "height": 640})
        last = row.get_by_role("cell").last
        last.scroll_into_view_if_needed()
        expect(last).to_be_in_viewport()
        manager.screenshot(path=PROOF / "manager-status-phone.png")
        manager.set_viewport_size({"width": 1440, "height": 900})
        table.screenshot(path=PROOF / "manager-status-desktop.png")
        row.get_by_role("link").click()
        self.assertEqual(manager.url, detail)
        for page in (ae, rep):
            page.goto("/handoffs")
            expect(page.get_by_role("link", name=NOTIFICATION)).to_have_count(0)
            page.get_by_role("link", name="R2-08 Handoff Test - Manual Contact").click()
            self.assertEqual(page.url, detail)
        rep.goto(self.contact)
        rep.reload()
        expect(rep.get_by_role("region", name="Contact details").get_by_text("Positive", exact=True)).to_be_visible()
        rep.goto(self.account)
        rep.reload()
        stage = rep.locator("dt").filter(has_text="Stage").first
        expect(stage.locator("+ dd")).to_have_text("Positive")


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main(verbosity=2)
