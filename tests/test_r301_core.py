import unittest
from copy import deepcopy
from unittest.mock import Mock

from crm_core.hubspot import DEFAULT_DEAL_TEMPLATE, HubSpotSettings


class HubSpotSettingsTest(unittest.TestCase):
    def setUp(self):
        self.admin = {"id": 7, "role": "admin", "active": 1}
        self.store = Mock()
        self.provider = Mock()
        self.catalog = {
            "account_id": "321",
            "pipelines": [
                {"id": "p1", "label": "Sales", "stages": [{"id": "s1", "label": "Appointment"}]},
                {"id": "p2", "label": "Service", "stages": [{"id": "s2", "label": "Intake"}]},
            ],
            "owners": [{"id": "42", "label": "Test owner"}],
        }
        self.state = dict(self.catalog, revision=4, connected=True, pipeline_id="p1",
                          stage_id="s1", deal_template=DEFAULT_DEAL_TEMPLATE,
                          aes=[{"id": 12, "name": "AE A", "owner_id": "", "region": ""},
                               {"id": 13, "name": "AE B", "owner_id": "42", "region": "West"}])
        self.store.public_state.side_effect = lambda: deepcopy(self.state)
        self.store.stored_key.return_value = "fixture-service-key"
        self.provider.catalog.return_value = self.catalog
        self.service = HubSpotSettings(self.store, self.provider, "321")

    def test_permissions_precede_every_store_or_provider_call(self):
        for actor in [None, {"id": 1, "role": "admin", "active": 0}] + [
                {"id": 2, "role": role, "active": 1} for role in ("manager", "sdr", "ae")]:
            calls = [(self.service.state, ()), (self.service.connect, (4, "fixture", "now")),
                     (self.service.settings, (4, "p1", "s1", "Sales", "now")),
                     (self.service.mapping, (4, 12, "42", "North", "now")),
                     (self.service.properties, (4, "now"))]
            for action, args in calls:
                with self.subTest(action=action.__name__, actor=actor), self.assertRaises(PermissionError):
                    action(actor, *args)
        self.assertEqual((self.store.mock_calls, self.provider.mock_calls), ([], []))

    def test_connection_replacement_only_after_verified_discovery(self):
        self.service.connect(self.admin, 4, "new-key", "now")
        self.store.save_connection.assert_called_once_with(4, "new-key", self.catalog, 7, "now")
        self.provider.catalog.side_effect = ValueError("Connection failed.")
        with self.assertRaises(ValueError):
            self.service.connect(self.admin, 4, "invalid", "now")
        self.assertEqual(self.store.save_connection.call_count, 1)

    def test_blank_key_retests_existing_and_checks_revision(self):
        self.service.connect(self.admin, 4, "", "now")
        self.provider.catalog.assert_called_once_with("fixture-service-key", "321")
        for rev in (None, -1, 2):
            with self.assertRaises(ValueError):
                self.service.connect(self.admin, rev, "new", "now")
        self.assertEqual(self.provider.catalog.call_count, 1)

    def test_reject_wrong_identity_missing_vault_and_unconfigured_target(self):
        self.provider.catalog.return_value = dict(self.catalog, account_id="765")
        with self.assertRaises(ValueError):
            self.service.connect(self.admin, 4, "new-key", "now")
        self.store.require_vault.side_effect = ValueError("Encryption unavailable.")
        with self.assertRaises(ValueError):
            self.service.connect(self.admin, 4, "new-key", "now")
        self.assertEqual(self.provider.catalog.call_count, 1)
        service = HubSpotSettings(self.store, self.provider, "")
        with self.assertRaises(ValueError):
            service.properties(self.admin, 4, "now")
        self.provider.ensure_properties.assert_not_called()
        self.store.save_connection.assert_not_called()

    def test_stage_template_and_independent_mapping_are_validated(self):
        self.assertEqual(DEFAULT_DEAL_TEMPLATE, "{account} - Outbound - {type}")
        for pipeline, stage, template in [
                ("p2", "s1", "{account}"), ("p3", "s2", "{account}"), ("p1", "s1", ""),
                ("p1", "s1", "{unknown}"), ("p1", "s1", "{account"),
                ("p1", "s1", "{account.name}"), ("p1", "s1", "{type:>30}")]:
            with self.subTest(template=template, pair=(pipeline, stage)), self.assertRaises(ValueError):
                self.service.settings(self.admin, 4, pipeline, stage, template, "now")
        self.service.settings(self.admin, 4, "p2", "s2", "{type} / {account}", "now")
        self.store.save_settings.assert_called_once_with(4, "p2", "s2", "{type} / {account}",
                                                        {13: ("42", "West")}, 7, "now")
        for user_id, owner_id, region in [(99, "42", "East"), (12, "missing", "East"),
                                           (12, "", "East"), (12, "42", "")]:
            with self.subTest(user=user_id, owner=owner_id), self.assertRaises(ValueError):
                self.service.mapping(self.admin, 4, user_id, owner_id, region, "now")
        self.service.mapping(self.admin, 4, 13, "", "", "now")
        self.store.save_settings.assert_called_with(4, "p1", "s1", DEFAULT_DEAL_TEMPLATE, {}, 7, "now")
        self.service.mapping(self.admin, 4, 12, "42", " East ", "now")
        self.store.save_settings.assert_called_with(4, "p1", "s1", DEFAULT_DEAL_TEMPLATE,
                                                   {12: ("42", "East"), 13: ("42", "West")}, 7, "now")

    def test_stale_or_unconnected_requests_never_provision(self):
        for rev, portal, connected in [(3, "321", True), (4, "999", True), (4, "321", False)]:
            self.state.update(account_id=portal, connected=connected)
            with self.assertRaises(ValueError):
                self.service.properties(self.admin, rev, "now")
        self.provider.ensure_properties.assert_not_called()
        self.state.update(account_id="321", connected=True)
        result = {"created": 5, "existing": 7}
        self.provider.ensure_properties.return_value = result
        self.assertEqual(self.service.properties(self.admin, 4, "now"), result)
        self.provider.ensure_properties.assert_called_once_with("fixture-service-key", "321")
        self.store.record_properties.assert_called_once_with(4, result, 7, "now")
