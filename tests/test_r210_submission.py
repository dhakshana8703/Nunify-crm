"""R2-10 submission through the SDR's form, using disposable records and no mail."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import Mock, patch

import test_r208_contact_handoff as fixture
import test_r210_mark_positive as positive
from crm_core.handoffs import HandoffRequest, queue_handoff
from crm_store import connect
from workflow_store import timestamp, transaction


class SubmissionTest(unittest.TestCase):
    database_target = fixture.ContactHandoffTest.database_target
    clean_directory = staticmethod(fixture.ContactHandoffTest.clean_directory)
    add_person = fixture.ContactHandoffTest.add_person
    login = fixture.ContactHandoffTest.login
    fields = fixture.ContactHandoffTest.fields
    values = fixture.ContactHandoffTest.values
    setUp = positive.MarkPositiveTest.setUp

    def progress(self):
        with closing(connect(self.database, read_only=True)) as db:
            account = db.execute("SELECT stage, revision FROM account_work WHERE account_id = ?",
                                 (self.account,)).fetchone()
            contact = db.execute("SELECT outreach_status, details_revision FROM people WHERE id = ?",
                                 (self.manual,)).fetchone()
            return tuple(account), tuple(contact)

    def test_positive_invalidates_open_forms_and_preserves_first_saved_handoff(self):
        page = self.rep.get(self.account_url)
        data = self.values(page, self.manual)
        other_contact = self.values(page, self.locked)
        before_account, before_contact = self.progress()
        first = self.rep.post(self.action, data=data)
        self.assertEqual(first.status_code, 303)
        self.assertEqual(self.progress(), (("positive", before_account[1] + 1),
                                           ("positive", before_contact[1] + 1)))
        for outcome in ("demo_requested", "pricing_requested"):
            replay = self.rep.post(self.action, data={**data, "outcome": outcome})
            self.assertEqual((replay.status_code, replay.location), (303, first.location))
        self.assertEqual(self.rep.post(self.action, data=other_contact).status_code, 409)
        with closing(connect(self.database, read_only=True)) as db:
            row, = db.execute("""SELECT account_id, person_id, requested_by, ae_id, outcome, context,
                                           next_step, meeting_at, created_at, hubspot_status FROM handoffs""")
            self.assertEqual(tuple(row), (self.account, self.manual, self.owner, self.ae, data["outcome"],
                                          data["context"], data["next_step"], None, timestamp(fixture.NOW), "pending"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'handoff_created'").fetchone()[0], 1)
        self.assertEqual(self.progress(), (("positive", before_account[1] + 1),
                                           ("positive", before_contact[1] + 1)))

    def test_handed_off_account_and_person_keep_their_recorded_progress(self):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE account_work SET stage = 'handed_off' WHERE account_id = ?", (self.account,))
            db.execute("UPDATE people SET outreach_status = 'handed_off', status = 'handed_off' WHERE id = ?",
                       (self.manual,))
        before = self.progress()
        response = self.rep.post(self.action, data=self.values(self.rep.get(self.account_url), self.manual))
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.progress(), before)

    def test_invalid_identifiers_and_unrepresentable_meeting_do_not_write(self):
        data = self.values(self.rep.get(self.account_url), self.manual)
        before = self.progress()
        for changes in ({"person_id": str(2**63)}, {"ae_id": str(2**63)},
                        {"ae_id": ""}, {"outcome": "meeting_booked", "meeting_at": "0001-01-01T00:00"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.rep.post(self.action, data={**data, **changes}).status_code, 400)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 0)
        self.assertEqual(self.progress(), before)

    def test_audit_failure_rolls_back_handoff_and_both_status_changes(self):
        data = self.values(self.rep.get(self.account_url), self.manual)
        before = self.progress()
        with patch("handoff_store.audit", side_effect=RuntimeError("audit unavailable")), \
                patch("sales_extensions._deliver_handoff_email") as delivery:
            with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
                self.rep.post(self.action, data=data)
            delivery.assert_not_called()
        self.assertEqual(self.progress(), before)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 0)

    def test_simultaneous_replay_creates_one_handoff_and_one_audit(self):
        clients = (self.rep, self.login("riya"))
        forms = [self.values(client.get(self.account_url), self.manual) for client in clients]
        ready = Barrier(2)

        def send(i):
            ready.wait(timeout=15)
            response = clients[i].post(self.action, data=forms[i])
            self.assertEqual(response.status_code, 303)
            return response.location

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(send, (0, 1))
        self.assertEqual(first, second)
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'handoff_created'").fetchone()[0], 1)


class LegacyStageTest(unittest.TestCase):
    def test_legacy_won_stage_is_preserved_and_reported_in_audit(self):
        store = Mock()
        store.existing_handoff.return_value = None
        store.contact.return_value = {
            "id": 2, "name": "Contact", "title": "", "email": "", "phone": "", "linkedin_url": "",
            "persona": "P1", "origin": "manual", "outreach_status": "replied",
        }
        store.active_user.return_value = True
        store.blocked.return_value = False
        store.conversation.return_value = []
        store.add_handoff.return_value = 5
        account = {"id": 1, "name": "Legacy", "stage": "won", "revision": 1}
        request = HandoffRequest(2, 3, "demo_requested", "Requested a demo of the event system.", "Demo", None)
        queue_handoff(store, account, 1, request, actor_id=4, observed=fixture.NOW)
        store.mark_positive.assert_called_once_with(1, 2, None)
        self.assertEqual(store.audit.call_args.args[3]["after"]["account_stage"], "won")


@unittest.skipUnless(fixture.TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresSubmissionTest(fixture.PostgresDatabase, SubmissionTest):
    pass
