import unittest

from audit_log_summary import summarize_audit_entry
from crm_core.audit_history import ENTITY_ACTIONS


class AuditSummaryTest(unittest.TestCase):
    def summary(self, action, before=None, after=None, users=None):
        return summarize_audit_entry({"action": action, "before": before, "after": after}, users or {})

    def test_transfers_use_current_names_and_keep_an_unresolved_user_distinct(self):
        users = {8: "Riya Rao", 12: "Arjun Mehta"}
        self.assertEqual(self.summary("assignment", {"owner_id": 8}, {"owner_id": 12}, users),
                         "Account owner changed from Riya Rao to Arjun Mehta.")
        self.assertEqual(self.summary("task_reassigned", {"owner_id": 8}, {"owner_id": 29}, users),
                         "Task owner changed from Riya Rao to User #29.")

    def test_initial_allocation_unassignment_and_missing_history_are_distinct(self):
        users = {8: "Riya Rao"}
        for before, after, expected in (
            ({"owner_id": None}, {"owner_id": 8}, "Previously unassigned account assigned to Riya Rao."),
            ({"owner_id": 8}, {"owner_id": None}, "Account unassigned from Riya Rao."),
            (None, {"owner_id": 8}, "Account owner recorded as Riya Rao."),
            ({"owner_id": 8}, {"owner_id": 8}, "Account owner recorded as Riya Rao."),
            (None, {"owner_id": None}, "Account recorded as unassigned."),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(self.summary("assignment", before, after, users), expected)

    def test_counts_respect_export_scope_and_singular_or_zero(self):
        self.assertEqual(self.summary("account_csv_export", after={"scope": "team", "rows": 1}),
                         "Exported 1 team account.")
        self.assertEqual(self.summary("source_report_export", after={"scope": "all", "rows": 0}),
                         "Exported 0 source report rows.")

    def test_readable_role_quota_team_merge_and_positive_details(self):
        cases = (
            ("user_role_changed", {"role": "sdr"}, {"role": "manager"}, "Role changed from SDR to Manager."),
            ("sdr_quota_updated", {"daily_unlock_quota": 25}, {"daily_unlock_quota": 0},
             "Daily unlock quota changed from 25 to 0."),
            ("manager_team_membership_updated", {"sdr_ids": [2, 3]}, {"sdr_ids": [3, 4]},
             "Team membership changed (1 added, 1 removed)."),
            ("account_merge", {"from_ids": [30, 34]}, {"to_id": 12}, "Merged accounts #30 and #34 into account #12."),
            ("handoff_created", None, {"ae_id": 8}, "Marked positive and created a handoff for Riya Rao."),
            ("handoff_created", None, {"ae_id": 8, "routing_reason": "suggested"},
             "Marked positive and created a handoff for Riya Rao (suggested)."),
            ("handoff_created", None, {"ae_id": 8, "routing_reason": "region_round_robin", "routing_region": "India"},
             "Marked positive and created a handoff for Riya Rao (India round robin)."),
            ("handoff_created", None, {"ae_id": 8, "routing_reason": "default"},
             "Marked positive and created a handoff for Riya Rao (default AE)."),
            ("handoff_rerouted", {"ae_id": 8}, {"ae_id": 12, "method": "manual"},
             "Rerouted handoff from Riya Rao to Arjun Mehta."),
            ("hubspot_default_ae_saved", None, {"previous_ae_id": None, "ae_id": 8, "revision": 2},
             "Set HubSpot default AE to Riya Rao."),
            ("hubspot_default_ae_saved", None, {"previous_ae_id": 8, "ae_id": 12, "revision": 3},
             "Changed HubSpot default AE from Riya Rao to Arjun Mehta."),
            ("hubspot_default_ae_saved", None, {"previous_ae_id": 12, "ae_id": None, "revision": 4},
             "Cleared the HubSpot default AE."),
        )
        for action, before, after, expected in cases:
            with self.subTest(action=action, after=after):
                self.assertEqual(self.summary(action, before, after, {8: "Riya Rao", 12: "Arjun Mehta"}), expected)

    def test_configuration_summary_names_only_changed_settings_and_suppression_omits_the_address(self):
        self.assertEqual(self.summary("qualification_settings", {"daily_auto_budget": 10, "auto_enabled": False},
                                      {"daily_auto_budget": 20, "auto_enabled": False}),
                         "Changed the daily automatic credit budget.")
        self.assertEqual(self.summary("suppression_add", after={"kind": "email", "reason": "opt_out",
                                                                "value": "private@example.test"}),
                         "Added an email suppression rule for opt-out.")
        self.assertEqual(self.summary("source_key_rotated", {"key_active": False}, {"key_active": True}),
                         "Activated a source API key.")
        self.assertEqual(self.summary("suppression_add", {"removed_at": "2026-11-20"},
                                      {"kind": "account", "reason": "manual"}),
                         "Restored an account suppression rule.")

    def test_every_supported_action_has_a_factual_fallback_and_unknown_data_is_never_echoed(self):
        unknown = self.summary("custom_secret_name", {"text": "private"}, {"text": "private"})
        self.assertNotIn("private", unknown)
        self.assertNotIn("custom_secret_name", unknown)
        for action in ENTITY_ACTIONS:
            with self.subTest(action=action):
                text = self.summary(action, ["private"], {"owner_id": ["private"], "role": ["private"]})
                self.assertNotEqual(text, unknown)
                self.assertNotIn("private", text)
