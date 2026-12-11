"""R3-03 explicit AE changes on pure core ports, SQLite, PostgreSQL and the offline HTTP adapter."""
from contextlib import closing, contextmanager, nullcontext
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

from crm_store import connect
from crm_core.handoff_reroute import reroute_handoff
from crm_core.handoffs import HandoffConflict, HandoffMissing, HandoffRestricted, InvalidHandoff
from crm_core.hubspot_delivery import SafeHubSpotFailure
from hubspot_delivery_provider import HubSpotDeliveryProvider
import test_r208_contact_handoff as fixtures
import test_r302_handoff_store as delivery
from test_r302_delivery_provider import ScriptedHubSpot, KEY, PORTAL
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


class PureRerouteStore:
    def __init__(self, *, staff=True, blocked=False, deal_id="90", company_id="80", portal="99",
                 owner_id="101", enrolled=True, state="synced", version=0, busy=False):
        self.staff_ok = staff
        self.is_blocked = blocked
        self.owner_id = owner_id
        self.busy_flag = busy
        self.row = {
            "id": 5, "ae_id": 10, "account_id": 1, "person_id": 2, "archived": False,
            "deal_id": deal_id, "final_deal": deal_id, "company_id": company_id,
            "portal": portal, "configured_portal": portal, "enrolled": enrolled,
            "unknown_deal": False, "state": state, "version": version,
        }
        self.events = []

    def atomic(self):
        return nullcontext()

    def staff(self, actor_id):
        return self.staff_ok

    def record(self, handoff_id):
        return dict(self.row) if handoff_id == 5 else None

    def target(self, ae_id):
        return {"id": ae_id, "owner_id": self.owner_id} if ae_id in (10, 20) else None

    def blocked(self, account_id, person_id):
        return self.is_blocked

    def busy(self, record, at):
        return self.busy_flag

    def decide(self, record, actor_id, ae_id, state, at):
        self.row["ae_id"] = ae_id
        self.row["version"] += 1
        self.row["state"] = state
        self.events.append(("decide", actor_id, ae_id, state))

    def claim(self, handoff_id, token, until):
        self.row["state"] = "syncing"
        self.events.append(("claim", token))

    def settle(self, handoff_id, token, error, at):
        self.row["state"] = "failed" if error else "synced"
        self.events.append(("settle", error))

    def credentials(self):
        return "synthetic-key"


class PureOwnerProvider:
    def __init__(self, *, fail=None):
        self.fail = fail
        self.calls = []

    @contextmanager
    def session(self, key, portal):
        yield self

    def set_deal_owner(self, deal_id, company_id, owner_id):
        if self.fail is not None:
            raise self.fail
        self.calls.append((deal_id, company_id, owner_id))


class RerouteCoreBoundaryTest(unittest.TestCase):
    def test_reroute_decides_local_and_remote_transitions_without_sql_or_flask(self):
        store = PureRerouteStore(deal_id=None, enrolled=True, state=None)
        provider = PureOwnerProvider()
        self.assertEqual(reroute_handoff(
            store, provider, "99", handoff_id=5, actor_id=1, ae_id=20,
            expected_ae_id=10, expected_version=0, clock=lambda: fixtures.NOW,
        ), "changed")
        self.assertEqual(provider.calls, [])
        self.assertEqual(store.events, [("decide", 1, 20, "waiting")])

        store.row.update(deal_id="90", final_deal="90")
        self.assertEqual(reroute_handoff(
            store, provider, "99", handoff_id=5, actor_id=1, ae_id=20,
            expected_ae_id=20, expected_version=1, clock=lambda: fixtures.NOW,
        ), "unchanged")
        self.assertEqual(reroute_handoff(
            store, provider, "99", handoff_id=5, actor_id=1, ae_id=10,
            expected_ae_id=20, expected_version=1, clock=lambda: fixtures.NOW,
        ), "synced")
        self.assertEqual(provider.calls, [("90", "80", "101")])
        self.assertEqual(store.row["state"], "synced")

    def test_reroute_guards_and_safe_failure_run_without_sql_or_flask(self):
        with self.assertRaises(HandoffRestricted):
            reroute_handoff(PureRerouteStore(staff=False), PureOwnerProvider(), "99", handoff_id=5,
                            actor_id=1, ae_id=20, expected_ae_id=10, expected_version=0, clock=lambda: fixtures.NOW)
        with self.assertRaises(HandoffMissing):
            reroute_handoff(PureRerouteStore(), PureOwnerProvider(), "99", handoff_id=999,
                            actor_id=1, ae_id=20, expected_ae_id=10, expected_version=0, clock=lambda: fixtures.NOW)
        store = PureRerouteStore()
        provider = PureOwnerProvider(fail=SafeHubSpotFailure("rate_limit"))
        self.assertEqual(reroute_handoff(
            store, provider, "99", handoff_id=5, actor_id=1, ae_id=20,
            expected_ae_id=10, expected_version=0, clock=lambda: fixtures.NOW,
        ), "failed")
        self.assertEqual((store.row["ae_id"], store.row["state"]), (20, "failed"))


class DealOwnerHttp(unittest.TestCase):
    def test_confirmed_company_and_get_patch_get_of_exact_deal_only(self):
        remote = ScriptedHubSpot()
        remote.script = [
            ("GET", "/deals/90/associations/companies", (200, {"results":[{"toObjectId":80}]})),
            ("GET", "/deals/90", (200, {"id":"90","properties":{"hubspot_owner_id":"100"}})),
            ("PATCH", "/deals/90", (200, {"id":"90"})),
            ("GET", "/deals/90", (200, {"id":"90","properties":{"hubspot_owner_id":"101"}})),
        ]
        with HubSpotDeliveryProvider(remote).session(KEY, PORTAL) as api:
            api.set_deal_owner("90", "80", "101")
        self.assertEqual(remote.payloads[2][3], {"properties":{"hubspot_owner_id":"101"}})
        self.assertFalse(remote.script)

    def test_reconcile_accepted_update_and_refuse_wrong_association(self):
        remote = ScriptedHubSpot()
        remote.script = [
            ("GET", "/deals/90/associations/companies", (200, {"results":[{"toObjectId":80}]})),
            ("GET", "/deals/90", (200, {"id":"90","properties":{"hubspot_owner_id":"101"}})),
            ("GET", "/deals/90/associations/companies", (200, {"results":[{"toObjectId":82}]})),
        ]
        with HubSpotDeliveryProvider(remote).session(KEY, PORTAL) as api:
            api.set_deal_owner("90","80","101")
            with self.assertRaises(SafeHubSpotFailure):
                api.set_deal_owner("90","80","101")
        self.assertTrue(all(method=="GET" for method,path,query,data in remote.payloads))


class RerouteDatabase(unittest.TestCase):
    database_target = fixtures.ContactHandoffTest.database_target
    clean_directory = staticmethod(fixtures.ContactHandoffTest.clean_directory)
    add_person = fixtures.ContactHandoffTest.add_person
    login = fixtures.ContactHandoffTest.login
    fields = fixtures.ContactHandoffTest.fields
    submit = delivery.HandoffDeliveryTest.submit
    configure = delivery.HandoffDeliveryTest.configure

    def setUp(self):
        fixtures.ContactHandoffTest.setUp(self)
        self.db = self.enterContext(closing(connect(self.database)))
        with transaction(self.db):
            self.staff = self.db.execute("SELECT id FROM users WHERE role='manager'").fetchone()[0]
            self.db.execute(
                "INSERT INTO users(name,email,role,password_hash,timezone) VALUES ('Second AE','second-ae@example.test','ae','unused','UTC')"
            )
            self.next_ae = self.db.execute("SELECT id FROM users WHERE email='second-ae@example.test'").fetchone()[0]

    def route(self, hid, target=None, *, version=0, current=None, actor=None, portal="99"):
        from crm_core.handoff_reroute import reroute_handoff
        from handoff_reroute_store import SqlHandoffRerouteStore
        return reroute_handoff(SqlHandoffRerouteStore(self.db), self.provider, portal, handoff_id=hid,
                               actor_id=actor or self.staff, ae_id=target or self.next_ae,
                               expected_ae_id=current or self.ae, expected_version=version, clock=lambda: fixtures.NOW)

    def handoff(self):
        return int(self.submit().rsplit("/",1)[1])

    def test_before_push_reassigns_and_replayed_or_unauthorized_forms_do_not_rewrite(self):
        self.provider = None
        hid = self.handoff()
        for actor in (self.owner,self.ae):
            with self.assertRaises(HandoffRestricted):
                self.route(hid,actor=actor)
        with self.assertRaises(InvalidHandoff):
            self.route(hid,target=self.owner)
        self.assertEqual(self.route(hid),"changed")
        self.assertEqual(self.route(hid),"unchanged")
        ae, raw = self.db.execute("SELECT ae_id,payload FROM handoffs WHERE id=?", (hid,)).fetchone()
        self.assertEqual((ae,json.loads(raw)["ae_id"]),(self.next_ae,self.next_ae))
        self.assertEqual(self.route(hid,target=self.ae,version=1,current=self.next_ae),"changed")
        with self.assertRaises(HandoffConflict):
            self.route(hid)
        decisions=self.db.execute("""SELECT user_id,"before","after" FROM audit_log WHERE action='handoff_rerouted' ORDER BY id""").fetchall()
        self.assertEqual(len(decisions),2)
        who,before,after=decisions[0]
        self.assertEqual((who,(json.loads(before) if isinstance(before,str) else before)["ae_id"],
                          (json.loads(after) if isinstance(after,str) else after)["ae_id"]),
                         (self.staff,self.ae,self.next_ae))

    def test_legacy_handoff_reroute_never_enrolls_historical_delivery(self):
        self.provider = None
        hid=self.handoff()
        with transaction(self.db):
            self.db.execute("DELETE FROM hubspot_deliveries WHERE handoff_id=?", (hid,))
        self.assertEqual(self.route(hid),"changed")
        self.assertEqual(self.db.execute("SELECT count(*) FROM hubspot_deliveries").fetchone()[0],0)
        self.assertEqual(self.db.execute("SELECT state FROM handoff_reroutes").fetchone()[0],"local")

    def configured(self):
        self.provider = self.configure()
        with transaction(self.db):
            self.db.execute("INSERT INTO hubspot_ae_mappings(user_id,owner_id,region) VALUES (?,?,?)",
                            (self.next_ae,"101","India"))

    def test_post_push_failure_and_retry_confirm_existing_deal_without_new_records(self):
        self.configured()
        hid=self.handoff()
        deal=self.db.execute("SELECT hubspot_deal_id FROM handoffs WHERE id=?",(hid,)).fetchone()[0]
        writes=list(self.provider.writes)
        with patch.object(self.provider,"set_deal_owner",create=True,side_effect=SafeHubSpotFailure("unavailable")):
            self.assertEqual(self.route(hid),"failed")
        self.assertEqual(tuple(self.db.execute("SELECT ae_id,hubspot_status,hubspot_deal_id FROM handoffs").fetchone()),
                         (self.next_ae,"pushed",deal))
        with patch.object(self.provider,"set_deal_owner",create=True) as transfer:
            self.assertEqual(self.route(hid,current=self.next_ae,version=1),"synced")
            self.assertEqual(transfer.call_args.args[::2],(deal,"101"))
            self.assertEqual(self.route(hid,current=self.next_ae,version=1),"unchanged")
            self.assertEqual(transfer.call_count,1)
        self.assertEqual(self.provider.writes,writes)

    def test_restricted_or_wrong_portal_and_unmapped_target_cannot_mutate_remote(self):
        self.configured()
        hid=self.handoff()
        with patch.object(self.provider,"set_deal_owner",create=True) as transfer:
            with self.assertRaises(InvalidHandoff):
                self.route(hid,portal="1000")
            with transaction(self.db):
                self.db.execute("UPDATE people SET do_not_contact=1 WHERE id=?",(self.manual,))
            with self.assertRaises(HandoffRestricted):
                self.route(hid)
            with transaction(self.db):
                self.db.execute("UPDATE people SET do_not_contact=0 WHERE id=?",(self.manual,))
                self.db.execute("DELETE FROM hubspot_ae_mappings WHERE user_id=?",(self.next_ae,))
            with self.assertRaises(InvalidHandoff):
                self.route(hid)
            transfer.assert_not_called()

    def test_partial_known_deal_updates_owner_and_unknown_deal_or_active_delivery_blocks(self):
        self.configured()
        self.provider.fail_for="notes"
        hid=self.handoff()
        d=self.db.execute("SELECT deal_id,company_id FROM hubspot_deliveries").fetchone()
        self.assertTrue(d[0])
        with patch.object(self.provider,"set_deal_owner",create=True) as transfer:
            self.assertEqual(self.route(hid),"synced")
            transfer.assert_called_once_with(d[0], d[1], "101")
        with transaction(self.db):
            self.db.execute("UPDATE hubspot_deliveries SET pending_create='deals', deal_id=NULL")
        with self.assertRaises(HandoffConflict):
            self.route(hid,target=self.ae,current=self.next_ae,version=1)
        with transaction(self.db):
            self.db.execute("UPDATE hubspot_deliveries SET pending_create=NULL,lease_token='active',lease_until=?",
                            ((fixtures.NOW+timedelta(minutes=1)).isoformat(),))
        with self.assertRaises(HandoffConflict):
            self.route(hid,target=self.ae,current=self.next_ae,version=1)

    def submit_person(self, person_id):
        data = fixtures.ContactHandoffTest.values(self, self.rep.get(self.account_url), person_id)
        response = self.rep.post(self.action, data=data)
        self.assertEqual(response.status_code, 303)
        return int(response.location.rsplit("/", 1)[1])

    def test_two_handoffs_sharing_a_deal_serialize_owner_changes(self):
        self.configured()
        first_hid = self.handoff()
        deal = self.db.execute("SELECT hubspot_deal_id FROM handoffs WHERE id=?", (first_hid,)).fetchone()[0]
        with transaction(self.db):
            second_person = self.add_person(self.db, "Second Buyer", "second-buyer@example.test", "manual")
        self.provider.opens = [deal]
        second_hid = self.submit_person(second_person)
        self.assertEqual(self.db.execute("SELECT hubspot_deal_id FROM handoffs WHERE id=?", (second_hid,)).fetchone()[0], deal)

        with patch.object(self.provider, "set_deal_owner", create=True, side_effect=SafeHubSpotFailure("rate_limit")):
            self.assertEqual(self.route(first_hid), "failed")
        with patch.object(self.provider, "set_deal_owner", create=True) as transfer:
            with self.assertRaises(HandoffConflict):
                self.route(second_hid, target=self.next_ae)
            transfer.assert_not_called()

        with patch.object(self.provider, "set_deal_owner", create=True) as transfer:
            self.assertEqual(self.route(first_hid, current=self.next_ae, version=1), "synced")
            self.assertEqual(self.route(second_hid, target=self.next_ae), "synced")
            self.assertEqual(transfer.call_count, 2)
        rows = self.db.execute("SELECT id, ae_id, hubspot_deal_id FROM handoffs ORDER BY id").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(first_hid, self.next_ae, deal), (second_hid, self.next_ae, deal)])

    def test_pre_push_reroute_applies_to_reused_open_deal_on_delivery(self):
        self.configured()
        self.provider.opens = ["777"]
        self.provider.fail_for = "companies"
        self.provider.error = SafeHubSpotFailure("rate_limit")
        hid = self.handoff()
        self.assertEqual(self.route(hid), "changed")
        self.provider.fail_for = None
        admin_id = self.db.execute("SELECT id FROM users WHERE role='admin' AND active=1 ORDER BY id").fetchone()[0]
        with patch.object(self.provider, "set_deal_owner", create=True) as transfer:
            from crm_core.hubspot_delivery import HubSpotDelivery
            from hubspot_delivery_store import SqlHubSpotDeliveryStore
            result = HubSpotDelivery(SqlHubSpotDeliveryStore(self.db, actor_id=admin_id), self.provider,
                                     "99", clock=lambda: fixtures.NOW).push(hid, actor={"id": admin_id, "role": "admin"})
        self.assertEqual(result, "pushed")
        transfer.assert_called_once()
        self.assertEqual((transfer.call_args.args[0], transfer.call_args.args[2]), ("777", "101"))
        self.assertEqual(self.db.execute("SELECT state FROM handoff_reroutes WHERE handoff_id=?", (hid,)).fetchone()[0], "synced")


@unittest.skipUnless(TEST_URL,"Disposable PostgreSQL URL is required")
class PostgresRerouteDatabase(PostgresDatabase,RerouteDatabase):
    pass
