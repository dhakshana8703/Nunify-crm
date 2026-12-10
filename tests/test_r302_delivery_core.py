import unittest
from collections import Counter
from contextlib import contextmanager

from crm_core.hubspot_delivery import (
    AmbiguousHubSpotWrite, DeliveryBusy, HubSpotDelivery, SafeHubSpotFailure,
)


ADMIN = {"id": 9, "role": "admin", "active": True}


class Store:
    def __init__(self):
        self.row = dict(
            handoff_id=11, account_id=7, person_id=5, company_name="Synthetic Demo",
            domain="demo.example", contact_email="Synthetic@Demo.Example", contact_name="Demo Person",
            account_type="Association", source="Directory", play="Conference", platform="Cvent",
            sdr_name="Demo SDR", owner_id="91", pipeline_id="pipeline", stage_id="stage",
            deal_template="{account} - Outbound - {type}", delivery_key="fixture123", portal_id="99",
            outcome="meeting_booked", meeting_at="2026-12-12T15:30:00+05:30",
            created_at="2026-12-10T12:00:00+00:00", context="Context <safely>",
            next_step="Review options", signals=["Registration platform", "Current event"],
            activities=[f"Touch {i:02d}" for i in range(12)], blocked=False,
        )
        self.state = "pending"
        self.claimed = False
        self.errors = []
        self.history = []

    def claim(self, handoff_id, token, at, *, retry):
        if self.claimed:
            raise DeliveryBusy()
        if handoff_id != 11 or self.state == "pushed" or (self.state == "failed" and not retry):
            return None
        self.claimed = True
        return dict(self.row)

    def credentials(self):
        return "synthetic-test-value"

    def checkpoint(self, handoff_id, token, at, **fields):
        self.row.update(fields)
        self.history.append(fields)

    def fail(self, handoff_id, token, at, code, message):
        self.errors.append((code, message))
        self.state = "failed"
        self.claimed = False

    def finish(self, handoff_id, token, at):
        self.state = "pushed"
        self.claimed = False


class Provider:
    def __init__(self):
        self.writes = []
        self.updates = []
        self.associations = set()
        self.found = {}
        self.opens = []
        self.fail_for = None
        self.error = None
        self.hidden = False
        self.verified = 0

    @contextmanager
    def session(self, key, expected_account_id):
        if expected_account_id != "99":
            raise SafeHubSpotFailure("identity")
        self.verified += 1
        yield self

    def find_company(self, domain):
        return self.found.get(("companies", domain))

    def find_contact(self, email):
        return self.found.get(("contacts", email))

    def find_deal(self, marker):
        return self.found.get(("deals", marker))

    def open_deals(self, company_id, *, known_deal_ids=()):
        return self.opens

    def find_engagement(self, kind, deal_id, marker):
        if not self.hidden:
            for item_kind, props, links, remote_id in self.writes:
                if kind == item_kind and ("deals", deal_id) in links and marker in str(props):
                    return remote_id
        return None

    def create(self, kind, properties, associations=()):
        remote_id = str(len(self.writes) + 101)
        if self.fail_for == kind and not isinstance(self.error, AmbiguousHubSpotWrite):
            raise self.error
        self.writes.append((kind, properties, tuple(associations), remote_id))
        key = {"companies": "domain", "contacts": "email", "deals": "outbound_tool_id"}.get(kind)
        if key:
            self.found[kind, properties[key]] = remote_id
        if self.fail_for == kind:
            raise self.error
        return remote_id

    def update(self, kind, remote_id, properties):
        self.updates.append((kind, remote_id, properties))

    def associate(self, from_kind, from_id, to_kind, to_id):
        self.associations.add((from_kind, from_id, to_kind, to_id))


class HubSpotDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.provider = Provider()
        self.service = HubSpotDelivery(self.store, self.provider, "99")

    def kinds(self):
        return Counter(row[0] for row in self.provider.writes)

    def test_positive_creates_the_five_objects_once_with_full_handoff_context(self):
        self.assertEqual("pushed", self.service.push(11))
        self.service.push(11, actor=ADMIN)
        self.assertEqual(dict.fromkeys(("companies", "contacts", "deals", "notes", "meetings"), 1), self.kinds())
        company, contact, deal, note, meeting = self.provider.writes
        self.assertEqual("demo.example", company[1]["domain"])
        self.assertEqual("synthetic@demo.example", contact[1]["email"])
        self.assertIn(("contacts", contact[3], "companies", company[3]), self.provider.associations)
        self.assertEqual(("pipeline", "stage", "91", "Synthetic Demo - Outbound - Association"),
                         tuple(deal[1][k] for k in ("pipeline", "dealstage", "hubspot_owner_id", "dealname")))
        for kind, linked_id in (("companies", company[3]), ("contacts", contact[3])):
            self.assertTrue((kind, linked_id) in deal[2]
                            or ("deals", deal[3], kind, linked_id) in self.provider.associations)
        for text in ("Meeting booked", "Context &lt;safely&gt;", "Review options", "Registration platform", "Touch 09"):
            self.assertIn(text, note[1]["hs_note_body"])
        self.assertNotIn("Touch 10", note[1]["hs_note_body"])
        self.assertIn(("deals", deal[3]), note[2])
        self.assertIn(("deals", deal[3]), meeting[2])
        self.assertEqual("2026-12-12T10:00:00.000Z", meeting[1]["hs_meeting_start_time"])

    def test_matches_existing_company_contact_and_open_deal_without_overwriting_deal(self):
        self.store.row.update(outcome="pricing_requested", meeting_at=None)
        self.provider.found = {("companies", "demo.example"): "80", ("contacts", "synthetic@demo.example"): "81"}
        self.provider.opens = ["82"]
        self.assertEqual("pushed", self.service.push(11))
        self.assertEqual({"notes": 1}, self.kinds())
        self.assertTrue(self.store.row["existing_deal"])
        self.assertEqual("82", self.store.row["deal_id"])
        self.assertEqual("80", self.provider.updates[0][1])
        self.assertFalse(any(row[0] == "deals" for row in self.provider.updates))
        self.assertIn(("deals", "82", "contacts", "81"), self.provider.associations)

    def test_multiple_existing_deals_fail_without_creating_a_deal_or_engagement(self):
        self.provider.opens = ["81", "82"]
        self.assertEqual("failed", self.service.push(11))
        self.assertNotIn("deals", self.kinds())
        self.assertNotIn("notes", self.kinds())
        self.assertEqual("conflict", self.store.errors[-1][0])

    def test_provider_rejection_allows_safe_retry_at_every_create_step(self):
        for kind in ("companies", "contacts", "deals", "notes", "meetings"):
            with self.subTest(kind=kind):
                self.setUp()
                self.provider.fail_for = kind
                self.provider.error = SafeHubSpotFailure("rate_limit")
                self.assertEqual("failed", self.service.push(11))
                self.assertFalse(self.store.row.get("pending_create"))
                self.provider.fail_for = None
                self.assertEqual("pushed", self.service.push(11, actor=ADMIN))
                self.assertTrue(all(count == 1 for count in self.kinds().values()))

    def test_reconciles_accepted_writes_after_lost_response_at_every_step(self):
        for kind in ("companies", "contacts", "deals", "notes", "meetings"):
            with self.subTest(kind=kind):
                self.setUp()
                self.provider.fail_for = kind
                self.provider.error = AmbiguousHubSpotWrite()
                self.assertEqual("failed", self.service.push(11))
                self.assertEqual(kind, self.store.row["pending_create"])
                self.provider.fail_for = None
                self.assertEqual("pushed", self.service.push(11, actor=ADMIN))
                self.assertTrue(all(count == 1 for count in self.kinds().values()))

    def test_absent_marker_after_ambiguous_note_prevents_another_create(self):
        self.provider.fail_for = "notes"
        self.provider.error = AmbiguousHubSpotWrite()
        self.assertEqual("failed", self.service.push(11))
        self.provider.fail_for = None
        self.provider.hidden = True
        self.assertEqual("failed", self.service.push(11, actor=ADMIN))
        self.assertEqual(1, self.kinds()["notes"])
        self.assertEqual("notes", self.store.row["pending_create"])

    def test_guards_precede_remote_calls(self):
        for field, value in (("blocked", True), ("contact_email", ""), ("portal_id", "different"), ("owner_id", ""),
                             ("meeting_at", ""), ("domain", ""), ("stage_id", ""), ("deal_template", "{secret}")):
            with self.subTest(field=field):
                self.setUp()
                self.store.row[field] = value
                self.assertEqual("failed", self.service.push(11))
                self.assertEqual(0, self.provider.verified)

    def test_admin_only_retry_and_busy_or_historical_requests_make_no_remote_calls(self):
        for role in ("manager", "ae", "sdr"):
            with self.assertRaises(PermissionError):
                self.service.push(11, actor={"role": role, "active": True})
        with self.assertRaises(PermissionError):
            self.service.push(11, actor={"role": "admin", "active": False})
        self.assertEqual("ineligible", self.service.push(9))
        self.store.claimed = True
        self.assertEqual("busy", self.service.push(11))
        self.assertEqual(0, self.provider.verified)

    def test_unexpected_error_is_safe_and_leaves_the_uncertain_create_fenced(self):
        self.provider.fail_for = "contacts"
        self.provider.error = RuntimeError("SECRET-OR-PRIVATE-DATA")
        self.assertEqual("failed", self.service.push(11))
        self.assertNotIn("SECRET", str(self.store.errors))
        self.assertEqual("contacts", self.store.row["pending_create"])

    def test_normalized_domain_lookup_reuses_existing_parent_company(self):
        self.store.row["domain"] = "events.Synthetic.co.uk"
        self.provider.found["companies", "synthetic.co.uk"] = "501"
        self.assertEqual("pushed", self.service.push(11))
        self.assertNotIn("companies", self.kinds())
        self.assertEqual("501", self.store.row["company_id"])

    def test_losing_lease_at_create_intent_makes_no_remote_write(self):
        def lost(*args, **kwargs):
            raise DeliveryBusy()
        self.store.checkpoint = lost
        self.assertEqual("busy", self.service.push(11))
        self.assertEqual([], self.provider.writes)
        self.assertEqual([], self.store.errors)

    def test_crash_after_creating_deal_before_saving_id_recovers_by_marker(self):
        real_checkpoint = self.store.checkpoint

        def crash(*args, **fields):
            if fields.get("deal_id"):
                raise RuntimeError("simulated DB outage after HubSpot accepts deal")
            real_checkpoint(*args, **fields)

        self.store.checkpoint = crash
        self.assertEqual("failed", self.service.push(11))
        self.assertEqual("deals", self.store.row["pending_create"])
        self.store.checkpoint = real_checkpoint
        self.assertEqual("pushed", self.service.push(11, actor=ADMIN))
        self.assertEqual(1, self.kinds()["deals"])
        self.assertFalse(self.store.row.get("existing_deal"))

    def test_maximum_note_size_preserves_all_ten_activity_entries_and_recovery_marker(self):
        self.store.row["activities"] = [f"Touch {n}: " + "&" * 4000 for n in range(10)]
        self.assertEqual("pushed", self.service.push(11))
        note = next(props["hs_note_body"] for kind, props, _, _ in self.provider.writes if kind == "notes")
        self.assertLessEqual(len(note), 65536)
        for n in range(10):
            self.assertIn(f"Touch {n}:", note)
        self.assertIn("nunify-handoff-fixture123-note", note)
