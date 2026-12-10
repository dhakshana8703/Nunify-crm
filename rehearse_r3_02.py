"""Check additive R3-02 DDL twice on a designated Neon child, then roll it back."""

import argparse
import getpass
import json
import os
import sqlite3
import sys
from contextlib import closing

from crm_store import connect
from hubspot_delivery_store import migrate_delivery
from rehearse_r2_11 import RehearsalFailure, RehearsalSafetyError, validate_target
from rehearse_r3_01 import BUSINESS, SETTINGS, confirm_branch, hostname_only


_REQUIRED_COLUMNS = {
    "accounts": {"hubspot_company_id", "hubspot_portal_id"},
    "people": {"hubspot_contact_id", "hubspot_portal_id"},
    "handoffs": {"hubspot_deal_id", "pushed_at"},
    "hubspot_deliveries": {"handoff_id", "company_id", "contact_id", "deal_id", "note_id",
                           "meeting_id", "pending_create", "existing_deal", "error_code"},
}


def isolated_target(dsn, expected_host, protected_hosts):
    # Validate separately against the current production, parent and Render endpoints.
    # validate_target also rejects pooled connections, alternate options and non-TLS URIs.
    target = None
    for host in protected_hosts:
        target = validate_target(dsn, production_hostname=host, expected_rehearsal_hostname=expected_host)
    if target is None:
        raise RehearsalSafetyError("Supply the protected deployment hostnames.")
    return target


def _columns(db, schema):
    columns = {}
    for table, column in db.execute("""
        SELECT t.relname, a.attname
        FROM pg_catalog.pg_class t
        JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
        LEFT JOIN pg_catalog.pg_attribute a
          ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
        WHERE n.nspname = ? AND t.relkind IN ('r', 'p')
        ORDER BY t.relname, a.attnum
    """, (schema,)):
        names = columns.setdefault(table, [])
        if column is not None:
            names.append(column)
    return columns


def _identifier(name):
    return '"' + name.replace('"', '""') + '"'


def _snapshot(db, schema, columns):
    queries = []
    for table, names in columns.items():
        selected = ", ".join(_identifier(name) for name in names)
        relation = f"{_identifier(schema)}.{_identifier(table)}"
        # Count physical rows once. Inherited children can belong to another schema or server.
        queries.append(f"""
            SELECT ?::text, count(*), md5(COALESCE(string_agg(fingerprint, '' ORDER BY fingerprint), ''))
            FROM (SELECT md5(row_to_json(r)::text) AS fingerprint
                  FROM (SELECT {selected} FROM ONLY {relation}) r) contents
        """)
    rows = db.execute(" UNION ALL ".join(queries), tuple(columns))
    return {name: (count, digest) for name, count, digest in rows}


def rehearse(db):
    db.execute("BEGIN")
    try:
        schema = db.execute("SELECT current_schema()").fetchone()[0]
        # PostgreSQL raises an error if a row policy would hide rows from this role.
        # This transaction-local setting never grants permission to bypass the policy.
        db.execute("SET LOCAL row_security = off")
        original = _columns(db, schema)
        if set(BUSINESS + SETTINGS) - set(original):
            raise RehearsalFailure("Select a child with the existing R3-01 CRM schema.")
        before = _snapshot(db, schema, original)
        first = None
        for _ in range(2):
            migrate_delivery(db)
            current = _columns(db, schema)
            if any(required - set(current.get(table, [])) for table, required in _REQUIRED_COLUMNS.items()):
                raise RehearsalFailure("The expected R3-02 columns are missing.")
            after = _snapshot(db, schema, current)
            if _snapshot(db, schema, original) != before:
                raise RehearsalFailure("A pre-existing CRM record changed.")
            if after["hubspot_deliveries"][0] != before.get("hubspot_deliveries", (0,))[0]:
                raise RehearsalFailure("The upgrade enrolled historical handoffs.")
            if first is not None and after != first:
                raise RehearsalFailure("The repeated migration changed stored data.")
            first = after
    finally:
        db.rollback()
    if original != _columns(db, schema) or before != _snapshot(db, schema, original):
        raise RehearsalFailure("The post-rollback preservation check failed.")
    return {table: count for table, (count, _) in before.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("branch-id", "expected-rehearsal-host", "production-host", "parent-host", "render-host"):
        parser.add_argument("--" + argument, required=True)
    args = parser.parse_args()
    try:
        dsn = os.environ.get("CRM_R302_REHEARSAL_DATABASE_URL")
        if not dsn:
            if not sys.stdin.isatty():
                raise RehearsalSafetyError("Use an interactive terminal or set CRM_R302_REHEARSAL_DATABASE_URL privately.")
            dsn = getpass.getpass("Direct R3-02 child URI (hidden): ")
        protected = [args.production_host, args.parent_host, args.render_host]
        configured = os.environ.get("DATABASE_URL")
        if configured and (host := hostname_only(configured)) and host.endswith(".neon.tech"):
            protected.append(host)
        target = isolated_target(dsn, args.expected_rehearsal_host, protected)
        with closing(connect(target.dsn)) as db:
            confirmed = confirm_branch(db, args.branch_id, target.hostname, args.expected_rehearsal_host)
            counts = rehearse(db)
    except (RehearsalFailure, RehearsalSafetyError) as exc:
        print("STOPPED:", exc, file=sys.stderr)
        return 1
    except (ValueError, sqlite3.Error, EOFError, OSError):
        print("STOPPED: Could not complete the isolated database verification.", file=sys.stderr)
        return 1
    print(json.dumps({"branch_id":args.branch_id,"identity":confirmed,"records_preserved":counts,
                      "migration_runs":2,"rolled_back":True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
