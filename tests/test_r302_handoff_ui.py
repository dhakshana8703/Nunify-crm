"""Signed-in R3-02 handoff visibility and recovery through the existing CRM screens."""

import unittest
from contextlib import closing
from unittest.mock import patch

from crm_store import connect
import test_r210_mark_positive as fixtures
from workflow_store import transaction


class HubSpotHandoffScreensTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.MarkPositiveTest('test_dialog_and_server_validation')
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.app.config['CRM_HUBSPOT_TEST_ACCOUNT_ID'] = ''

    def test_auto_delivery_observes_committed_handoff_and_skips_form_replay(self):
        calls = []

        def observe(handoff_id):
            with closing(connect(self.fixture.database, read_only=True)) as db:
                saved = db.execute("SELECT handoff_id FROM hubspot_deliveries WHERE handoff_id=?",
                                   (handoff_id,)).fetchone()
                self.assertIsNotNone(saved)
            calls.append(handoff_id)

        with patch('sales_extensions._push_to_hubspot', side_effect=observe):
            detail = self.fixture.submit().location
            self.assertEqual(self.fixture.submit().location, detail)
            self.assertEqual(self.fixture.submit(context='Another valid but different synthetic next step.').location, detail)
        self.assertEqual(calls, [int(detail.rsplit('/', 1)[1])])

    def test_admin_can_find_failed_push_and_retry_without_repeating_local_email(self):
        detail = self.fixture.submit().location
        handoff_id = int(detail.rsplit('/', 1)[1])
        retry = detail + '/hubspot/retry'
        with closing(connect(self.fixture.database)) as db, transaction(db):
            db.execute("UPDATE handoffs SET hubspot_status='failed' WHERE id=?", (handoff_id,))
            db.execute("UPDATE hubspot_deliveries SET error_message=? WHERE handoff_id=?",
                       ('Verify the HubSpot owner mapping.', handoff_id))
        admin = self.fixture.login('admin')
        self.assertIn(b'Verify the HubSpot owner mapping.', admin.get(detail).data)
        self.assertIn(detail.encode(), admin.get('/handoffs?hubspot_status=failed').data)
        self.assertNotIn(detail.encode() + b'"', admin.get('/handoffs?hubspot_status=pushed').data)
        form = self.fixture.fields(admin.get(detail), retry)
        for role in ('riya', 'ae', 'manager'):
            self.assertNotIn(retry.encode(), self.fixture.login(role).get(detail).data)
        with patch('sales_extensions._push_to_hubspot', return_value='pushed') as delivery, \
                patch('sales_extensions._deliver_handoff_email') as email:
            self.assertEqual(admin.post(retry, data=form).status_code, 303)
            self.assertEqual(delivery.call_args.args[0], handoff_id)
            self.assertEqual(delivery.call_args.kwargs['actor']['role'], 'admin')
            email.assert_not_called()
        with patch('sales_extensions._push_to_hubspot', side_effect=PermissionError()):
            self.assertEqual(admin.post(retry, data=form).status_code, 403)

    def test_historical_pending_and_existing_deal_are_distinct_on_screen(self):
        detail = self.fixture.submit().location
        admin = self.fixture.login('admin')
        manager = self.fixture.login('manager')
        with closing(connect(self.fixture.database)) as db, transaction(db):
            db.execute("UPDATE handoffs SET hubspot_status='pushed', hubspot_deal_id='801'")
            db.execute("UPDATE hubspot_deliveries SET existing_deal=1")
        for path in (detail, '/handoffs'):
            self.assertIn(b'Existing deal', manager.get(path).data)
        self.assertNotIn(b'Retry push', admin.get(detail).data)
        with closing(connect(self.fixture.database)) as db, transaction(db):
            db.execute("DELETE FROM hubspot_deliveries")
            db.execute("UPDATE handoffs SET hubspot_status='pending', hubspot_deal_id=NULL")
        historical = admin.get(detail).data
        self.assertIn(b'created before automatic HubSpot delivery', historical)
        self.assertNotIn(b'Retry push', historical)
        with admin.session_transaction() as session:
            token = session['csrf']
        with patch('sales_extensions._push_to_hubspot') as push:
            self.assertEqual(admin.post(detail + '/hubspot/retry', data={'csrf_token': token}).status_code, 409)
            push.assert_not_called()
