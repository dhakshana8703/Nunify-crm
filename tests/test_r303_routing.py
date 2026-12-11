"""R3-03 initial selection through the SDR form on both supported databases."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from unittest.mock import Mock, patch

from crm_core.handoffs import HandoffStore, InvalidHandoff, select_receiving_ae
from crm_store import connect
import test_r208_contact_handoff as fixture
from workflow_store import transaction


class RoutingPolicyTest(unittest.TestCase):
    def test_suggestion_needs_only_an_active_local_ae(self):
        store = Mock(spec=HandoffStore)
        store.active_user.return_value = True
        self.assertEqual(select_receiving_ae(store, 7, "India"), (7, "suggested"))
        store.active_user.assert_called_once_with(7, "ae")
        store.regional_aes.assert_not_called()
        store.active_default_ae.assert_not_called()

    def test_departed_last_ae_keeps_the_position_in_the_region(self):
        store = Mock(spec=HandoffStore)
        store.regional_aes.return_value = [13, 2, 8]
        store.last_regional_ae.return_value = 5
        self.assertEqual(select_receiving_ae(store, None, "US"), (8, "region_round_robin"))
        store.set_last_regional_ae.assert_not_called()

    def test_missing_region_and_default_report_unconfigured_routing(self):
        store = Mock(spec=HandoffStore)
        store.active_default_ae.return_value = None
        with self.assertRaisesRegex(InvalidHandoff, "set a default AE"):
            select_receiving_ae(store, None, None)
        store.regional_aes.assert_not_called()


class InitialRoutingTest(unittest.TestCase):
    database_target = fixture.ContactHandoffTest.database_target
    clean_directory = staticmethod(fixture.ContactHandoffTest.clean_directory)
    add_person = fixture.ContactHandoffTest.add_person
    login = fixture.ContactHandoffTest.login
    fields = fixture.ContactHandoffTest.fields
    values = fixture.ContactHandoffTest.values

    def setUp(self):
        fixture.ContactHandoffTest.setUp(self)
        self.app.config["CRM_HUBSPOT_TEST_ACCOUNT_ID"] = ""
        self.enterContext(patch("sales_extensions.configured_email_delivery", return_value=None))
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE accounts SET region='India' WHERE id=?", (self.account,))
            self.second = self.add_ae(db, "Second", " india ")
            self.europe = self.add_ae(db, "Europe", "Europe")
            db.execute("INSERT INTO hubspot_ae_mappings VALUES (?, 'first', 'India')", (self.ae,))
            self.people = [self.add_person(db, f"Test {n}", f"fixture{n}@example.test", "manual") for n in range(8)]

    @staticmethod
    def add_ae(db, name, region):
        email = name + "@example.test"
        db.execute("""INSERT INTO users(name,email,role,timezone,password_hash,active)
                      VALUES (?,?,'ae','UTC','fixture',1)""", (name, email))
        user = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()[0]
        db.execute("INSERT INTO hubspot_ae_mappings VALUES (?,?,?)", (user, name, region))
        return user

    def submit(self, person, ae=""):
        form = self.values(self.rep.get(self.account_url), person)
        return self.rep.post(self.action, data={**form, "ae_id": ae})

    def saved(self, person):
        with closing(connect(self.database, read_only=True)) as db:
            row = db.execute("""SELECT h.ae_id,h.payload,l.user_id,l."after"
                                 FROM handoffs h JOIN audit_log l ON l.entity_id=CAST(h.id AS TEXT)
                                 AND l.action='handoff_created' WHERE h.person_id=?""", (person,)).fetchone()
            self.assertIsNotNone(row)
            owner, payload, actor, evidence = row
            self.assertEqual(json.loads(payload)["ae_id"], owner)
            self.assertEqual(actor, self.owner)
            evidence = json.loads(evidence) if isinstance(evidence, str) else evidence
            self.assertEqual(evidence["ae_id"], owner)
            return owner, evidence["routing_reason"], evidence["routing_region"]

    def test_suggestion_then_regional_rotation_and_replay(self):
        first, second, third, fourth = self.people[:4]
        self.assertEqual(self.submit(first, self.europe).status_code, 303)
        self.assertEqual(self.saved(first), (self.europe, "suggested", "India"))
        result = self.submit(second)
        self.assertEqual(result.status_code, 303)
        self.assertEqual(self.saved(second), (self.ae, "region_round_robin", "India"))
        self.assertEqual(self.submit(second).location, result.location)
        self.assertEqual(self.submit(third).status_code, 303)
        self.assertEqual(self.saved(third), (self.second, "region_round_robin", "India"))
        self.assertEqual(self.submit(fourth).status_code, 303)
        self.assertEqual(self.saved(fourth)[0], self.ae)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM audit_log WHERE action='handoff_created'").fetchone()[0], 4)

    def test_regions_rotate_independently_and_inactive_members_are_skipped(self):
        with closing(connect(self.database)) as db, transaction(db):
            other_europe = self.add_ae(db, "EuropeTwo", "Europe")
        for n, (region, owner) in enumerate([("Europe", self.europe), ("India", self.ae),
                                             ("Europe", other_europe), ("India", self.ae)]):
            with closing(connect(self.database)) as db, transaction(db):
                db.execute("UPDATE accounts SET region=? WHERE id=?", (region,self.account))
                if n == 3:
                    db.execute("UPDATE users SET active=0 WHERE id=?", (self.second,))
            self.assertEqual(self.submit(self.people[n]).status_code, 303)
            self.assertEqual(self.saved(self.people[n]), (owner, "region_round_robin", region))

    def test_trimmed_case_insensitive_regions_share_one_rotation_cursor(self):
        from crm_core.handoffs import select_receiving_ae
        from handoff_store import SqlHandoffStore
        with closing(connect(self.database)) as db, transaction(db):
            store = SqlHandoffStore(db)
            first, reason = select_receiving_ae(store, None, " india ")
            self.assertEqual((first, reason), (self.ae, "region_round_robin"))
            store.set_last_regional_ae(" india ", first)
            second, reason = select_receiving_ae(store, None, "INDIA")
            self.assertEqual((second, reason), (self.second, "region_round_robin"))
            store.set_last_regional_ae("INDIA", second)
            third, _ = select_receiving_ae(store, None, "India")
            self.assertEqual(third, self.ae)

    def test_default_only_when_no_regional_match_and_never_a_stale_default(self):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE accounts SET region=NULL WHERE id=?", (self.account,))
            db.execute("INSERT INTO workflow_settings(key,value) VALUES ('handoff_default_ae_id',?)", (str(self.second),))
            self.add_ae(db, "Unknown", "Unknown")
        for i, region in enumerate((None, "US")):
            with closing(connect(self.database)) as db, transaction(db):
                db.execute("UPDATE accounts SET region=? WHERE id=?", (region,self.account))
            self.assertEqual(self.submit(self.people[i]).status_code, 303)
            self.assertEqual(self.saved(self.people[i]), (self.second, "default", region))
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET role='sdr' WHERE id=?", (self.second,))
        rejected = self.submit(self.people[2])
        self.assertEqual(rejected.status_code, 400)
        self.assertIn(b"default AE", rejected.data)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET role='ae' WHERE id=?", (self.second,))
            db.execute("DELETE FROM hubspot_ae_mappings WHERE user_id=?", (self.second,))
        unmapped = self.submit(self.people[3])
        self.assertEqual(unmapped.status_code, 400)
        self.assertIn(b"default AE", unmapped.data)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM handoffs").fetchone()[0], 2)

    def test_bad_suggestion_is_rejected_even_when_region_can_route(self):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET active=0 WHERE id=?", (self.europe,))
        for invalid in (self.europe, self.owner, "typo", -1):
            with self.subTest(ae=invalid):
                self.assertEqual(self.submit(self.manual, invalid).status_code, 400)
        self.assertEqual(self.submit(self.manual).status_code, 303)
        self.assertEqual(self.saved(self.manual)[0], self.ae)

    def test_audit_failure_rolls_back_enrollment_and_rotation(self):
        with patch("handoff_store.audit", side_effect=RuntimeError("audit unavailable")):
            with self.assertRaisesRegex(RuntimeError, "audit unavailable"):
                self.submit(self.people[0])
        self.assertEqual(self.submit(self.people[1]).status_code, 303)
        self.assertEqual(self.saved(self.people[1])[0], self.ae)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM hubspot_deliveries").fetchone()[0], 1)

    def test_concurrent_distinct_handoffs_take_distinct_turns(self):
        with closing(connect(self.database)) as db, transaction(db):
            # A second positive on this already-positive account doesn't change its stage revision.
            db.execute("UPDATE account_work SET stage='positive' WHERE account_id=?", (self.account,))
        clients = (self.rep, self.login("riya"))
        forms = [{**self.values(client.get(self.account_url), person), "ae_id": ""}
                 for client, person in zip(clients, self.people)]
        ready = Barrier(2)
        def submit(i):
            ready.wait(timeout=15)
            return clients[i].post(self.action, data=forms[i]).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(submit, (0,1))), [303,303])
        self.assertEqual({self.saved(person)[0] for person in self.people[:2]}, {self.ae,self.second})


@unittest.skipUnless(fixture.TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresInitialRoutingTest(fixture.PostgresDatabase, InitialRoutingTest):
    pass
