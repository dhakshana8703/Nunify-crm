"""R3-01 boundary checks on the normal Flask application and disposable CRM data."""

import unittest
from contextlib import closing
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
import test_team_follow_up_queue as queue_tests
from crm_store import connect
from workflow_store import transaction


PAGE = "/admin/hubspot"
ACCOUNT = "248280177"
FIXTURE_KEY = "offline-browser-key-no-hubspot-access"
CATALOG = {
    "account_id": ACCOUNT,
    "pipelines": [
        {"id": "default", "label": "Sales Pipeline", "stages": [
            {"id": "appointmentscheduled", "label": "Appointment Scheduled"}]},
        {"id": "enterprise", "label": "Enterprise", "stages": [
            {"id": "discovery", "label": "Discovery"}]},
    ],
    "owners": [{"id": "106438801", "label": "Test owner"}],
}


class HubSpotWebTest(unittest.TestCase):
    fixture = queue_tests.TeamFollowUpQueueTest
    database_target = fixture.database_target
    add_account = fixture.add_account
    login = fixture.login
    form_data = fixture.form_data

    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"CRM_HUBSPOT_ENCRYPTION_KEY": Fernet.generate_key().decode()}))
        self.fixture.setUp(self)
        self.provider = Mock(spec=("catalog", "ensure_properties"))
        self.provider.catalog.return_value = CATALOG
        self.provider.ensure_properties.side_effect = [{"created": 12, "existing": 0}, {"created": 0, "existing": 12}]
        self.app.config.update(HUBSPOT_PROVIDER=self.provider, CRM_HUBSPOT_TEST_ACCOUNT_ID=ACCOUNT)
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("UPDATE users SET name = ? WHERE id = ?", ("Neha Shah", self.users["ae"]["id"]))
        self.admin = self.login("admin", "/sources")

    def post_form(self, path, data=None):
        hidden = self.form_data(self.admin.get(PAGE), PAGE + path)
        return self.admin.post(PAGE + path, data={**hidden, **(data or {})})

    def test_rejected_key_or_failed_provision_can_be_retried_from_settings(self):
        response = self.post_form("/connection", {"service_key": FIXTURE_KEY})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(FIXTURE_KEY, str(response.headers))
        self.provider.catalog.side_effect = ValueError("HubSpot rejected the Service Key.")
        rejected = self.post_form("/connection", {"service_key": "rejected-offline-key"})
        self.assertEqual(rejected.status_code, 400)
        self.assertIn(b'role="alert"', rejected.data)
        self.assertIn(b"HubSpot rejected the Service Key.", rejected.data)
        for value in (FIXTURE_KEY, "rejected-offline-key"):
            self.assertNotIn(value, rejected.get_data(as_text=True))
            self.assertNotIn(value, str(rejected.headers))
        self.provider.catalog.side_effect = None
        self.assertEqual(self.post_form("/connection").status_code, 303)
        self.provider.catalog.assert_called_with(FIXTURE_KEY, ACCOUNT)
        self.provider.ensure_properties.assert_not_called()
        self.provider.ensure_properties.side_effect = ValueError("HubSpot did not grant the required permission.")
        blocked = self.post_form("/properties")
        self.assertEqual(blocked.status_code, 400)
        self.assertIn(b"required permission", blocked.data)
        self.assertNotIn(FIXTURE_KEY.encode(), blocked.data)

    def test_stale_form_or_wrong_pipeline_stage_does_not_replace_selection(self):
        self.assertEqual(self.post_form("/connection", {"service_key": FIXTURE_KEY}).status_code, 303)
        valid = {"pipeline_id": "default", "stage_id": "appointmentscheduled", "deal_name_template": "{account}"}
        old = self.form_data(self.admin.get(PAGE), PAGE + "/settings")
        self.assertEqual(self.admin.post(PAGE + "/settings", data={**old, **valid}).status_code, 303)
        stale = self.admin.post(PAGE + "/settings", data={**old, **valid, "deal_name_template": "{type}"})
        self.assertEqual(stale.status_code, 400)
        self.assertIn(b"Reload", stale.data)
        invalid = self.post_form("/settings", {**valid, "stage_id": "discovery"})
        self.assertEqual(invalid.status_code, 400)
        self.assertIn(b"one of its stages", invalid.data)
        self.assertIn(b'value="appointmentscheduled" selected', invalid.data)
        self.assertIn(b'value="{account}"', invalid.data)

    def test_admin_can_reach_settings_from_navigation_without_disclosing_a_key(self):
        page = self.admin.get(PAGE)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'<h1>HubSpot settings</h1>', page.data)
        self.assertIn(b'href="/admin/hubspot"', self.admin.get("/team").data)
        self.assertIn("no-store", page.headers["Cache-Control"])
        self.assertIn(b'type="password"', page.data)

    def test_private_routes_require_admin_and_csrf(self):
        mapping = f"/mappings/{self.users['ae']['id']}"
        actions = ("/connection", "/settings", mapping, "/properties")
        self.assertEqual(self.app.test_client().get(PAGE).location, "/login")
        for suffix in actions:
            self.assertEqual(self.admin.post(PAGE + suffix).status_code, 400)
        for role, landing in (("manager", "/assignment"), ("riya", "/today"), ("ae", "/handoffs")):
            with self.subTest(role=role):
                client = self.login(role, landing)
                self.assertNotIn(b'href="/admin/hubspot"', client.get(landing).data)
                self.assertEqual(client.get(PAGE).status_code, 403)
                with client.session_transaction() as session:
                    csrf = session["csrf"]
                for suffix in actions:
                    response = client.post(PAGE + suffix, data={"csrf_token": csrf, "revision": 0})
                    self.assertEqual(response.status_code, 403, suffix)
