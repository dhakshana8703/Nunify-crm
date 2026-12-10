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
from rehearse_r3_01 import BUSINESS, RELATED_HISTORY, SETTINGS, confirm_branch, hostname_only


_TRACKED = (*BUSINESS, *RELATED_HISTORY, *SETTINGS, "hubspot_deliveries")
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


def _columns(db):
    columns = {}
    for table, column in db.execute("""
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema=current_schema() ORDER BY table_name, ordinal_position
    """):
        if table in _TRACKED:
            columns.setdefault(table, []).append(column)
    return columns


def _snapshot(db, columns):
    queries = []
    for table, names in columns.items():
        # Table names are allowlisted and column names come from the live catalog.
        selected = ", ".join('"' + name.replace('"', '""') + '"' for name in names)
        queries.append(f"""
            SELECT '{table}', count(*), md5(COALESCE(string_agg(fingerprint, '' ORDER BY fingerprint), ''))
            FROM (SELECT md5(row_to_json(r)::text) AS fingerprint
                  FROM (SELECT {selected} FROM {table}) r) contents
        """)
    return {name: (count, digest) for name, count, digest in db.execute(" UNION ALL ".join(queries))}


def rehearse(db):
    db.execute("BEGIN")
    try:
        original = _columns(db)
        if set(BUSINESS + SETTINGS) - set(original):
            raise RehearsalFailure("Select a child with the existing R3-01 CRM schema.")
        before = _snapshot(db, original)
        first = None
        for _ in range(2):
            migrate_delivery(db)
            current = _columns(db)
            if any(required - set(current.get(table, [])) for table, required in _REQUIRED_COLUMNS.items()):
                raise RehearsalFailure("The expected R3-02 columns are missing.")
            after = _snapshot(db, current)
            if _snapshot(db, original) != before:
                raise RehearsalFailure("A pre-existing CRM record changed.")
            if after["hubspot_deliveries"][0] != before.get("hubspot_deliveries", (0,))[0]:
                raise RehearsalFailure("The upgrade enrolled historical handoffs.")
            if first is not None and after != first:
                raise RehearsalFailure("The repeated migration changed stored data.")
            first = after
    finally:
        db.rollback()
    if original != _columns(db) or before != _snapshot(db, original):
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
