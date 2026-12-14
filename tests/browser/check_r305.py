"""Verify rendered deal outcomes and access in the signed-in CRM."""

import logging
import unittest
from contextlib import closing
from datetime import date, datetime, timezone
from unittest.mock import patch

from playwright.sync_api import expect

import check_r302
from check_r304 import BrowserInboundProvider
from crm_core.hubspot_outcomes import DealOutcome
from crm_store import connect
from hubspot_store import SqlHubSpotStore
from test_r301_storage import NOW
import worker


class BrowserOutcomeProvider:
    def __init__(self, deal_id, outcome):
        self.deal_id = deal_id
        self.outcome = outcome
        self.requests = []

    def fetch_deals(self, _key, portal, deal_ids):
        self.requests.append((portal, tuple(deal_ids)))
        return {self.deal_id: self.outcome}


class HubSpotDealOutcomeBrowserTest(unittest.TestCase):
    setUp = check_r302.HubSpotHandoffBrowserTest.setUp
    sign_in = check_r302.HubSpotHandoffBrowserTest.sign_in
    submit = check_r302.HubSpotHandoffBrowserTest.submit
    capture = check_r302.HubSpotHandoffBrowserTest.capture

    def sync_outcome(self, deal_id, outcome, at):
        suppression = BrowserInboundProvider()
        suppression.customers = []
        suppression.open_deals = []
        provider = BrowserOutcomeProvider(deal_id, outcome)
        with closing(connect(self.case.database)) as db, patch('worker.workflow_store.utcnow', return_value=at):
            worker.run_pass(db, None, None, connectors={}, hubspot_inbound=suppression,
                            hubspot_outcomes=provider, hubspot_portal='99')
        self.assertEqual(provider.requests, [('99', (deal_id,))])

    def test_won_and_lost_show_for_authorized_roles_after_refresh(self):
        with closing(connect(self.case.database)) as db:
            store = SqlHubSpotStore(db)
            settings = store.public_state()
            settings['pipelines'][0]['stages'].append({'id': 'won_final', 'label': 'Closed Won'})
            admin = db.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
            store.save_connection(settings['revision'], 'offline-fixture', settings, admin, NOW)
        rep = self.sign_in('riya')
        detail = self.submit(rep, 'demo_requested')
        deal_id, = [row[3] for row in self.remote.writes if row[0] == 'deals']
        outcome_panel = rep.get_by_role('region', name='HubSpot deal outcome')
        expect(outcome_panel.get_by_text('Awaiting deal outcome sync.')).to_be_visible()
        expect(rep.get_by_text('HubSpot status Pushed', exact=False)).to_be_visible()

        self.sync_outcome(deal_id, DealOutcome('won_final', '2890.50', 'USD', date(2026, 12, 14), 'won'),
                          datetime(2026, 12, 14, 2, 1, tzinfo=timezone.utc))
        rep.reload()
        for expected in ('Won', 'Closed Won', 'USD 2890.50', '2026-12-14'):
            expect(outcome_panel.get_by_text(expected, exact=True)).to_be_visible()
        self.capture(rep, 'r305-sdr-won-handoff.png')
        rep.goto(self.case.account_url)
        expect(rep.locator('dt:text-is("Stage") + dd')).to_have_text('Won')
        self.capture(rep, 'r305-sdr-won-account.png')

        manager = self.sign_in('manager')
        manager.goto('/handoffs')
        results = manager.get_by_role('table', name='AE handoff statuses')
        row = results.get_by_role('row', name='R2-08 Handoff Test - Manual Contact', exact=False)
        for expected in ('Closed Won', 'USD 2890.50', '2026-12-14'):
            expect(row.get_by_text(expected, exact=True)).to_be_visible()
        self.capture(manager, 'r305-manager-outcomes.png')

        other_rep = self.sign_in('jordan')
        other_rep.goto('/handoffs')
        expect(other_rep.get_by_text('USD 2890.50')).to_have_count(0)
        self.assertEqual(other_rep.goto(detail).status, 403)

        self.sync_outcome(deal_id, DealOutcome('lost_archived', None, None, None, 'lost'),
                          datetime(2026, 12, 15, 2, 1, tzinfo=timezone.utc))
        rep.reload()
        expect(rep.locator('dt:text-is("Stage") + dd')).to_have_text('Lost')
        receiver = self.sign_in('ae')
        receiver.goto(detail)
        outcome = receiver.get_by_role('region', name='HubSpot deal outcome')
        expect(outcome.get_by_text('lost_archived', exact=True)).to_be_visible()
        expect(outcome.get_by_text('Lost', exact=True)).to_be_visible()
        expect(outcome.get_by_text('Not available', exact=True)).to_have_count(2)
        expect(outcome.get_by_text('USD 2890.50')).to_have_count(0)
        self.capture(receiver, 'r305-ae-lost-handoff.png')


if __name__ == '__main__':
    logging.getLogger('werkzeug').setLevel(logging.ERROR)
    unittest.main(verbosity=2)
