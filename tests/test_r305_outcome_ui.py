"""Synced deal values must be readable within the existing handoff permissions."""

from contextlib import closing
import unittest

from crm_store import connect
from test_postgres_pilot import TEST_URL
import test_r210_mark_positive as fixtures
from workflow_store import transaction


class HubSpotDealOutcomeScreensTest(unittest.TestCase):
    fixture_class = fixtures.MarkPositiveTest

    def setUp(self):
        self.fixture = self.fixture_class('test_dialog_and_server_validation')
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.app.config['CRM_HUBSPOT_TEST_ACCOUNT_ID'] = ''
        self.detail = self.fixture.submit().location
        self.handoff = int(self.detail.rsplit('/', 1)[1])

        with closing(connect(self.fixture.database)) as db, transaction(db):
            db.execute("UPDATE handoffs SET hubspot_status='pushed', hubspot_deal_id='801' WHERE id=?", (self.handoff,))
            db.execute("UPDATE hubspot_deliveries SET deal_id='801', portal='99' WHERE handoff_id=?", (self.handoff,))

    def save_deal(self, deal_id='801', portal_id='99'):
        with closing(connect(self.fixture.database)) as db, transaction(db):
            db.execute("""INSERT INTO handoff_deal_outcomes
                (handoff_id, portal_id, deal_id, deal_stage, amount, currency, close_date, outcome, synced_at)
                VALUES (?, ?, ?, 'Closed Won', '0.00', 'USD', '2026-12-10', 'won', '2026-12-11T02:01:00+00:00')
            """, (self.handoff, portal_id, deal_id))

    def test_pushed_deal_outcome_visible_only_with_handoff_access(self):
        self.save_deal()
        for user in ('admin', 'manager', 'riya', 'ae'):
            for path in (self.detail, '/handoffs'):
                with self.subTest(user=user, path=path):
                    page = self.fixture.login(user).get(path)
                    self.assertEqual(page.status_code, 200)
                    for value in (b'Closed Won', b'USD 0.00', b'2026-12-10'):
                        self.assertTrue(value in page.data, f'{value!r} missing on the handoff screen')
        unrelated = self.fixture.login('jordan')
        self.assertEqual(unrelated.get(self.detail).status_code, 403)
        self.assertNotIn(b'USD 0.00', unrelated.get('/handoffs').data)

    def test_stale_deal_metadata_is_hidden_after_remote_identity_changes(self):
        self.save_deal(portal_id='88')
        admin = self.fixture.login('admin')
        for path in (self.detail, '/handoffs'):
            body = admin.get(path).data
            self.assertNotIn(b'Closed Won', body)
            self.assertIn(b'Awaiting', body)
        with closing(connect(self.fixture.database)) as db, transaction(db):
            db.execute("UPDATE handoff_deal_outcomes SET portal_id='99', deal_id='802' WHERE handoff_id=?", (self.handoff,))
        for path in (self.detail, '/handoffs'):
            body = admin.get(path).data
            self.assertNotIn(b'Closed Won', body)
            self.assertIn(b'Awaiting', body)


@unittest.skipUnless(TEST_URL, 'Disposable PostgreSQL URL is required')
class PostgresHubSpotDealOutcomeScreensTest(HubSpotDealOutcomeScreensTest):
    fixture_class = fixtures.PostgresMarkPositiveTest
