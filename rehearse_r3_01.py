"""Rehearse additive R3-01 DDL and roll it back on the designated Neon branch."""

import argparse
import getpass
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from urllib.parse import urlsplit

from crm_store import connect
from hubspot_store import create_schema
from rehearse_r2_11 import RehearsalFailure, validate_target


BUSINESS = ("users", "accounts", "people", "account_work", "assignments", "activities", "handoffs")
SETTINGS = ("hubspot_settings", "hubspot_ae_mappings")


def hostname_only(dsn):
    try:
        return urlsplit(dsn.strip()).hostname
    except ValueError:
        # urllib can include the entire authority (including the password) in
        # errors about malformed Unicode. Keep that diagnostic inside the process.
        raise RehearsalFailure("Use a valid direct PostgreSQL connection string.") from None


def confirm_branch(db, branch_id, hostname, confirmed_hostname):
    if not re.fullmatch(r"br-[a-z0-9-]+", branch_id):
        raise RehearsalFailure("Copy the rehearsal branch ID from the Neon branch overview.")
    reported = db.execute("SELECT current_setting('neon.branch_id', true)").fetchone()[0]
    if reported and reported != branch_id:
        raise RehearsalFailure("The reported Neon branch does not match the requested branch ID.")
    if confirmed_hostname and confirmed_hostname.strip().lower() != hostname:
        raise RehearsalFailure("The connection does not match the independently supplied rehearsal hostname.")
    if reported:
        return "server branch ID"
    if not confirmed_hostname:
        raise RehearsalFailure("This server does not expose a branch ID. Supply --expected-rehearsal-host "
                               "from Connect on the intended Neon branch.")
    return "operator-confirmed branch hostname"


def snapshot(db, tables, *, optional=False):
    # The fixed table lists are the only identifiers interpolated here. The database
    # returns counts and fingerprints, never credentials, contact details or activity text.
    result = {}
    for table in tables:
        if optional and not db.execute("SELECT to_regclass(?)", (table,)).fetchone()[0]:
            result[table] = None
            continue
        row = db.execute(f"""
            SELECT count(*), md5(COALESCE(string_agg(fingerprint, '' ORDER BY fingerprint), ''))
            FROM (SELECT md5(row_to_json(r)::text) AS fingerprint FROM {table} r) AS contents
        """).fetchone()
        result[table] = tuple(row)
    return result


def rehearse(db):
    db.execute("BEGIN")
    try:
        before = snapshot(db, BUSINESS)
        original_settings = snapshot(db, SETTINGS, optional=True)
        create_schema(db)
        first = snapshot(db, SETTINGS)
        create_schema(db)
        if first != snapshot(db, SETTINGS) or before != snapshot(db, BUSINESS):
            raise RehearsalFailure("The repeated migration changed existing records.")
        if any(value is not None and first[name] != value for name, value in original_settings.items()):
            raise RehearsalFailure("The migration changed existing HubSpot settings.")
    finally:
        db.rollback()
    if original_settings != snapshot(db, SETTINGS, optional=True) or before != snapshot(db, BUSINESS):
        raise RehearsalFailure("The rollback preservation check failed.")
    return {table: info[0] for table, info in before.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch-id", required=True)
    parser.add_argument("--expected-rehearsal-host")
    parser.add_argument("--production-host")
    parser.add_argument("--check-connection", action="store_true",
                        help="Verify the selected Neon branch on a read-only connection and exit.")
    args = parser.parse_args()
    try:
        dsn = os.environ.get("CRM_R301_REHEARSAL_DATABASE_URL")
        if not dsn:
            if not sys.stdin.isatty():
                raise RehearsalFailure("Run in an interactive terminal for the hidden connection prompt.")
            dsn = getpass.getpass("Direct Neon R3-01 rehearsal connection string (hidden): ")
        hostname = hostname_only(dsn)
        production = args.production_host or os.environ.get("CRM_PRODUCTION_HOST") or input(
            "Production hostname only (excluded from rehearsal): ")
        target = validate_target(dsn, production_hostname=production, expected_rehearsal_hostname=(
            args.expected_rehearsal_host or hostname))
        # Protect a currently configured CRM target, including a demo service.
        configured = os.environ.get("DATABASE_URL")
        configured_host = hostname_only(configured) if configured else None
        if configured_host:
            configured_id = configured_host.split(".")[0].removesuffix("-pooler")
            if configured_id == target.endpoint_id:
                raise RehearsalFailure("The selected branch is the configured CRM endpoint.")
        with closing(connect(target.dsn, read_only=args.check_connection)) as db:
            how = confirm_branch(db, args.branch_id, target.hostname, args.expected_rehearsal_host)
            if args.check_connection:
                print(json.dumps({"branch_id": args.branch_id, "target_check": how, "mode": "read_only"}))
                print("PASS: Neon rehearsal connection verified.")
                return 0
            counts = rehearse(db)
    except (RehearsalFailure, ValueError, sqlite3.Error, EOFError) as error:
        print(f"STOPPED: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"branch_id": args.branch_id, "target_check": how, "records_preserved": counts}))
    print("PASS: R3-01 migration, repeat execution and rollback verified.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
