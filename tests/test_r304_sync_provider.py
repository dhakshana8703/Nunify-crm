"""HTTP wire contract tests for the R3-04 HubSpot inbound suppression adapter."""
import unittest

from crm_core.hubspot_delivery import SafeHubSpotFailure
from hubspot_sync_provider import HubSpotInboundProvider
from test_r302_delivery_provider import KEY, PORTAL, ScriptedHubSpot


class HubSpotSyncProviderTest(unittest.TestCase):
    def test_verifies_portal_and_paginates_customers_and_open_deal_companies(self):
        remote = ScriptedHubSpot()
        remote.script = [
            ("POST", "/companies/search", (200, {
                "results": [{"id": "10", "properties": {"domain": "cust1.example"}}],
                "paging": {"next": {"after": "c2"}},
            })),
            ("POST", "/companies/search", (200, {
                "results": [{"id": "11", "properties": {"domain": "cust2.example"}}],
            })),
            ("POST", "/deals/search", (200, {
                "results": [{"id": "50"}],
                "paging": {"next": {"after": "d2"}},
            })),
            ("POST", "/deals/search", (200, {
                "results": [{"id": "51"}],
            })),
            ("GET", "/deals/50/associations/companies", (200, {
                "results": [{"toObjectId": "20"}],
            })),
            ("GET", "/deals/51/associations/companies", (200, {
                "results": [{"toObjectId": "20"}, {"toObjectId": "21"}],
            })),
            ("POST", "/companies/batch/read", (200, {
                "status": "COMPLETE",
                "results": [
                    {"id": "20", "properties": {"domain": "deal1.example"}},
                    {"id": "21", "properties": {"domain": "deal2.example"}},
                ],
            })),
        ]
        with HubSpotInboundProvider(remote).session(KEY, PORTAL) as gateway:
            self.assertEqual(gateway.customer_domains(), ["cust1.example", "cust2.example"])
            self.assertEqual(gateway.open_deal_domains(), ["deal1.example", "deal2.example"])
        self.assertFalse(remote.script)
        self.assertEqual(remote.payloads[0][3]["filterGroups"][0]["filters"][0],
                         {"propertyName": "lifecyclestage", "operator": "EQ", "value": "customer"})
        self.assertEqual(remote.payloads[2][3]["filterGroups"][0]["filters"][0],
                         {"propertyName": "hs_is_closed", "operator": "EQ", "value": "false"})

    def test_cursor_loop_and_wrong_portal_fail_safely_without_leaking_key(self):
        remote = ScriptedHubSpot()
        remote.script = [
            ("POST", "/companies/search", (200, {
                "results": [{"id": "10", "properties": {"domain": "cust.example"}}],
                "paging": {"next": {"after": "same"}},
            })),
            ("POST", "/companies/search", (200, {
                "results": [{"id": "11", "properties": {"domain": "cust2.example"}}],
                "paging": {"next": {"after": "same"}},
            })),
        ]
        with self.assertRaises(SafeHubSpotFailure) as failure:
            with HubSpotInboundProvider(remote).session(KEY, PORTAL) as gateway:
                gateway.customer_domains()
        self.assertNotIn(KEY, str(failure.exception))

        wrong_portal = ScriptedHubSpot()
        with self.assertRaises(SafeHubSpotFailure) as identity_err:
            with HubSpotInboundProvider(wrong_portal).session(KEY, "100"):
                pass
        self.assertEqual(identity_err.exception.code, "identity")
