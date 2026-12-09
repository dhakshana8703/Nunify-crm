"""The rehearsal confirms the selected branch before any migration statement."""
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

from crm_store import connect
from hubspot_store import create_schema
from rehearse_r3_01 import confirm_branch, main, RehearsalFailure, rehearse
from test_postgres_pilot import PostgresDatabase, TEST_URL
from workflow_store import transaction


class HubSpotBranchVerificationTest(unittest.TestCase):
    def test_connection_only_verifies_identity_read_only_without_running_migration(self):
        host = "ep-demo.eu.aws.neon.tech"
        dsn = f"postgresql://test:fixture@{host}/neondb?sslmode=require"
        for reported, expected_exit in [("br-demo", 0), ("br-other", 1)]:
            db = self.identity(reported)
            output = StringIO()
            with patch.dict("os.environ", {"CRM_R301_REHEARSAL_DATABASE_URL": dsn, "DATABASE_URL": ""}), \
                 patch("sys.argv", ["rehearse", "--check-connection", "--branch-id", "br-demo",
                                   "--expected-rehearsal-host", host, "--production-host", "ep-prod.db.neon.tech"]), \
                 patch("rehearse_r3_01.connect", return_value=db) as connection, \
                 patch("rehearse_r3_01.rehearse") as migrate, redirect_stdout(output), redirect_stderr(output):
                self.assertEqual(main(), expected_exit)
            connection.assert_called_once_with(dsn, read_only=True)
            self.assertEqual(db.execute.call_count, 1)
            migrate.assert_not_called()
            self.assertNotIn("fixture", output.getvalue())

    def test_malformed_uri_never_echoes_a_password(self):
        secret = "never-print-rehearsal-pass"
        dsn = f"postgresql://role:{secret}@ep-test\uff0fproblem.db.neon.tech/neondb"
        output = StringIO()
        with patch.dict("os.environ", {"CRM_R301_REHEARSAL_DATABASE_URL": dsn}), redirect_stderr(output), \
             patch("sys.argv", ["rehearse", "--branch-id", "br-demo", "--production-host", "ep-prod.db.neon.tech"]):
            self.assertEqual(main(), 1)
        self.assertNotIn(secret, output.getvalue())

    def identity(self, value):
        db = Mock()
        db.execute.return_value.fetchone.return_value = (value,)
        return db

    def test_mismatched_server_identity_aborts_even_with_confirmed_host(self):
        db = self.identity("br-some-other")
        with self.assertRaises(RehearsalFailure):
            confirm_branch(db, "br-demo-yes", "ep-demo", "ep-demo")
        self.assertEqual(db.execute.call_count, 1)

    def test_independent_host_required_if_server_exposes_no_branch_identity(self):
        for pin in [None, "ep-other"]:
            with self.assertRaises(RehearsalFailure):
                confirm_branch(self.identity(None), "br-demo-yes", "ep-demo", pin)
        self.assertIn("hostname", confirm_branch(self.identity(None), "br-demo-yes", "ep-demo", "ep-demo"))
        self.assertIn("server", confirm_branch(self.identity("br-demo-yes"), "br-demo-yes", "ep-demo", None))

    def test_migration_failure_rolls_back(self):
        db = Mock()
        db.execute.side_effect = [None, RuntimeError("fixture")]
        with self.assertRaises(RuntimeError):
            rehearse(db)
        db.rollback.assert_called_once()
        db.commit.assert_not_called()


@unittest.skipUnless(TEST_URL, "Requires a disposable PostgreSQL database.")
class PostgresHubSpotRehearsalTest(PostgresDatabase, unittest.TestCase):
    # Keep the fixture independent of the rehearsal allowlist so missing coverage fails.
    tables = (
        "users", "accounts", "people", "account_work", "assignments", "activities",
        "tasks", "handoffs", "suppression", "credit_jobs", "credit_ledger",
        "manager_team_members", "coverages", "offline_handoff_receipts",
        "audit_events", "audit_log", "account_merges", "cvent_apollo_leads",
        "cvent_contact_evidence", "source_records", "imported_source_evidence", "workflow_settings",
    )

    def setUp(self):
        self.db = connect(self.database_target())
        self.addCleanup(self.db.close)
        with transaction(self.db):
            for table in self.tables:
                self.db.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, label TEXT)")
                self.db.execute(f"INSERT INTO {table}(id,label) VALUES (?,?)", (1, "fixture"))

    def test_repeated_migration_and_rollback_on_original_and_existing_schema(self):
        self.assertEqual(rehearse(self.db), dict.fromkeys(self.tables, 1))
        self.assertIsNone(self.db.execute("SELECT to_regclass('hubspot_settings')").fetchone()[0])
        with transaction(self.db):
            create_schema(self.db)
            self.db.execute("UPDATE hubspot_settings SET revision=9")
        self.assertEqual(rehearse(self.db), dict.fromkeys(self.tables, 1))
        self.assertEqual(self.db.execute("SELECT revision FROM hubspot_settings").fetchone()[0], 9)

    def test_first_migration_rejects_and_rolls_back_same_count_value_changes(self):
        for table in ("tasks", "suppression", "credit_jobs", "credit_ledger", "coverages"):
            with self.subTest(table=table):
                def corrupt(db):
                    create_schema(db)
                    db.execute(f"UPDATE {table} SET label='changed' WHERE id=1")
                with patch("rehearse_r3_01.create_schema", side_effect=corrupt) as migrate:
                    with self.assertRaises(RehearsalFailure):
                        rehearse(self.db)
                    self.assertEqual(migrate.call_count, 1)
                self.assertEqual(self.db.execute(f"SELECT label FROM {table}").fetchone()[0], "fixture")
                self.assertIsNone(self.db.execute("SELECT to_regclass('hubspot_settings')").fetchone()[0])

    def test_absent_optional_history_and_missing_required_ledger(self):
        with transaction(self.db):
            self.db.execute("DROP TABLE offline_handoff_receipts")
        counts = rehearse(self.db)
        self.assertEqual(counts, {name: 1 for name in self.tables if name != "offline_handoff_receipts"})
        with transaction(self.db):
            self.db.execute("DROP TABLE credit_ledger")
        with patch("rehearse_r3_01.create_schema") as migrate:
            with self.assertRaises(RehearsalFailure) as failure:
                rehearse(self.db)
            self.assertIn("credit_ledger", str(failure.exception))
            migrate.assert_not_called()

    def test_failure_reverts_even_partial_migration_ddl(self):
        def interrupt(db):
            create_schema(db)
            raise RuntimeError("simulated interruption")
        with patch("rehearse_r3_01.create_schema", side_effect=interrupt):
            with self.assertRaisesRegex(RuntimeError, "interruption"):
                rehearse(self.db)
        self.assertIsNone(self.db.execute("SELECT to_regclass('hubspot_settings')").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT label FROM accounts").fetchone()[0], "fixture")
