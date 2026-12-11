"""Exercise routing authorization, error handling and form input through signed-in HTTP requests."""

from contextlib import closing
import unittest

from crm_store import connect
import test_r210_mark_positive as fixtures
from workflow_store import transaction


class RoutingFormsTest(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.MarkPositiveTest("test_dialog_and_server_validation")
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.app.config["CRM_HUBSPOT_TEST_ACCOUNT_ID"] = ""

    def test_missing_route_has_actionable_error_and_preserves_history(self):
        response = self.case.submit(ae_id="")
        self.assertIn(response.status_code, (400, 409))
        self.assertTrue("default ae" in response.get_data(as_text=True).lower(),
                        "Explain how the operator can configure a default AE")
        with closing(connect(self.case.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM hubspot_deliveries").fetchone()[0], 0)

    def test_reroute_and_settings_actions_recheck_actor_with_valid_csrf(self):
        detail = self.case.submit().location
        self.assertIsNotNone(detail)
        reroute = detail + "/reroute"
        for username in ("riya", "ae", "manager"):
            with self.subTest(user=username):
                client = self.case.login(username)
                self.assertEqual(client.get(detail).status_code, 200)
                with client.session_transaction() as session:
                    token = session["csrf"]
                fields = {"csrf_token": token, "ae_id": self.case.ae, "default_ae_id": self.case.ae,
                          "expected_ae_id": self.case.ae, "expected_version": 0}
                self.assertEqual(client.post("/admin/hubspot/routing", data=fields).status_code, 403)
                if username != "manager":
                    self.assertNotIn(reroute.encode(), client.get(detail).data)
                    self.assertEqual(client.post(reroute, data=fields).status_code, 403)

    def test_explicit_malformed_suggestion_cannot_become_a_fallback_assignment(self):
        with closing(connect(self.case.database)) as db, transaction(db):
            db.execute("INSERT INTO hubspot_ae_mappings(user_id,owner_id,region) VALUES (?,'889','India')",
                       (self.case.ae,))
            db.execute("UPDATE accounts SET region='India' WHERE id=?", (self.case.account,))
        malformed = self.case.submit(ae_id="no-such-AE")
        self.assertEqual(malformed.status_code, 400)
        with closing(connect(self.case.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0], 0)
        self.assertEqual(self.case.submit(ae_id="").status_code, 303)


if __name__ == "__main__":
    unittest.main()
