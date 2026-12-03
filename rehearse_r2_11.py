"""Safely rehearse R2-11 against a disposable direct Neon endpoint.

The selected branch's ``public`` schema is a read-only preservation baseline.
Every R2-11 migration and behaviour check runs in the temporary schemas made
by the focused PostgreSQL test fixtures.  The command refuses the operator's
known production endpoint and never accepts a connection string on the command
line, where it could be saved in shell history.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, unquote, urlsplit, urlunsplit
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
TEMP_SCHEMA_PREFIXES = ("nunify_test_", "nunify_r211_")
ASSIGNMENT_EVIDENCE_TABLES = (
    "accounts",
    "users",
    "workflow_settings",
    "account_work",
    "account_merges",
    "audit_events",
    "assignments",
)
FOCUSED_POSTGRES_TESTS = (
    "test_r211_history.PostgresAssignmentHistoryMigrationTest",
    "test_r211_core_hardening.PostgresSqlAssignmentHardeningTest",
    "test_bulk_assignment.PostgresBulkAssignmentTest",
)
DIRECT_NEON_HOST = re.compile(
    r"ep-[a-z0-9-]+(?:\.[a-z0-9-]+)+\.neon\.tech\Z", re.IGNORECASE
)
SAFE_HOST = re.compile(r"[a-z0-9.-]+\Z", re.IGNORECASE)
SAFE_QUERY_KEYS = frozenset({"sslmode", "channel_binding"})
SAFE_SSL_MODES = frozenset({"require", "verify-ca", "verify-full"})
GENERATED_SCHEMA = re.compile(r"nunify_r211_(?:source_)?[0-9a-f]{32}\Z")


class RehearsalSafetyError(ValueError):
    """The requested rehearsal target is not demonstrably disposable."""


class RehearsalFailure(RuntimeError):
    """The isolated rehearsal did not complete or preserve its target."""


@dataclass(frozen=True)
class RehearsalTarget:
    dsn: str = field(repr=False)
    hostname: str
    endpoint_id: str


def _hostname(value: str, label: str) -> str:
    host = (value or "").strip().casefold().rstrip(".")
    if not host or not SAFE_HOST.fullmatch(host) or ".." in host:
        raise RehearsalSafetyError(f"Provide the {label} as a hostname only.")
    return host


def _endpoint_id(hostname: str) -> str:
    first_label = hostname.split(".", 1)[0]
    return first_label.removesuffix("-pooler")


def validate_target(
    dsn: str,
    *,
    production_hostname: str,
    expected_rehearsal_hostname: str,
) -> RehearsalTarget:
    """Validate a direct Neon URI without returning or logging its secrets."""
    dsn = (dsn or "").strip()
    production = _hostname(production_hostname, "known production endpoint")
    expected = _hostname(expected_rehearsal_hostname, "expected rehearsal endpoint")
    if not DIRECT_NEON_HOST.fullmatch(production):
        raise RehearsalSafetyError("The known production hostname is not a Neon endpoint.")
    if (
        not DIRECT_NEON_HOST.fullmatch(expected)
        or _endpoint_id(expected) != expected.split(".", 1)[0]
    ):
        raise RehearsalSafetyError("The expected rehearsal hostname must be a direct Neon endpoint.")
    try:
        parsed = urlsplit(dsn or "")
        port = parsed.port
    except (TypeError, ValueError):
        raise RehearsalSafetyError("Use the full direct PostgreSQL connection string.") from None

    if parsed.scheme not in {"postgres", "postgresql"}:
        raise RehearsalSafetyError("Use the full direct PostgreSQL connection string.")
    host = (parsed.hostname or "").casefold().rstrip(".")
    if not DIRECT_NEON_HOST.fullmatch(host):
        raise RehearsalSafetyError("The rehearsal target must be a direct Neon endpoint.")
    if _endpoint_id(host) != host.split(".", 1)[0]:
        raise RehearsalSafetyError("Turn connection pooling off and use the direct endpoint.")
    if port not in {None, 5432}:
        raise RehearsalSafetyError("The direct PostgreSQL endpoint must use port 5432.")
    if not parsed.username or not parsed.password or parsed.path in {"", "/"}:
        raise RehearsalSafetyError("The connection string must include role, password and database.")
    if parsed.fragment:
        raise RehearsalSafetyError("The connection string contains an unsupported fragment.")

    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    keys = [key for key, _value in pairs]
    if len(keys) != len(set(keys)) or not set(keys).issubset(SAFE_QUERY_KEYS):
        raise RehearsalSafetyError("The connection string contains unsupported query options.")
    query = dict(pairs)
    if query.get("sslmode") not in SAFE_SSL_MODES:
        raise RehearsalSafetyError("The connection string must require TLS with sslmode=require.")

    endpoint = _endpoint_id(host)
    if endpoint == _endpoint_id(production):
        raise RehearsalSafetyError("The selected endpoint is the known production endpoint.")
    if host != expected:
        raise RehearsalSafetyError("The selected endpoint is not the expected rehearsal endpoint.")
    return RehearsalTarget(dsn=dsn, hostname=host, endpoint_id=endpoint)


def _safe_test_output(output: str, target: RehearsalTarget) -> str:
    """Redact connection strings and password forms before echoing test output."""
    cleaned = output.replace(target.dsn, "<redacted-postgresql-uri>")
    try:
        password = urlsplit(target.dsn).password
    except ValueError:
        password = None
    if password:
        for secret in {password, unquote(password)}:
            if secret:
                cleaned = cleaned.replace(secret, "<redacted>")
    return re.sub(
        r"postgres(?:ql)?://[^\s'\"<>]+",
        "<redacted-postgresql-uri>",
        cleaned,
        flags=re.IGNORECASE,
    )


def _temporary_schemas(cursor) -> frozenset[str]:
    cursor.execute(
        """SELECT schema_name FROM information_schema.schemata
           WHERE schema_name LIKE 'nunify_test\\_%' ESCAPE '\\'
              OR schema_name LIKE 'nunify_r211\\_%' ESCAPE '\\'"""
    )
    return frozenset(row[0] for row in cursor.fetchall())


def _table_snapshot(cursor) -> dict[str, tuple[int, str]]:
    """Return row counts and content digests without returning row contents."""
    from psycopg2 import sql

    cursor.execute(
        """SELECT table_name FROM information_schema.tables
           WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
           ORDER BY table_name"""
    )
    tables = [row[0] for row in cursor.fetchall()]
    snapshot: dict[str, tuple[int, str]] = {}
    for table in tables:
        statement = sql.SQL(
            """SELECT COUNT(*), md5(COALESCE(string_agg(row_digest, '' ORDER BY row_digest), ''))
               FROM (SELECT md5(row_to_json(t)::text) AS row_digest FROM {}.{} AS t) rows"""
        ).format(sql.Identifier("public"), sql.Identifier(table))
        cursor.execute(statement)
        count, digest = cursor.fetchone()
        snapshot[table] = (int(count), digest)
    return snapshot


def _preflight(cursor) -> None:
    cursor.execute("SELECT current_schema()")
    if cursor.fetchone()[0] != "public":
        raise RehearsalSafetyError("Use a direct URI without a custom search path.")
    cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'citext'")
    if cursor.fetchone() is None:
        raise RehearsalSafetyError("The disposable branch is missing the CRM citext extension.")
    cursor.execute("SELECT to_regclass('public.assignments')")
    if cursor.fetchone()[0] is None:
        raise RehearsalSafetyError("The selected branch does not contain the current assignments table.")
    cursor.execute("SELECT to_regclass('public.workflow_settings')")
    if cursor.fetchone()[0] is None:
        raise RehearsalSafetyError("The selected branch does not contain CRM workflow settings.")


def _schema_url(dsn: str, schema: str) -> str:
    parsed = urlsplit(dsn)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query["options"] = f"-csearch_path={schema},public"
    return urlunsplit(parsed._replace(query=urlencode(query)))


def _copy_assignment_evidence(
    dsn: str, schema: str, *, source_schema: str = "public"
) -> None:
    import psycopg2
    from psycopg2 import sql

    with closing(psycopg2.connect(dsn, connect_timeout=10)) as connection:
        with connection, connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            for table in ASSIGNMENT_EVIDENCE_TABLES:
                cursor.execute(
                    sql.SQL("CREATE TABLE {}.{} (LIKE {}.{} INCLUDING ALL)").format(
                        sql.Identifier(schema),
                        sql.Identifier(table),
                        sql.Identifier(source_schema),
                        sql.Identifier(table),
                    )
                )
                cursor.execute(
                    sql.SQL("INSERT INTO {}.{} SELECT * FROM {}.{}").format(
                        sql.Identifier(schema),
                        sql.Identifier(table),
                        sql.Identifier(source_schema),
                        sql.Identifier(table),
                    )
                )
            _prepare_isolated_assignment_sequence(cursor, schema)


def _prepare_isolated_assignment_sequence(cursor, schema: str) -> None:
    """Ensure copied assignment inserts cannot advance a source sequence."""
    from psycopg2 import sql

    sequence = "assignments_id_rehearsal_seq"
    cursor.execute(
        sql.SQL("ALTER TABLE {}.{} ALTER COLUMN id DROP IDENTITY IF EXISTS").format(
            sql.Identifier(schema), sql.Identifier("assignments")
        )
    )
    cursor.execute(
        sql.SQL("CREATE SEQUENCE {}.{}").format(
            sql.Identifier(schema), sql.Identifier(sequence)
        )
    )
    cursor.execute(
        sql.SQL("ALTER TABLE {}.{} ALTER COLUMN id SET DEFAULT nextval({}::regclass)").format(
            sql.Identifier(schema),
            sql.Identifier("assignments"),
            sql.Literal(f"{schema}.{sequence}"),
        )
    )
    cursor.execute(
        sql.SQL("SELECT MAX(id) FROM {}.{}").format(
            sql.Identifier(schema), sql.Identifier("assignments")
        )
    )
    maximum = cursor.fetchone()[0]
    cursor.execute(
        "SELECT setval(%s::regclass, %s, %s)",
        (f"{schema}.{sequence}", maximum or 1, bool(maximum)),
    )


def _drop_schema(dsn: str, schema: str) -> None:
    import psycopg2
    from psycopg2 import sql

    if not GENERATED_SCHEMA.fullmatch(schema):
        raise RehearsalSafetyError("Refusing to drop a schema not generated by this rehearsal.")
    with closing(psycopg2.connect(dsn, connect_timeout=10)) as connection:
        with connection, connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
            )


def _assignment_digest(db) -> tuple[int, str]:
    rows = [
        tuple(row)
        for row in db.execute(
            """SELECT id, account_id, user_id, assigned_by, assigned_at, ended_at
               FROM assignments ORDER BY id"""
        )
    ]
    return len(rows), json.dumps(rows, sort_keys=True, separators=(",", ":"), default=str)


def _conflict_summary(conflicts: list[dict]) -> str:
    summaries = []
    for conflict in conflicts[:10]:
        account_id = conflict.get("account_id", "unknown")
        reason = str(conflict.get("reason") or "unspecified conflict")
        summaries.append(f"account {account_id}: {reason}")
    suffix = "" if len(conflicts) <= 10 else f"; plus {len(conflicts) - 10} more"
    return "; ".join(summaries) + suffix


def _rehearse_branch_data(
    target: RehearsalTarget, *, source_schema: str = "public"
) -> dict[str, int]:
    """Run v1-to-v2 migration on a temporary copy of real branch evidence."""
    from assignment_history_store import initialize_assignment_history
    from crm_store import connect

    schema = f"nunify_r211_{uuid4().hex}"
    try:
        _copy_assignment_evidence(target.dsn, schema, source_schema=source_schema)
        scoped = _schema_url(target.dsn, schema)
        with closing(connect(scoped)) as db, db:
            before_count = db.execute("SELECT COUNT(*) FROM assignments").fetchone()[0]
            preserved_before = {
                table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in (
                    "accounts",
                    "users",
                    "account_work",
                    "account_merges",
                    "audit_events",
                )
            }
            db.execute(
                """DELETE FROM workflow_settings
                   WHERE key IN ('assignment_history_v2', 'assignment_history_v2_review')"""
            )
            initialize_assignment_history(db)

        with closing(connect(scoped)) as db:
            marker = db.execute(
                "SELECT value FROM workflow_settings WHERE key = 'assignment_history_v2'"
            ).fetchone()
            review = db.execute(
                "SELECT value FROM workflow_settings WHERE key = 'assignment_history_v2_review'"
            ).fetchone()
            if marker is None:
                raise RehearsalFailure("The copied branch data did not receive the R2-11 v2 marker.")
            try:
                conflicts = json.loads(review[0]) if review is not None else None
            except (TypeError, ValueError):
                conflicts = None
            if not isinstance(conflicts, list):
                raise RehearsalFailure("The assignment-history conflict report is invalid.")
            missing_references = db.execute(
                """SELECT COUNT(*) FROM assignments h
                   LEFT JOIN accounts a ON a.id = h.account_id
                   LEFT JOIN users u ON u.id = h.user_id
                   LEFT JOIN users actor ON actor.id = h.assigned_by
                   WHERE a.id IS NULL OR u.id IS NULL
                      OR (h.assigned_by IS NOT NULL AND actor.id IS NULL)"""
            ).fetchone()[0]
            first_digest = _assignment_digest(db)
            maximum_assignment_id = db.execute("SELECT MAX(id) FROM assignments").fetchone()[0]
            preserved_after = {
                table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in preserved_before
            }
        if preserved_after != preserved_before:
            raise RehearsalFailure("The copied migration changed non-assignment evidence rows.")
        if missing_references:
            raise RehearsalFailure(
                f"The copied migration produced {missing_references} invalid assignment reference(s)."
            )
        if conflicts:
            raise RehearsalFailure(
                "The copied branch data has unresolved assignment-history conflicts: "
                + _conflict_summary(conflicts)
            )

        with closing(connect(scoped)) as db, db:
            initialize_assignment_history(db)
        with closing(connect(scoped)) as db:
            second_digest = _assignment_digest(db)
        if second_digest != first_digest:
            raise RehearsalFailure("The copied R2-11 migration is not repeatable.")
        return {
            "assignments_before": int(before_count),
            "assignments_after": int(first_digest[0]),
            "maximum_assignment_id": int(maximum_assignment_id or 0),
            "history_conflicts": 0,
        }
    finally:
        _drop_schema(target.dsn, schema)


def _read_baseline(dsn: str):
    import psycopg2

    with closing(psycopg2.connect(dsn, connect_timeout=10)) as connection:
        connection.set_session(readonly=True)
        with connection.cursor() as cursor:
            _preflight(cursor)
            schemas = _temporary_schemas(cursor)
            snapshot = _table_snapshot(cursor)
    return schemas, snapshot


def _run_focused_tests(target: RehearsalTarget) -> tuple[int, str]:
    environment = os.environ.copy()
    environment["CRM_TEST_POSTGRES_URL"] = target.dsn
    search_path = [str(ROOT), str(ROOT / "tests")]
    if environment.get("PYTHONPATH"):
        search_path.append(environment["PYTHONPATH"])
    environment["PYTHONPATH"] = os.pathsep.join(search_path)
    command = [
        sys.executable,
        "-B",
        "-m",
        "unittest",
        "-v",
        *FOCUSED_POSTGRES_TESTS,
    ]
    completed = subprocess.run(
        command,
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output = _safe_test_output(
        "\n".join(part for part in (completed.stdout, completed.stderr) if part), target
    )
    return completed.returncode, output


def _completed_test_count(output: str) -> int:
    match = re.search(r"\bRan\s+(\d+)\s+tests?\b", output)
    if match is None or int(match.group(1)) == 0:
        raise RehearsalFailure("The focused PostgreSQL suite did not run any tests.")
    if re.search(r"\bskipped(?:\s|=|'|\")", output, flags=re.IGNORECASE):
        raise RehearsalFailure("The focused PostgreSQL suite skipped one or more tests.")
    return int(match.group(1))


def rehearse(target: RehearsalTarget) -> dict[str, int]:
    before_schemas, before = _read_baseline(target.dsn)
    important = {
        name: before.get(name, (0, ""))[0]
        for name in ("accounts", "people", "assignments", "tasks", "activities", "audit_events")
    }
    print(
        "Read-only branch baseline: "
        + ", ".join(f"{name}={count}" for name, count in important.items())
        + "."
    )
    failure = None
    branch_result = None
    test_count = 0
    try:
        branch_result = _rehearse_branch_data(target)
        print(
            "Copied branch assignment evidence: "
            f"{branch_result['assignments_before']} before, "
            f"{branch_result['assignments_after']} after, no unresolved history conflicts."
        )
        returncode, output = _run_focused_tests(target)
        if output:
            print(output.rstrip())
        if returncode:
            raise RehearsalFailure("One or more focused R2-11 PostgreSQL checks failed.")
        test_count = _completed_test_count(output)
    except Exception as error:  # public preservation is still checked before returning the failure
        failure = error

    after_schemas, after = _read_baseline(target.dsn)
    if after_schemas != before_schemas:
        leftovers = sorted(after_schemas - before_schemas)
        if leftovers:
            raise RehearsalFailure(
                f"Temporary-schema cleanup failed ({len(leftovers)} schema(s) remain)."
            )
        raise RehearsalFailure("The pre-existing temporary-schema inventory changed.")
    if after != before:
        changed = sorted(set(before) | set(after))
        changed = [name for name in changed if before.get(name) != after.get(name)]
        raise RehearsalFailure(
            f"Public-schema preservation failed ({len(changed)} table(s) changed)."
        )
    if failure is not None:
        raise failure
    print("Public-schema row counts and content were preserved; temporary-schema cleanup passed.")
    return {**important, **(branch_result or {}), "tests_run": test_count}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the focused R2-11 migration rehearsal in isolated PostgreSQL schemas."
    )
    parser.add_argument(
        "--production-host",
        required=True,
        help="Known production Neon hostname (hostname only, never a connection string).",
    )
    parser.add_argument(
        "--expected-rehearsal-host",
        required=True,
        help="Expected direct rehearsal hostname (hostname only).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    dsn = os.environ.pop("CRM_R211_REHEARSAL_URL", None)
    if not dsn:
        dsn = getpass.getpass("Paste the full direct R2-11 rehearsal URI (hidden): ")
    try:
        target = validate_target(
            dsn,
            production_hostname=args.production_host,
            expected_rehearsal_hostname=args.expected_rehearsal_host,
        )
        print(f"Safety checks passed for disposable endpoint {target.hostname}.")
        rehearse(target)
    except RehearsalSafetyError as error:
        print(f"STOPPED: {error}", file=sys.stderr)
        return 2
    except RehearsalFailure as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    except Exception:
        print(
            "FAIL: The isolated R2-11 rehearsal could not complete. No connection details were logged.",
            file=sys.stderr,
        )
        return 1
    print("PASS: R2-11 isolated PostgreSQL migration and focused checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
