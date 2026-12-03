"""Offline safety checks for the dedicated R2-11 Neon rehearsal command."""

import io
import os
import unittest
from contextlib import closing, redirect_stdout
from unittest.mock import patch
from uuid import uuid4

from rehearse_r2_11 import (
    RehearsalTarget,
    RehearsalFailure,
    RehearsalSafetyError,
    _completed_test_count,
    _conflict_summary,
    _safe_test_output,
    _drop_schema,
    _rehearse_branch_data,
    _schema_url,
    rehearse,
    validate_target,
)


PRODUCTION = "ep-production-aaaa.c-2.ap-southeast-1.aws.neon.tech"
REHEARSAL = "ep-rehearsal-bbbb.c-2.ap-southeast-1.aws.neon.tech"
POSTGRES_URL = os.environ.get("CRM_TEST_POSTGRES_URL")


def uri(host=REHEARSAL, *, password="secret-value", query="sslmode=require"):
    return f"postgresql://neondb_owner:{password}@{host}/neondb?{query}"


def validated_target():
    return validate_target(
        uri(),
        production_hostname=PRODUCTION,
        expected_rehearsal_hostname=REHEARSAL,
    )


class R211RehearsalSafetyTest(unittest.TestCase):
    def test_accepts_distinct_direct_tls_endpoint(self):
        target = validate_target(
            f"  {uri()}  ",
            production_hostname=PRODUCTION,
            expected_rehearsal_hostname=REHEARSAL,
        )

        self.assertEqual(target.hostname, REHEARSAL)
        self.assertNotIn("secret-value", repr(target))

    def test_rejects_connection_without_a_password(self):
        target = f"postgresql://neondb_owner@{REHEARSAL}/neondb?sslmode=require"
        with self.assertRaisesRegex(RehearsalSafetyError, "role, password and database"):
            validate_target(
                target,
                production_hostname=PRODUCTION,
                expected_rehearsal_hostname=REHEARSAL,
            )

    def test_rejects_known_production_even_if_production_hostname_is_pooled(self):
        pooled = PRODUCTION.replace(".c-2", "-pooler.c-2")
        with self.assertRaisesRegex(RehearsalSafetyError, "known production"):
            validate_target(
                uri(PRODUCTION),
                production_hostname=pooled,
                expected_rehearsal_hostname=PRODUCTION,
            )

    def test_rejects_non_neon_production_guard(self):
        with self.assertRaisesRegex(RehearsalSafetyError, "production hostname"):
            validate_target(
                uri(),
                production_hostname="example.test",
                expected_rehearsal_hostname=REHEARSAL,
            )

    def test_rejects_pooled_target(self):
        pooled = REHEARSAL.replace(".c-2", "-pooler.c-2")
        with self.assertRaisesRegex(RehearsalSafetyError, "pooling off"):
            validate_target(
                uri(pooled),
                production_hostname=PRODUCTION,
                expected_rehearsal_hostname=REHEARSAL,
            )

    def test_rejects_unexpected_branch_endpoint(self):
        other = "ep-other-cccc.c-2.ap-southeast-1.aws.neon.tech"
        with self.assertRaisesRegex(RehearsalSafetyError, "expected rehearsal"):
            validate_target(
                uri(other),
                production_hostname=PRODUCTION,
                expected_rehearsal_hostname=REHEARSAL,
            )

    def test_rejects_missing_tls_and_custom_options(self):
        for query in ("channel_binding=require", "sslmode=require&options=-csearch_path%3Dpublic"):
            with self.subTest(query=query), self.assertRaises(RehearsalSafetyError):
                validate_target(
                    uri(query=query),
                    production_hostname=PRODUCTION,
                    expected_rehearsal_hostname=REHEARSAL,
                )

    def test_rejects_non_neon_and_connection_string_as_host_guard(self):
        with self.assertRaisesRegex(RehearsalSafetyError, "direct Neon"):
            validate_target(
                "postgresql://owner:secret@localhost/db?sslmode=require",
                production_hostname=PRODUCTION,
                expected_rehearsal_hostname=REHEARSAL,
            )
        with self.assertRaisesRegex(RehearsalSafetyError, "hostname only"):
            validate_target(
                uri(),
                production_hostname=uri(PRODUCTION),
                expected_rehearsal_hostname=REHEARSAL,
            )

    def test_redacts_uri_encoded_and_decoded_passwords(self):
        target = validate_target(
            uri(password="s%40fe-secret"),
            production_hostname=PRODUCTION,
            expected_rehearsal_hostname=REHEARSAL,
        )
        output = (
            f"first {target.dsn}\npassword=s%40fe-secret\npassword=s@fe-secret\n"
            "postgresql://owner:another-secret@example.invalid/db"
        )

        cleaned = _safe_test_output(output, target)

        self.assertNotIn("s%40fe-secret", cleaned)
        self.assertNotIn("s@fe-secret", cleaned)
        self.assertNotIn("another-secret", cleaned)
        self.assertIn("<redacted-postgresql-uri>", cleaned)

    def test_rehearsal_compares_public_content_and_schema_cleanup(self):
        target = validated_target()
        snapshot = {"accounts": (3, "accounts-digest"), "people": (7, "people-digest")}
        with (
            patch("rehearse_r2_11._read_baseline", side_effect=[(frozenset(), snapshot)] * 2),
            patch(
                "rehearse_r2_11._rehearse_branch_data",
                return_value={
                    "assignments_before": 1,
                    "assignments_after": 2,
                    "maximum_assignment_id": 2,
                    "history_conflicts": 0,
                },
            ),
            patch("rehearse_r2_11._run_focused_tests", return_value=(0, "Ran 28 tests\nOK")),
            redirect_stdout(io.StringIO()),
        ):
            result = rehearse(target)

        self.assertEqual(result["accounts"], 3)
        self.assertEqual(result["people"], 7)

    def test_rehearsal_rejects_public_change_even_when_tests_pass(self):
        target = validated_target()
        before = {"accounts": (3, "before")}
        after = {"accounts": (3, "after")}
        with (
            patch(
                "rehearse_r2_11._read_baseline",
                side_effect=[(frozenset(), before), (frozenset(), after)],
            ),
            patch(
                "rehearse_r2_11._rehearse_branch_data",
                return_value={
                    "assignments_before": 1,
                    "assignments_after": 1,
                    "maximum_assignment_id": 1,
                    "history_conflicts": 0,
                },
            ),
            patch("rehearse_r2_11._run_focused_tests", return_value=(0, "Ran 1 test\nOK")),
            redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RehearsalFailure, "preservation failed"),
        ):
            rehearse(target)

    def test_rehearsal_rejects_new_leftover_schema(self):
        target = validated_target()
        snapshot = {"accounts": (3, "same")}
        with (
            patch(
                "rehearse_r2_11._read_baseline",
                side_effect=[
                    (frozenset(), snapshot),
                    (frozenset({"nunify_test_leftover"}), snapshot),
                ],
            ),
            patch(
                "rehearse_r2_11._rehearse_branch_data",
                return_value={
                    "assignments_before": 1,
                    "assignments_after": 1,
                    "maximum_assignment_id": 1,
                    "history_conflicts": 0,
                },
            ),
            patch("rehearse_r2_11._run_focused_tests", return_value=(0, "Ran 1 test\nOK")),
            redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RehearsalFailure, "cleanup failed"),
        ):
            rehearse(target)

    def test_skipped_or_zero_test_run_cannot_pass(self):
        for output in ("Ran 0 tests\nOK", "Ran 2 tests\nOK (skipped=1)"):
            with self.subTest(output=output), self.assertRaises(RehearsalFailure):
                _completed_test_count(output)

    def test_conflict_summary_contains_only_account_ids_and_reasons(self):
        summary = _conflict_summary([
            {"account_id": 41, "period_ids": [7], "reason": "unknown current start"}
        ])
        self.assertEqual(summary, "account 41: unknown current start")

    def test_drop_guard_rejects_non_generated_schema(self):
        with self.assertRaisesRegex(RehearsalSafetyError, "not generated"):
            _drop_schema("postgresql://unused", "public")


@unittest.skipUnless(POSTGRES_URL, "Set CRM_TEST_POSTGRES_URL to a disposable PostgreSQL database.")
class R211CopiedBranchMigrationTest(unittest.TestCase):
    def setUp(self):
        import psycopg2
        from psycopg2 import sql

        self.schema = f"nunify_r211_source_{uuid4().hex}"
        with closing(psycopg2.connect(POSTGRES_URL)) as connection:
            with connection, connection.cursor() as cursor:
                cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(_drop_schema, POSTGRES_URL, self.schema)
        self.database = _schema_url(POSTGRES_URL, self.schema)

        from app import create_app
        from crm_store import connect

        create_app(self.database, demo=True)
        with closing(connect(self.database)) as db, db:
            owner = db.execute("SELECT id FROM users WHERE role = 'sdr' ORDER BY id LIMIT 1").fetchone()[0]
            account = db.execute(
                """INSERT INTO accounts(identity_key, name, domain, organization_type)
                   VALUES ('r211-rehearsal', 'R2-11 Rehearsal', 'r211-rehearsal.example', 'Association')"""
            ).lastrowid
            db.execute(
                """INSERT INTO account_work(account_id, owner_id, stage, assigned_at)
                   VALUES (?, ?, 'working', '2026-12-03T09:00:00+00:00')""",
                (account, owner),
            )

    def source_sequence_state(self):
        import psycopg2
        from psycopg2 import sql

        with closing(psycopg2.connect(POSTGRES_URL)) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_get_serial_sequence(%s, 'id')",
                    (f"{self.schema}.assignments",),
                )
                sequence = cursor.fetchone()[0]
                self.assertIsNotNone(sequence)
                cursor.execute(
                    sql.SQL("SELECT last_value, is_called FROM {}").format(
                        sql.Identifier(*sequence.split("."))
                    )
                )
                return tuple(cursor.fetchone())

    def generated_rehearsal_schemas(self):
        import psycopg2

        with closing(psycopg2.connect(POSTGRES_URL)) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """SELECT schema_name FROM information_schema.schemata
                       WHERE schema_name LIKE 'nunify_r211\\_%%' ESCAPE '\\'
                         AND schema_name <> %s""",
                    (self.schema,),
                )
                return [row[0] for row in cursor.fetchall()]

    def test_copied_current_schema_runs_v2_without_changing_source(self):
        from crm_store import connect

        target = RehearsalTarget(
            dsn=POSTGRES_URL,
            hostname="127.0.0.1",
            endpoint_id="loopback-test",
        )
        sequence_before = self.source_sequence_state()
        result = _rehearse_branch_data(target, source_schema=self.schema)

        self.assertEqual(result["assignments_before"], 0)
        self.assertEqual(result["assignments_after"], 1)
        self.assertEqual(result["maximum_assignment_id"], 1)
        self.assertEqual(result["history_conflicts"], 0)
        self.assertEqual(self.source_sequence_state(), sequence_before)
        self.assertEqual(self.generated_rehearsal_schemas(), [])
        with closing(connect(self.database, read_only=True)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assignments").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM account_work").fetchone()[0], 1)

    def test_failure_drops_copy_and_preserves_source_sequence(self):
        target = RehearsalTarget(
            dsn=POSTGRES_URL,
            hostname="127.0.0.1",
            endpoint_id="loopback-test",
        )
        sequence_before = self.source_sequence_state()
        with (
            patch(
                "assignment_history_store.initialize_assignment_history",
                side_effect=RuntimeError("forced rehearsal failure"),
            ),
            self.assertRaisesRegex(RuntimeError, "forced rehearsal failure"),
        ):
            _rehearse_branch_data(target, source_schema=self.schema)

        self.assertEqual(self.source_sequence_state(), sequence_before)
        self.assertEqual(self.generated_rehearsal_schemas(), [])


if __name__ == "__main__":
    unittest.main()
