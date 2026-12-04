"""Exercise the two roles in a real browser with a disposable account and offline Apollo responses."""

import json
import logging
import unittest
from contextlib import closing
from io import BytesIO
from threading import Thread
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import test_r108_ui_apollo as ui
from apollo_provider import ApolloProvider
from crm_store import connect
from workflow_store import DEMO_PASSWORD, transaction


class SavedContactsScreenTest(unittest.TestCase):
    def test_sdr_selects_one_saved_person_and_manager_finds_two_more(self):
        fixture = ui.ApolloUiTest("test_saved_candidates_at_50_can_be_unlocked_individually_without_search")
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with closing(connect(fixture.database)) as db, transaction(db):
            target = fixture.qualified(db, "demo-events")
            db.execute("UPDATE qualifications SET score = 50 WHERE account_id = ?", (target,))
            for i, name in enumerate(("Avery Ex***e", "Bailey", "Casey", "Devon")):
                fixture.imported_candidate(db, target, f"saved-{i}", name, "demo-events.example")

        requests = []

        def transport(request, *, timeout):
            path = urlsplit(request.full_url).path
            requests.append(path)
            if path.endswith("/bulk_match"):
                self.assertEqual(json.loads(request.data), {"details": [{"id": "saved-0"}]})
                body = {"credits_consumed": 1, "matches": [{"id": "saved-0", "name": "Avery Example",
                         "email": "fixture@demo-events.example", "email_status": "verified"}]}
            else:
                self.assertTrue(path.endswith("/api_search"))
                body = {"people": [{"id": name.lower(), "name": name} for name in ("Drew", "Eden")]}
            response = BytesIO(json.dumps(body).encode())
            response.status = 200
            return response

        fixture.app.config.update(APOLLO_PROVIDER=ApolloProvider("fixture", transport=transport), APOLLO_ALLOW_PAID=True)
        server = make_server("127.0.0.1", 0, fixture.app, threaded=True)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        with sync_playwright() as driver:
            browser = driver.chromium.launch(channel="msedge", headless=True)

            def sign_in(user):
                page = browser.new_page(base_url=f"http://127.0.0.1:{server.server_port}")
                page.goto("/login")
                page.locator('[name="email"]').fill(f"{user}@example.test")
                page.locator('[name="password"]').fill(DEMO_PASSWORD)
                page.locator('form[action="/login"] [type="submit"]').click()
                page.goto(f"/accounts/{target}")
                return page

            seller, manager = sign_in("riya"), sign_in("manager")
            contacts = seller.get_by_role("region", name="Contacts", exact=True)
            expect(contacts.get_by_role("button", name="Unlock work email for")).to_have_count(4)
            expect(seller.get_by_role("button", name="Find contacts with Apollo")).to_have_count(0)
            button = contacts.get_by_role("button", name="Unlock work email for Avery Ex***e", exact=True)
            for width in (1440, 375):
                seller.set_viewport_size({"width": width, "height": 900})
                button.scroll_into_view_if_needed()
                expect(button).to_be_in_viewport()
                button.click(trial=True)
            button.click()
            seller.reload()
            row = contacts.get_by_role("listitem").filter(has=seller.get_by_role("link", name="Avery Example"))
            expect(row).to_contain_text("Email verified")
            expect(row.get_by_role("button")).to_have_count(0)
            expect(contacts.get_by_role("button", name="Unlock work email for")).to_have_count(3)
            expect(seller.locator("#daily-quota-remaining")).to_have_text("24")
            manager.get_by_role("button", name="Find contacts with Apollo").click()
            seller.reload()
            expect(contacts.get_by_role("button", name="Unlock work email for")).to_have_count(5)
            expect(seller.locator("#daily-quota-remaining")).to_have_text("24")
            self.assertEqual(requests, ["/api/v1/people/bulk_match", "/api/v1/mixed_people/api_search"])
            browser.close()


if __name__ == "__main__":
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    unittest.main()
