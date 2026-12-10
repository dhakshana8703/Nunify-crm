"""Use the normal signed-in handoff workflow with a loopback CRM and synthetic HubSpot records."""

from collections import Counter
from contextlib import closing
import logging
import os
from pathlib import Path
from threading import Thread
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

import check_r210
from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_store import connect
from hubspot_store import SqlHubSpotStore
import test_r210_mark_positive as positive
from test_r301_storage import CATALOG, NOW
from test_r302_delivery_core import Provider


class HubSpotHandoffBrowserTest(unittest.TestCase):
    sign_in = check_r210.PositiveScreensTest.sign_in

    def setUp(self):
        self.case = positive.MarkPositiveTest('test_dialog_and_server_validation')
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.enterContext(patch.dict(os.environ, {'CRM_HUBSPOT_ENCRYPTION_KEY': Fernet.generate_key().decode()}))
        self.remote = Provider()
        self.case.app.config.update(CRM_HUBSPOT_TEST_ACCOUNT_ID='99', HUBSPOT_DELIVERY_PROVIDER=self.remote)
        with closing(connect(self.case.database)) as db:
            admin = db.execute("SELECT id FROM users WHERE active=1 AND role='admin' ORDER BY id").fetchone()[0]
            store = SqlHubSpotStore(db)
            store.save_connection(0, 'offline-fixture', dict(CATALOG, account_id='99'), admin, NOW)
            store.save_settings(1, 'sales', 'scheduled', '{account} - Outbound - {type}',
                                {self.case.ae: ('889', 'India')}, admin, NOW)
        server = make_server('127.0.0.1', 0, self.case.app, threaded=True)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f'http://127.0.0.1:{server.server_port}'
        driver = sync_playwright().start()
        self.addCleanup(driver.stop)
        self.browser = driver.chromium.launch(channel='msedge', headless=True)
        self.addCleanup(self.browser.close)

    def submit(self, rep, outcome):
        rep.goto(f'{self.case.account_url}/contacts/{self.case.manual}')
        rep.get_by_role('link', name='Mark Positive').click()
        dialog = rep.get_by_role('dialog', name='Mark Positive')
        dialog.get_by_role('combobox', name='Outcome', exact=True).select_option(outcome)
        dialog.get_by_role('combobox', name='Receiving AE').select_option(str(self.case.ae))
        if outcome == 'meeting_booked':
            dialog.get_by_label('Meeting time', exact=False).fill('2026-12-11T15:00')
        dialog.get_by_label('Conversation context', exact=False).fill('The synthetic contact requested an event registration demo.')
        dialog.get_by_label('Promised next step').fill('Review the synthetic proposal.')
        dialog.get_by_role('button', name='Queue AE handoff').click()
        expect(rep.get_by_role('heading', name='Handoff details')).to_be_visible()
        return rep.url

    def capture(self, page, name):
        if directory := os.environ.get('CRM_BROWSER_EVIDENCE_DIR'):
            path = Path(directory)
            path.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=path / name, full_page=True)

    def test_automatic_meeting_handoff_reaches_receiving_ae(self):
        rep = self.sign_in('riya')
        detail = self.submit(rep, 'meeting_booked')
        rep.reload()
        expect(rep.get_by_text('HubSpot status Pushed', exact=False)).to_be_visible()
        ae = self.sign_in('ae')
        row = ae.get_by_role('row', name='R2-08 Handoff Test - Manual Contact', exact=False)
        expect(row).to_contain_text('Pushed')
        row.get_by_role('link').click()
        expect(ae).to_have_url(detail)
        expect(ae.get_by_role('button', name='Retry push')).to_have_count(0)
        self.assertEqual(Counter(row[0] for row in self.remote.writes),
                         dict(companies=1, contacts=1, deals=1, notes=1, meetings=1))
        self.capture(ae, 'r302-receiving-ae.png')

    def test_admin_recovers_failed_existing_deal_without_new_deal(self):
        self.remote.opens = ['812']
        self.remote.fail_for = 'notes'
        self.remote.error = SafeHubSpotFailure('rate_limit')
        rep = self.sign_in('riya')
        detail = self.submit(rep, 'pricing_requested')
        expect(rep.get_by_text('HubSpot status Failed', exact=False)).to_be_visible()
        expect(rep.get_by_role('button', name='Retry push')).to_have_count(0)
        admin = self.sign_in('admin')
        admin.goto('/handoffs')
        admin.get_by_role('combobox', name='HubSpot status').select_option('failed')
        admin.get_by_role('button', name='Apply').click()
        admin.get_by_role('link', name='R2-08 Handoff Test - Manual Contact').click()
        expect(admin.get_by_role('alert')).to_contain_text('rate-limit')
        self.capture(admin, 'r302-admin-retry.png')
        self.remote.fail_for = None
        admin.get_by_role('button', name='Retry push').click()
        expect(admin.get_by_text('HubSpot status Pushed', exact=False)).to_be_visible()
        admin.reload()
        expect(admin.get_by_role('button', name='Retry push')).to_have_count(0)
        manager = self.sign_in('manager')
        manager.goto('/handoffs')
        row = manager.get_by_role('row', name='R2-08 Handoff Test - Manual Contact', exact=False)
        expect(row).to_contain_text('Existing deal')
        row.get_by_role('link').click()
        expect(manager).to_have_url(detail)
        expect(manager.get_by_text('HubSpot status Pushed', exact=False)).to_contain_text('Deal ID 812')
        self.capture(manager, 'r302-manager-existing-deal.png')
        self.assertEqual(Counter(row[0] for row in self.remote.writes), dict(companies=1, contacts=1, notes=1))


if __name__ == '__main__':
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    unittest.main(verbosity=2)
