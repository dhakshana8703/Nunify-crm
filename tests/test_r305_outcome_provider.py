"""R3-05 deal snapshots through the HubSpot adapter's offline HTTP transport."""

from datetime import date
import unittest

from crm_core.hubspot_delivery import SafeHubSpotFailure
from hubspot_outcome_provider import HubSpotOutcomeProvider
from test_r302_delivery_provider import IDENTITY, KEY, PORTAL, ScriptedHubSpot


BATCH_PATH = "/0-3/batch/read"
PROPERTIES = {
    "dealstage", "amount", "deal_currency_code", "closedate",
    "hs_is_closed", "hs_is_closed_won", "hs_is_closed_lost",
}


def deal_row(identifier, **properties):
    return {"id": identifier, "archived": False, "properties": {
        "dealstage": "987654321",
        "hs_is_closed": "false", "hs_is_closed_won": "false", "hs_is_closed_lost": "false",
        **properties,
    }}


class HubSpotOutcomeProviderTest(unittest.TestCase):
    def setUp(self):
        self.remote = ScriptedHubSpot()
        self.provider = HubSpotOutcomeProvider(self.remote)

    def fetch(self, *ids):
        return self.provider.fetch_deals(KEY, PORTAL, ids)

    def test_no_linked_deals_means_no_requests(self):
        self.assertEqual(self.fetch(), {})
        self.assertEqual(self.remote.requests, [])

    def test_verified_portal_precedes_every_deal_request(self):
        for identity in ({"portalId": 1, "accountType": "DEVELOPER_TEST"},
                         {"portalId": int(PORTAL), "accountType": "STANDARD"}):
            with self.subTest(identity=identity):
                self.remote.identity = identity
                with self.assertRaises(SafeHubSpotFailure) as failure:
                    self.fetch("1")
                self.assertEqual(failure.exception.code, "identity")
        self.assertEqual(self.remote.requests, [("GET", IDENTITY)] * 2)

    def test_deduplicated_read_attributes_custom_stages_using_provider_flags(self):
        self.remote.script = [("POST", BATCH_PATH, (200, {"status": "COMPLETE", "results": [
            deal_row("3"),
            deal_row("1", amount="1234567890.1200", closedate="2026-09-11T23:30:00-02:00",
                     deal_currency_code="EUR", hs_is_closed="true", hs_is_closed_won="true"),
            deal_row("2", amount="0", closedate="1788652800000", hs_is_closed="true",
                     hs_is_closed_lost="true"),
        ]}))]

        deals = self.fetch("1", "2", "3", "1")

        body = self.remote.payloads[0][3]
        self.assertEqual(set(body["properties"]), PROPERTIES)
        self.assertEqual(body["inputs"], [{"id": identifier} for identifier in ("1", "2", "3")])
        self.assertEqual((deals["1"].deal_stage, deals["1"].outcome), ("987654321", "won"))
        self.assertEqual(deals["1"].amount, "1234567890.1200")
        self.assertEqual(deals["1"].currency, "EUR")
        self.assertEqual(deals["1"].close_date, date(2026, 9, 12))
        self.assertEqual(deals["2"].outcome, "lost")
        self.assertEqual(deals["2"].amount, "0")
        self.assertEqual(deals["2"].close_date, date(2026, 9, 6))
        self.assertEqual(deals["3"].outcome, "open")
        self.assertIsNone(deals["3"].amount)
        self.assertIsNone(deals["3"].currency)
        self.assertIsNone(deals["3"].close_date)

    def test_chunks_at_hubspot_limit_and_verifies_once(self):
        identifiers = tuple(map(str, range(1, 102)))
        self.remote.script = [("POST", BATCH_PATH, (200, {"status": "COMPLETE", "results": [
            deal_row(identifier) for identifier in group
        ]})) for group in (identifiers[:100], identifiers[100:])]

        self.assertEqual(set(self.fetch(*identifiers)), set(identifiers))
        self.assertEqual([len(request[3]["inputs"]) for request in self.remote.payloads], [100, 1])
        self.assertEqual(self.remote.requests.count(("GET", IDENTITY)), 1)

    def test_missing_batch_ids_are_checked_and_archived_or_deleted_deals_are_omitted(self):
        self.remote.script = [
            ("POST", BATCH_PATH, (200, {"status": "COMPLETE", "results": [
                {"id": "1", "archived": True}, deal_row("2"),
            ]})),
            ("GET", "/0-3/3", (404, {})),
            ("GET", "/0-3/4", (200, deal_row("4", closedate="2026-10-05"))),
        ]
        deals = self.fetch("1", "2", "3", "4")
        self.assertEqual(set(deals), {"2", "4"})
        self.assertEqual(deals["4"].close_date, date(2026, 10, 5))
        for request in self.remote.payloads[1:]:
            self.assertEqual(request[2]["archived"], ["false"])
            self.assertEqual(set(request[2]["properties"][0].split(",")), PROPERTIES)

    def test_explicit_not_found_batch_error_requires_id_readback(self):
        self.remote.script = [
            ("POST", BATCH_PATH, (207, {"status": "COMPLETE", "results": [deal_row("1")],
                                       "numErrors": 1, "errors": [{"category": "OBJECT_NOT_FOUND"}]})),
            ("GET", "/0-3/2", (404, {})),
        ]
        self.assertEqual(set(self.fetch("1", "2")), {"1"})

    def test_conflicting_flags_invalid_values_and_incomplete_results_fail_safely(self):
        malformed = (
            {"status": "PENDING", "results": []},
            {"status": "COMPLETE", "numErrors": 1, "results": [deal_row("1")]},
            {"status": "COMPLETE", "errors": [{"category": "INTERNAL_ERROR"}], "results": [deal_row("1")]},
            {"status": "COMPLETE", "results": [deal_row("9")]},
            {"status": "COMPLETE", "results": [deal_row("1"), deal_row("1")]},
            {"status": "COMPLETE", "results": [deal_row("1", hs_is_closed_lost="true")]},
            {"status": "COMPLETE", "results": [deal_row("1", hs_is_closed="true",
                                                        hs_is_closed_won="true", hs_is_closed_lost="true")]},
            {"status": "COMPLETE", "results": [deal_row("1", hs_is_closed_won=None)]},
            {"status": "COMPLETE", "results": [deal_row("1", dealstage="")]},
            {"status": "COMPLETE", "results": [deal_row("1", amount="NaN")]},
            {"status": "COMPLETE", "results": [deal_row("1", amount="9_001")]},
            {"status": "COMPLETE", "results": [deal_row("1", closedate="2026-02-30")]},
        )
        for body in malformed:
            with self.subTest(body=body):
                self.remote.script = [("POST", BATCH_PATH, (200, body))]
                with self.assertRaises(SafeHubSpotFailure) as failure:
                    self.fetch("1")
                self.assertEqual(failure.exception.code, "unavailable")

    def test_no_remote_error_payload_in_failure_and_no_partial_result(self):
        for status, code in ((401, "authentication"), (403, "scope"), (429, "rate_limit"), (503, "unavailable")):
            with self.subTest(status=status):
                self.remote.script = [
                    ("POST", BATCH_PATH, (200, {"status": "COMPLETE", "results": [deal_row("1")]})),
                    ("GET", "/0-3/2", (status, {"message": KEY + " private response"})),
                ]
                with self.assertRaises(SafeHubSpotFailure) as failure:
                    self.fetch("1", "2")
                self.assertEqual(failure.exception.code, code)
                self.assertNotIn(KEY, str(failure.exception))
                self.assertNotIn("private response", str(failure.exception))

    def test_changed_hubspot_identity_or_invalid_local_deal_id_cannot_be_attributed(self):
        with self.assertRaises(SafeHubSpotFailure):
            self.fetch("1?archived=true")
        self.assertEqual(self.remote.requests, [])
        self.remote.script = [
            ("POST", BATCH_PATH, (200, {"status": "COMPLETE", "results": []})),
            ("GET", "/0-3/1", (200, deal_row("17"))),
        ]
        with self.assertRaises(SafeHubSpotFailure):
            self.fetch("1")
