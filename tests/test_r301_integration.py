"""Exercise the signed-in forms with the SQL adapter and HubSpot wire contract together."""

import unittest
from contextlib import closing
from unittest.mock import patch

from cryptography.fernet import Fernet

from app import create_app
from crm_store import connect
from hubspot_provider import HubSpotProvider
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_r301_provider import IDENTITY, KEY, NAMES, PORTAL, OfflineHubSpot
import test_team_follow_up_queue as queue_tests


class HubSpotIntegrationTest(unittest.TestCase):
    database_target = queue_tests.TeamFollowUpQueueTest.database_target
    login = queue_tests.TeamFollowUpQueueTest.login
    form_data = queue_tests.TeamFollowUpQueueTest.form_data

    def test_signed_in_setup_reopen_and_safe_retry(self):
        database = self.database_target()
        remote = OfflineHubSpot()
        secret = Fernet.generate_key().decode("ascii")
        self.enterContext(patch.dict("os.environ", {
            "CRM_HUBSPOT_ENCRYPTION_KEY": secret, "CRM_HUBSPOT_TEST_ACCOUNT_ID": PORTAL,
        }))
        page = "/admin/hubspot"
        self.app = create_app(database, demo=True)
        with closing(connect(database)) as db:
            self.users = {"admin": dict(db.execute(
                "SELECT email FROM users WHERE active=1 AND role='admin' ORDER BY id LIMIT 1"
            ).fetchone())}
        self.app.config.update(TESTING=True, HUBSPOT_PROVIDER=HubSpotProvider(remote))
        admin = self.login("admin", "/sources")

        def post(action, data=None):
            form = self.form_data(admin.get(page), page + action)
            return admin.post(page + action, data={**form, **(data or {})}, follow_redirects=True)

        self.assertEqual(post("/connection", {"service_key": KEY}).status_code, 200)
        self.assertTrue(all(method == "GET" for method, _ in remote.requests))
        self.assertEqual(post("/settings", {"pipeline_id": "december", "stage_id": "appt",
                                            "deal_name_template": "{account} / {type}"}).status_code, 200)
        with closing(connect(database)) as db:
            ae = db.execute("SELECT id FROM users WHERE role='ae' AND active=1 ORDER BY id LIMIT 1").fetchone()[0]
            second_ae = db.execute("SELECT id FROM users WHERE role='sdr' AND active=1 ORDER BY id LIMIT 1").fetchone()[0]
            db.execute("UPDATE users SET role='ae' WHERE id=?", (second_ae,))
            db.commit()
        self.assertEqual(post(f"/mappings/{ae}", {"owner_id": "8", "region": "South"}).status_code, 200)
        self.assertEqual(post(f"/mappings/{second_ae}", {"owner_id": "7", "region": "West"}).status_code, 200)

        # A fresh app and session use the same database and external encryption key.
        self.app = create_app(database)
        self.app.config.update(TESTING=True, HUBSPOT_PROVIDER=HubSpotProvider(remote))
        admin = self.login("admin", "/sources")
        response = admin.get(page)
        for text in (b"{account} / {type}", b"South", b"West", b"First meeting"):
            self.assertIn(text, response.data)
        self.assertNotIn(KEY.encode(), response.data)

        def saved_mappings():
            with closing(connect(database)) as db:
                return {row["user_id"]: (row["owner_id"], row["region"]) for row in db.execute(
                    "SELECT user_id, owner_id, region FROM hubspot_ae_mappings"
                )}

        self.assertEqual(saved_mappings(), {ae: ("8", "South"), second_ae: ("7", "West")})
        self.assertEqual(post(f"/mappings/{ae}", {"owner_id": "", "region": ""}).status_code, 200)
        self.assertEqual(saved_mappings(), {second_ae: ("7", "West")})
        remote.identity["portalId"] = 999
        remote.requests.clear()
        self.assertEqual(post("/properties").status_code, 400)
        self.assertEqual(remote.requests, [("GET", IDENTITY)])
        remote.identity["portalId"] = int(PORTAL)
        self.assertIn(b"12 created", post("/properties").data)
        self.assertIn(b"12 already present", post("/properties").data)
        self.assertEqual(len([1 for method, _ in remote.requests if method == "POST"]), 12)
        self.assertEqual({kind: set(props) for kind, props in remote.fields.items()},
                         {"0-2": NAMES, "0-3": NAMES})


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class PostgresHubSpotIntegrationTest(PostgresDatabase, HubSpotIntegrationTest):
    pass
