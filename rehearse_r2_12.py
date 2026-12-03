"""Rehearse the audit migration on a disposable branch's data, then roll it back."""

import argparse
import getpass
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from uuid import uuid4

from audit_log_store import ENTITY_ACTIONS, initialize_audit_log
from crm_store import connect
from rehearse_r2_11 import RehearsalFailure, validate_target


def _audit_digest(db):
    digest = hashlib.sha256()
    for row in db.execute("SELECT row_to_json(a)::text FROM audit_log a ORDER BY id"):
        digest.update(row[0].encode("utf-8"))
        digest.update(b"\n")
    return digest.digest()


def rehearse_audit_data(db):
    # The source identifier is quoted by PostgreSQL. The destination is generated here.
    source = db.execute("SELECT quote_ident(current_schema())").fetchone()[0]
    copy = f"nunify_r212_{uuid4().hex}"
    db.execute("SET default_transaction_isolation TO 'repeatable read'")
    db.execute("BEGIN")
    try:
        has_projection = db.execute("SELECT to_regclass(?)", (f"{source}.audit_log",)).fetchone()[0]
        db.execute(f"CREATE SCHEMA {copy}")
        db.execute(f"SET LOCAL search_path TO {copy}, pg_catalog")
        db.execute(f"CREATE TABLE users AS SELECT id FROM {source}.users")
        db.execute("ALTER TABLE users ADD PRIMARY KEY (id)")
        db.execute(f"""CREATE TABLE audit_events AS
            SELECT id, actor_id, account_id, action, details, created_at FROM {source}.audit_events""")
        db.execute("ALTER TABLE audit_events ADD PRIMARY KEY (id)")
        existing = 0
        if has_projection:
            db.execute(f"""CREATE TABLE audit_log (
                LIKE {source}.audit_log INCLUDING INDEXES INCLUDING CONSTRAINTS)""")
            db.execute(f"INSERT INTO audit_log SELECT * FROM {source}.audit_log")
            existing = db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        initialize_audit_log(db)
        if has_projection and db.execute(f"""
            SELECT EXISTS (SELECT id FROM {source}.audit_log EXCEPT SELECT id FROM audit_log)
        """).fetchone()[0]:
            raise RehearsalFailure("The migration lost an existing audit entry.")
        actions = tuple(ENTITY_ACTIONS)
        marks = ", ".join("?" for _ in actions)
        expected, missing = db.execute(f"""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE a.id IS NULL)
            FROM audit_events e LEFT JOIN audit_log a
              ON a.id=e.id AND a.action=e.action AND a.user_id=e.actor_id
            WHERE e.action IN ({marks})
        """, actions).fetchone()
        if missing:
            raise RehearsalFailure("A sensitive event is missing its corresponding audit entry.")
        first = _audit_digest(db)
        initialize_audit_log(db)
        if _audit_digest(db) != first:
            raise RehearsalFailure("The second migration changed the audit log.")
        total, unverified = db.execute("""
            SELECT COUNT(*), COUNT(*) FILTER (WHERE at_verified=0) FROM audit_log
        """).fetchone()
    finally:
        db.rollback()
    if db.execute("SELECT to_regnamespace(?)", (copy,)).fetchone()[0] is not None:
        raise RehearsalFailure("The rehearsal schema was not rolled back.")
    return {"existing_entries": existing, "supported_events": expected,
            "projected_entries": total, "unverified_times": unverified}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--production-host", required=True)
    parser.add_argument("--expected-rehearsal-host", required=True)
    args = parser.parse_args()
    try:
        target = validate_target(getpass.getpass("Direct R2-12 rehearsal URI (hidden): "),
                                 production_hostname=args.production_host,
                                 expected_rehearsal_hostname=args.expected_rehearsal_host)
        with closing(connect(target.dsn)) as db:
            result = rehearse_audit_data(db)
    except (RehearsalFailure, ValueError, sqlite3.Error) as error:
        print(f"STOPPED: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    print("PASS: R2-12 branch-data migration, repeat execution and cleanup.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
