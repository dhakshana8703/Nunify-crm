"""R3-02 delivery wire contract exercised against an offline HTTP transport."""

import unittest

from test_r301_provider import OfflineHubSpot, IDENTITY, KEY, PORTAL

from hubspot_delivery_provider import HubSpotDeliveryProvider
from crm_core.hubspot_delivery import AmbiguousHubSpotWrite, SafeHubSpotFailure


OBJECTS = "/crm/objects/2026-09"
MARKER = "[nunify:handoff:17:note]"


class ScriptedHubSpot(OfflineHubSpot):
    def __init__(self):
        super().__init__()
        self.script = []
        self.payloads = []

    def respond(self, method, path, query, data):
        if path == IDENTITY:
            return super().respond(method, path, query, data)
        self.payloads.append((method, path, query, data))
        expected_method, suffix, response = self.script.pop(0)
        assert (method, path) == (expected_method, OBJECTS + suffix), (method, path)
        if isinstance(response, Exception):
            raise response
        return response


class HubSpotDeliveryProviderTest(unittest.TestCase):
    def setUp(self):
        self.remote = ScriptedHubSpot()
        self.provider = HubSpotDeliveryProvider(self.remote)

    def session(self):
        return self.provider.session(KEY, PORTAL)

    def test_identity_required_before_any_object_access(self):
        for identity in ({"portalId": 1, "accountType": "DEVELOPER_TEST"},
                         {"portalId": int(PORTAL), "accountType": "STANDARD"}):
            self.remote.identity = identity
            with self.assertRaises(SafeHubSpotFailure):
                with self.session():
                    self.fail("Provider exposed an unverified session")
        self.assertEqual(self.remote.requests, [("GET", IDENTITY)] * 2)

    def test_exact_searches_and_multiple_company_matches(self):
        self.remote.script = [
            ("POST", "/companies/search", (200, {"total": 0, "results": []})),
            ("POST", "/contacts/search", (200, {"total": 1, "results": [{"id": "42"}]})),
            ("POST", "/deals/search", (200, {"total": 1, "results": [{"id": "53"}]})),
            ("POST", "/companies/search", (200, {"total": 2, "results": [{"id": "3"}, {"id": "5"}]})),
        ]
        with self.session() as api:
            self.assertIsNone(api.find_company("trial.example"))
            self.assertEqual(api.find_contact("rep@trial.example"), "42")
            self.assertEqual(api.find_deal("nunify:17"), "53")
            with self.assertRaises(SafeHubSpotFailure):
                api.find_company("trial.example")
        filters = [row[3]["filterGroups"][0]["filters"] for row in self.remote.payloads]
        self.assertEqual(filters[:3], [[{"propertyName": prop, "operator": "EQ", "value": value}]
                                      for prop, value in (("domain", "trial.example"),
                                                          ("email", "rep@trial.example"),
                                                          ("outbound_tool_id", "nunify:17"))])

    def test_scan_associated_deals_across_pages_and_all_pipelines(self):
        path = "/companies/8/associations/deals"
        self.remote.script = [
            ("GET", path, (200, {"results": [{"toObjectId": 1}], "paging": {
                "next": {"after": "a & b", "link": "https://example.invalid/never-follow"}}})),
            ("GET", path, (200, {"results": [{"toObjectId": 2}]})),
            ("POST", "/deals/batch/read", (200, {"status": "COMPLETE", "results": [
                {"id": "2", "properties": {"hs_is_closed": "false"}},
                {"id": "1", "properties": {"hs_is_closed": "true"}}]})),
        ]
        with self.session() as api:
            self.assertEqual(api.open_deals("8"), ["2"])
        self.assertEqual(self.remote.payloads[1][2]["after"], ["a & b"])

    def test_incomplete_deal_reads_cannot_be_treated_as_no_open_deals(self):
        for batch in ({"status": "PENDING", "results": []},
                      {"status": "COMPLETE", "results": []},
                      {"status": "COMPLETE", "results": [{"id": "1", "properties": {}}]}):
            self.remote.script = [
                ("GET", "/companies/8/associations/deals", (200, {"results": [{"toObjectId": 1}]})),
                ("POST", "/deals/batch/read", (200, batch))]
            with self.session() as api, self.assertRaises(SafeHubSpotFailure):
                api.open_deals("8")

    def test_known_deal_missing_from_forward_index_is_checked_by_id_and_reverse_link(self):
        self.remote.script = [
            ("GET", "/companies/8/associations/deals", (200, {"results": []})),
            ("GET", "/deals/10", (200, {"id":"10","properties":{"hs_is_closed":"false"}})),
            ("GET", "/deals/10/associations/companies", (200, {"results":[{"toObjectId":8}]})),
            ("GET", "/deals/20", (200, {"id":"20","properties":{"hs_is_closed":"true"}})),
            ("GET", "/deals/31", (404, {})),
        ]
        with self.session() as api:
            self.assertEqual(api.open_deals("8", known_deal_ids=("31","20","10","10")), ["10"])

    def test_known_open_deal_with_missing_or_mismatched_reverse_link_stops(self):
        for links in ([], [{"toObjectId":99}]):
            self.remote.script = [
                ("GET", "/companies/8/associations/deals", (200, {"results": []})),
                ("GET", "/deals/10", (200, {"id":"10","properties":{"hs_is_closed":"false"}})),
                ("GET", "/deals/10/associations/companies", (200, {"results":links})),
            ]
            with self.session() as api, self.assertRaises(SafeHubSpotFailure):
                api.open_deals("8", known_deal_ids=("10",))

    def test_reconcile_note_and_meeting_by_exact_marker(self):
        for kind, field in (("notes", "hs_note_body"), ("meetings", "hs_meeting_body")):
            self.remote.script = [
                ("GET", "/deals/8/associations/" + kind, (200, {"results": [{"toObjectId": 1},
                                                                              {"toObjectId": 2}]})),
                ("POST", "/" + kind + "/batch/read", (200, {"status": "COMPLETE", "results": [
                    {"id": "1", "properties": {field: "different handoff"}},
                    {"id": "2", "properties": {field: "Demo<br>" + MARKER}}]}))]
            with self.session() as api:
                self.assertEqual(api.find_engagement(kind, "8", MARKER), "2")

    def test_create_includes_directional_associations_and_associate_is_idempotent_put(self):
        self.remote.script = [
            ("POST", "/notes", (201, {"id": "99"})),
            ("POST", "/meetings", (201, {"id": "100"})),
            ("PATCH", "/companies/35", (200, {"id": "35"})),
            ("PUT", "/contacts/1/associations/default/companies/35", (200, {}))]
        with self.session() as api:
            for kind, expected in (("notes", "99"), ("meetings", "100")):
                self.assertEqual(api.create(kind, {"hs_timestamp": "2026-12-10T00:00:00Z"},
                                            [("deals", "2")]), expected)
            api.update("companies", "35", {"outbound_play": "Demo"})
            api.associate("contacts", "1", "companies", "35")
        for row, assoc_type in zip(self.remote.payloads, (214, 212)):
            self.assertEqual(row[3]["associations"], [{"to": {"id": "2"}, "types": [
                {"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": assoc_type}]}])

    def test_create_timeout_server_failure_and_incomplete_success_are_uncertain(self):
        for result in (OSError("private input"), (502, {"private": KEY}), (204, b""),
                       (201, b"unreadable"), (201, {}), (201, {"id": "../redirect"})):
            self.remote.script = [("POST", "/deals", result)]
            with self.session() as api, self.assertRaises(AmbiguousHubSpotWrite) as error:
                api.create("deals", {"dealname": "Demo"})
            self.assertNotIn(KEY, str(error.exception))
            self.assertNotIn("private", str(error.exception))
        self.assertEqual(sum(method == "POST" for method, _ in self.remote.requests), 6)

    def test_default_association_accepts_empty_acknowledgement_only_for_links(self):
        self.remote.script = [
            ("PUT", "/deals/1/associations/default/companies/2", (204, b"")),
            ("POST", "/companies/search", (204, b"")),
        ]
        with self.session() as api:
            api.associate("deals", "1", "companies", "2")
            with self.assertRaises(SafeHubSpotFailure):
                api.find_company("example.test")

    def test_rejected_create_is_definite_and_errors_are_sanitized(self):
        for status in (400, 401, 403, 429):
            self.remote.script = [("POST", "/contacts", (status, {"providerError": KEY}))]
            with self.session() as api, self.assertRaises(SafeHubSpotFailure) as error:
                api.create("contacts", {"email": "rep@trial.example"})
            self.assertNotIsInstance(error.exception, AmbiguousHubSpotWrite)
            self.assertNotIn(KEY, str(error.exception))

    def test_unsupported_objects_and_unsafe_ids_never_reach_transport(self):
        with self.session() as api:
            for call in (lambda: api.update("companies", "5?token=x", {}),
                         lambda: api.create("tickets", {}),
                         lambda: api.associate("contacts", "1", "deals", "../9"),
                         lambda: api.find_engagement("emails", "1", MARKER)):
                with self.assertRaises(SafeHubSpotFailure):
                    call()
        self.assertEqual(self.remote.requests, [("GET", IDENTITY)])
