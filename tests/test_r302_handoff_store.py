"""R3-02 persistence and release boundary checks on both supported engines."""

import unittest
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

from cryptography.fernet import Fernet
from crm_store import connect
from crm_core.hubspot_delivery import DeliveryBusy, SafeHubSpotFailure
from hubspot_delivery_store import SqlHubSpotDeliveryStore
from hubspot_store import SqlHubSpotStore
from test_postgres_pilot import PostgresDatabase, TEST_URL
import test_r208_contact_handoff as fixtures
from test_r302_delivery_core import Provider
from workflow_store import transaction


class HandoffDeliveryTest(unittest.TestCase):
    database_target = fixtures.ContactHandoffTest.database_target
    clean_directory = staticmethod(fixtures.ContactHandoffTest.clean_directory)
    add_person = fixtures.ContactHandoffTest.add_person
    login = fixtures.ContactHandoffTest.login
    fields = fixtures.ContactHandoffTest.fields
    setUp = fixtures.ContactHandoffTest.setUp

    def submit(self):
        data = fixtures.ContactHandoffTest.values(self, self.rep.get(self.account_url), self.manual)
        response = self.rep.post(self.action, data=data)
        self.assertEqual(response.status_code, 303)
        return response.location

    def test_repeated_submit_enrolls_once_and_upgrade_never_enrolls_history(self):
        detail = self.submit()
        self.assertEqual(self.submit(), detail)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM hubspot_deliveries").fetchone()[0], 1)
            with transaction(db):
                db.execute("DELETE FROM hubspot_deliveries")
            from handoff_store import initialize
            initialize(db)
            self.assertEqual(self.submit(), detail)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM hubspot_deliveries").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT hubspot_status FROM handoffs").fetchone()[0], "pending")

    def test_only_admin_can_retry_and_local_email_remains_separate(self):
        detail = self.submit()
        for actor in (self.rep, self.login("manager"), self.login("ae")):
            actor.get(detail)
            with actor.session_transaction() as session:
                token = session["csrf"]
            self.assertEqual(actor.post(detail + "/hubspot/retry", data={"csrf_token": token}).status_code, 403)
        with closing(connect(self.database)) as db:
            self.assertEqual(tuple(db.execute("SELECT status, hubspot_status FROM handoffs").fetchone()),
                             ("pending", "pending"))

    def test_expected_portal_without_a_saved_key_keeps_new_handoff_pending(self):
        provider = Provider()
        self.app.config.update(CRM_HUBSPOT_TEST_ACCOUNT_ID="99", HUBSPOT_DELIVERY_PROVIDER=provider)
        detail = self.submit()
        self.assertIn(b"HubSpot status <strong>Pending", self.rep.get(detail).data)
        self.assertEqual(provider.verified, 0)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT attempts FROM hubspot_deliveries").fetchone()[0], 0)

    def configure(self):
        private = patch.dict("os.environ", {"CRM_HUBSPOT_ENCRYPTION_KEY": Fernet.generate_key().decode()})
        private.start()
        self.addCleanup(private.stop)
        catalog = {"account_id": "99", "pipelines": [{"id": "staging", "stages": [{"id": "new"}]}],
                   "owners": [{"id": "remote-ae"}]}
        with closing(connect(self.database)) as db:
            admin = db.execute("SELECT id FROM users WHERE role='admin' AND active=1").fetchone()[0]
            settings = SqlHubSpotStore(db)
            settings.save_connection(0, "offline-fixture", catalog, admin, fixtures.NOW)
            settings.save_settings(1, "staging", "new", "{account} - Outbound - {type}",
                                   {self.ae: ("remote-ae", "India")}, admin, fixtures.NOW)
        provider = Provider()
        self.app.config.update(CRM_HUBSPOT_TEST_ACCOUNT_ID="99", HUBSPOT_DELIVERY_PROVIDER=provider)
        return provider

    def submit_another_contact(self, number):
        with closing(connect(self.database)) as db, transaction(db):
            person = self.add_person(db, f"Contact {number}", f"fixture-{number}@example.test", "manual")
        fields = fixtures.ContactHandoffTest.values(self, self.rep.get(self.account_url), person)
        response = self.rep.post(self.action, data=fields)
        self.assertEqual(response.status_code, 303)
        return response.location

    def test_unindexed_prior_open_deal_is_reused_and_later_closure_allows_new_deal(self):
        provider = self.configure()
        self.submit()
        first_deal = next(record[3] for record in provider.writes if record[0] == "deals")
        closed_ids = set()
        with patch.object(provider, "open_deals", side_effect=lambda company, known_deal_ids=():
                          [item for item in known_deal_ids if item not in closed_ids]) as lookup:
            self.submit_another_contact(2)
            self.assertEqual([r[3] for r in provider.writes if r[0] == "deals"], [first_deal])
            self.assertEqual(lookup.call_args.kwargs["known_deal_ids"], (first_deal,))
            closed_ids.add(first_deal)
            self.submit_another_contact(3)
        with closing(connect(self.database)) as db:
            rows = list(db.execute("SELECT existing_deal, deal_id FROM hubspot_deliveries ORDER BY handoff_id"))
        self.assertEqual([r["existing_deal"] for r in rows], [0, 1, 0])
        self.assertEqual(rows[0]["deal_id"], rows[1]["deal_id"])
        self.assertNotEqual(rows[1]["deal_id"], rows[2]["deal_id"])

    def test_corrected_root_domain_rematches_company_and_excludes_old_deals(self):
        provider = self.configure()
        self.submit()
        provider.found["companies", "corrected.example"] = "901"
        provider.updates.clear()
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE accounts SET domain='corrected.example', root_domain='corrected.example' WHERE id=?",
                       (self.account,))
        with patch.object(provider, "open_deals", wraps=provider.open_deals) as lookup:
            self.submit_another_contact(2)
        self.assertEqual({entry[1] for entry in provider.updates if entry[0] == "companies"}, {"901"})
        self.assertFalse(lookup.call_args.kwargs.get("known_deal_ids"))
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT hubspot_company_id FROM accounts WHERE id=?", (self.account,)).fetchone()[0], "901")

    def test_successful_admin_retry_resumes_only_waiting_handoff_on_the_same_account(self):
        provider = self.configure()
        provider.fail_for = "notes"
        provider.error = SafeHubSpotFailure("rate_limit")
        first = self.submit()
        retry = first + "/hubspot/retry"
        admin = self.login("admin")
        provider.fail_for = None

        # The second request arrives while the first handoff holds an active lease, inside
        # its provider call and outside the SQL transaction. The third handoff has never
        # attempted delivery (for example a prior unconfigured positive) and must stay pending.
        def contending_request(kind, props, links=()):
            if kind == 'notes' and not submitted:
                submitted.append(True)
                waiting = self.submit_another_contact(2)
                self.assertIn(b"Waiting for another HubSpot push on this account", self.rep.get(waiting).data)
                with patch.dict(self.app.config, CRM_HUBSPOT_TEST_ACCOUNT_ID=''):
                    self.submit_another_contact(3)
            return create(kind, props, links)

        submitted = []
        create = provider.create
        queued = []
        with patch.object(provider, 'create', side_effect=contending_request), \
                patch('sales_extensions._hubspot_recovery', create=True) as recovery:
            recovery.submit.side_effect = lambda f, *args: queued.append((f, args))
            form = self.fields(admin.get(first), retry)
            self.assertEqual(admin.post(retry, data=form).status_code, 303)
            self.assertEqual(len(queued), 1)
            recover, args = queued.pop()
            recover(*args)
        with closing(connect(self.database)) as db:
            statuses = db.execute("""SELECT h.hubspot_status, d.attempts FROM handoffs h
                JOIN hubspot_deliveries d ON d.handoff_id=h.id ORDER BY h.id""").fetchall()
            self.assertEqual([tuple(row) for row in statuses], [('pushed', 2), ('pushed', 1), ('pending', 0)])

    def test_definite_failure_releases_waiter_and_excludes_an_unrelated_waiting_account(self):
        provider = self.configure()
        create = provider.create
        with closing(connect(self.database)) as db, transaction(db):
            another_account = db.execute(
                "INSERT INTO accounts(identity_key,name,domain) VALUES ('other','Other','other.example')"
            ).lastrowid
            db.execute("INSERT INTO account_work(account_id,owner_id,revision) VALUES (?,?,1)",
                       (another_account, self.owner))
        other_url = f"/accounts/{another_account}"
        with patch.object(self, "account", another_account), patch.object(self, "account_url", other_url), \
                patch.object(self, "action", other_url + "/handoffs"), \
                patch.dict(self.app.config, CRM_HUBSPOT_TEST_ACCOUNT_ID=""):
            self.submit_another_contact(9)
        with closing(connect(self.database)) as db, transaction(db):
            # Already waiting for work on this unrelated account. Its earlier ID would win a global scan.
            db.execute("UPDATE hubspot_deliveries SET error_code='waiting_for_account'")

        def reject_first_note(kind, props, links=()):
            if kind == "notes":
                self.submit_another_contact(2)
                raise SafeHubSpotFailure("rate_limit")
            return create(kind, props, links)

        with patch.object(provider, "create", side_effect=reject_first_note), \
                patch("sales_extensions._hubspot_recovery") as recovery:
            self.submit()
            recovery.submit.assert_called_once()
            recover, app, handoff_id = recovery.submit.call_args.args
        recover(app, handoff_id)
        with closing(connect(self.database)) as db:
            rows = db.execute("SELECT account_id,hubspot_status FROM handoffs ORDER BY id").fetchall()
        self.assertEqual([tuple(row) for row in rows], [
            (another_account, "pending"), (self.account, "failed"), (self.account, "pushed")])

    def test_partial_delivery_resumes_and_persists_remote_links_and_history(self):
        provider = self.configure()
        provider.error = SafeHubSpotFailure("scope")
        provider.fail_for = "notes"
        detail = self.submit()
        admin = self.login("admin")
        path = detail + "/hubspot/retry"
        admin_form = self.fields(admin.get(detail), path)
        with closing(connect(self.database)) as db:
            failed = db.execute("SELECT h.hubspot_status,d.error_code,d.deal_id FROM handoffs h "
                                "JOIN hubspot_deliveries d ON d.handoff_id=h.id").fetchone()
            self.assertEqual(tuple(failed)[:2], ("failed", "scope"))
            self.assertTrue(failed["deal_id"])
            self.assertEqual(db.execute("SELECT stage FROM account_work WHERE account_id=?",
                                        (self.account,)).fetchone()[0], "positive")
        provider.fail_for = None
        self.assertEqual(admin.post(path, data=admin_form).status_code, 303)
        self.assertEqual(self.submit(), detail)
        self.assertEqual([w[0] for w in provider.writes], ["companies", "contacts", "deals", "notes"])
        with closing(connect(self.database)) as db:
            row = db.execute("""
                SELECT h.hubspot_status,h.hubspot_deal_id,h.pushed_at,a.hubspot_company_id,
                       p.hubspot_contact_id,p.outreach_status,w.stage,d.note_id,d.attempts,h.status
                FROM handoffs h JOIN accounts a ON a.id=h.account_id JOIN people p ON p.id=h.person_id
                JOIN account_work w ON w.account_id=a.id JOIN hubspot_deliveries d ON d.handoff_id=h.id
            """).fetchone()
            self.assertEqual((row["outreach_status"],row["stage"],row["hubspot_status"]),
                             ("handed_off","handed_off","pushed"))
            self.assertTrue(all(row[key] for key in ("hubspot_deal_id","hubspot_company_id",
                                                      "hubspot_contact_id","note_id","pushed_at")))
            self.assertEqual((row["attempts"],row["status"]), (2, "pending"))
            audit_actors = [tuple(r) for r in db.execute("""
                SELECT e.action,u.role FROM audit_events e JOIN users u ON e.actor_id=u.id
                WHERE e.action IN ('hubspot_handoff_failed','hubspot_handoff_pushed') ORDER BY e.id
            """)]
            self.assertEqual(audit_actors, [("hubspot_handoff_failed", "sdr"), ("hubspot_handoff_pushed", "admin")])

    def test_outreach_restriction_applied_between_checks_prevents_new_create_intent(self):
        first = int(self.submit().rsplit("/", 1)[1])
        with closing(connect(self.database)) as db:
            store = SqlHubSpotDeliveryStore(db)
            store.claim(first, "owner", fixtures.NOW, retry=False)
            with transaction(db):
                db.execute("UPDATE people SET do_not_contact=1 WHERE id=?", (self.manual,))
            with self.assertRaises(SafeHubSpotFailure):
                store.checkpoint(first, "owner", fixtures.NOW, pending_create="companies")
            self.assertIsNone(db.execute("SELECT pending_create FROM hubspot_deliveries").fetchone()[0])

    def test_explicit_email_rejection_permits_correction_until_contact_identity_is_committed(self):
        provider = self.configure()
        provider.fail_for, provider.error = "contacts", SafeHubSpotFailure("rejected")
        detail = self.submit()
        admin = self.login("admin")
        retry = detail + "/hubspot/retry"
        form = self.fields(admin.get(detail), retry)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE people SET email=? WHERE id=?", ("updated@example.test", self.manual))
        provider.fail_for = None
        self.assertEqual(admin.post(retry, data=form).status_code, 303)
        self.assertEqual([item[0] for item in provider.writes], ["companies", "contacts", "deals", "notes"])
        self.assertEqual(provider.writes[1][1]["email"], "updated@example.test")

    def test_expired_lease_is_fenced_and_ambiguous_company_blocks_other_contact(self):
        detail = self.submit()
        first = int(detail.rsplit("/", 1)[1])
        with closing(connect(self.database)) as db:
            with transaction(db):
                second_person = self.add_person(db, "Second fixture", "two@example.test", "manual")
            submission = fixtures.ContactHandoffTest.values(self, self.rep.get(self.account_url), second_person)
            second = int(self.rep.post(self.action, data=submission).location.rsplit("/", 1)[1])
            store = SqlHubSpotDeliveryStore(db)
            store.claim(first, "a", fixtures.NOW, retry=False)
            with self.assertRaises(DeliveryBusy):
                store.claim(second, "b", fixtures.NOW, retry=False)
            store.checkpoint(first, "a", fixtures.NOW, pending_create="companies")
            later = fixtures.NOW + timedelta(hours=1)
            with self.assertRaises(DeliveryBusy):
                store.claim(second, "b", later, retry=True)
            self.assertTrue(store.claim(first, "replacement", later, retry=True))
            with self.assertRaises(DeliveryBusy):
                store.checkpoint(first, "a", later, company_id="stale")


@unittest.skipUnless(TEST_URL, "Requires an isolated PostgreSQL test database")
class PostgresHandoffDeliveryTest(PostgresDatabase, HandoffDeliveryTest):
    pass
