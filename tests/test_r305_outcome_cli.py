"""R305-1 isolated Render worker startup and execution contract."""

import io
import os
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from cryptography.fernet import Fernet

import worker
from app import create_app
from crm_core.hubspot_delivery import SafeHubSpotFailure
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


BRANCH = "br-outcomes-test"
MODE = ["--hubspot-outcomes-branch", BRANCH]
DSN = "postgresql://localhost/test"
AT = datetime(2026, 12, 14, 3, tzinfo=timezone.utc)


def invoke(*args):
    output = io.StringIO()
    with patch("sys.argv", ["worker.py", *args]), redirect_stdout(output), redirect_stderr(output):
        worker.main()
    return output.getvalue()


class OutcomeCliTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            "CRM_HUBSPOT_TEST_ACCOUNT_ID": "99", "CRM_HUBSPOT_ENCRYPTION_KEY": "fixture",
        }))
        self.connection = Mock()
        self.connection.execute.return_value.fetchone.return_value = (BRANCH,)
        self.connect = self.enterContext(patch.object(worker, "connect", return_value=self.connection))
        self.store = self.enterContext(patch.object(worker, "SqlHubSpotOutcomeStore")).return_value
        self.store.portal_id.return_value = "99"
        self.store.connected.return_value = True
        self.store.credentials.return_value = "test-only"
        self.store.sync_state.return_value = {"status": "idle"}
        self.sync = self.enterContext(patch.object(worker, "run_scheduled_hubspot_outcomes"))
        self.sync.return_value = {"status": "ok", "updated": 2, "missing": 0, "recycled": 1}
        for handler in ("initialize", "initialize_hubspot_outcomes", "configured_saved_exports", "run_pass"):
            self.enterContext(patch.object(worker, handler, side_effect=AssertionError("Generic worker called")))

    def test_one_pass_only_runs_the_outcome_scheduler(self):
        output = invoke(*MODE, "--db", DSN, "--once")
        self.assertIn("updated=2", output)
        self.assertIn("recycled=1", output)
        self.assertNotIn("test-only", output)
        self.assertIn("neon.branch_id", self.connection.execute.call_args_list[0].args[0])
        self.sync.assert_called_once()

    def test_non_postgres_and_wrong_neon_branch_stop_before_sync(self):
        with self.assertRaisesRegex(SystemExit, "PostgreSQL"):
            invoke(*MODE, "--db", "wrong.sqlite3", "--once")
        self.connect.assert_not_called()
        self.connection.execute.return_value.fetchone.return_value = ("br-unrelated",)
        with self.assertRaisesRegex(SystemExit, "branch"):
            invoke(*MODE, "--db", DSN, "--once")
        self.assertEqual(self.connection.execute.call_count, 1)
        self.store.credentials.assert_not_called()
        self.sync.assert_not_called()

    def test_missing_configuration_mismatched_portal_and_wrong_vault_fail_closed(self):
        for name in ("CRM_HUBSPOT_TEST_ACCOUNT_ID", "CRM_HUBSPOT_ENCRYPTION_KEY"):
            with self.subTest(name=name), patch.dict(os.environ, {name: ""}), self.assertRaises(SystemExit):
                invoke(*MODE, "--db", DSN, "--once")
        self.store.portal_id.return_value = "98"
        with self.assertRaisesRegex(SystemExit, "portal|account"):
            invoke(*MODE, "--db", DSN, "--once")
        self.store.credentials.assert_not_called()
        self.store.portal_id.return_value = "99"
        self.store.credentials.side_effect = SafeHubSpotFailure("configuration")
        with self.assertRaises(SystemExit):
            invoke(*MODE, "--db", DSN, "--once")
        self.sync.assert_not_called()

    def test_scheduler_failures_are_nonzero_and_background_rechecks(self):
        self.sync.return_value = {"status": "failed", "error": "fixture"}
        with self.assertRaisesRegex(SystemExit, "failed"):
            invoke(*MODE, "--db", DSN, "--once")
        self.sync.reset_mock()
        self.sync.side_effect = [None, KeyboardInterrupt]
        with patch.object(worker.time, "sleep"), self.assertRaises(KeyboardInterrupt):
            invoke(*MODE, "--db", DSN)
        self.assertEqual(self.sync.call_count, 2)


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required.")
class PostgresOutcomeCliTest(PostgresDatabase, unittest.TestCase):
    def test_cli_writes_only_outcome_receipt_and_rerun_is_not_due(self):
        database = self.database_target()
        create_app(database)
        vault = Fernet.generate_key()
        with closing(worker.connect(database)) as db, transaction(db):
            db.execute("UPDATE hubspot_settings SET account_id='99',credential=? WHERE singleton=1",
                       (Fernet(vault).encrypt(b"fixture").decode(),))

        # Add a fixture branch to the schema-isolated connection's existing options.
        url = urlsplit(database)
        query = dict(parse_qsl(url.query))
        query["options"] += " -c neon.branch_id=" + BRANCH
        database = url._replace(query=urlencode(query, quote_via=quote)).geturl()
        with patch.dict(os.environ, {"CRM_HUBSPOT_TEST_ACCOUNT_ID": "99",
                                    "CRM_HUBSPOT_ENCRYPTION_KEY": vault.decode()}), \
             patch.object(worker.workflow_store, "utcnow", return_value=AT), \
             patch.object(worker.HubSpotOutcomeProvider, "fetch_deals", side_effect=AssertionError("No linked deals")):
            with self.assertRaisesRegex(SystemExit, "branch"):
                invoke("--hubspot-outcomes-branch", "br-unrelated", "--db", database, "--once")
            with closing(worker.connect(database)) as db:
                self.assertEqual(db.execute("SELECT status FROM hubspot_outcome_sync").fetchone()[0], "idle")
            self.assertIn("updated=0", invoke(*MODE, "--db", database, "--once"))
            self.assertIn("not due", invoke(*MODE, "--db", database, "--once"))
        with closing(worker.connect(database)) as db:
            state = db.execute("SELECT status,last_success_at FROM hubspot_outcome_sync").fetchone()
            self.assertEqual(state[0], "ok")
            self.assertTrue(state[1])
            self.assertIsNone(db.execute("SELECT value FROM workflow_settings WHERE key='worker_last_pass'").fetchone())
