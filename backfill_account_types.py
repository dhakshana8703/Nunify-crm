"""Preview or apply R1-07 deterministic account organization-type backfill."""

import argparse
import getpass
import json
import sys
from contextlib import closing
from pathlib import Path

from werkzeug.security import check_password_hash

from account_classification_store import SqlAccountClassificationStore, initialize_classification
from account_store import user_for_login
from crm_core.account_classification import apply_classification_backfill, plan_classification_backfill
from crm_store import connect, is_postgres
from workflow_store import transaction, utcnow


def _report_database(database):
    with closing(connect(database, read_only=True)) as connection:
        store = SqlAccountClassificationStore(connection)
        return plan_classification_backfill(store.accounts(), store.signals(), store.config())


def _apply_database(database, *, expected, email, password):
    with closing(connect(database)) as connection:
        initialize_classification(connection)
        with transaction(connection):
            actor = user_for_login(connection, email)
            if actor is None or not actor["active"] or actor["role"] != "admin" or not check_password_hash(actor["password_hash"], password):
                raise PermissionError("An active Admin sign-in is required to apply account type classification.")
            return apply_classification_backfill(
                SqlAccountClassificationStore(connection),
                expected=expected,
                actor_id=actor["id"],
                observed=utcnow(),
            )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="Existing SQLite database file or PostgreSQL URL.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Print the classification plan without writes (default).")
    mode.add_argument("--apply", action="store_true", help="Apply a reviewed plan as an active Admin.")
    parser.add_argument("--expect", help="Fingerprint from the dry run.")
    parser.add_argument("--admin-email", help="Active CRM Admin email for applying the backfill.")
    options = parser.parse_args(argv)
    if options.apply and not (options.expect and options.admin_email):
        parser.error("--apply requires --expect and --admin-email")
    if not is_postgres(options.db) and not Path(options.db).is_file():
        parser.error("Choose an existing CRM database file or a PostgreSQL connection URL.")
    try:
        if options.apply:
            report = _apply_database(
                options.db,
                expected=options.expect,
                email=options.admin_email.strip(),
                password=getpass.getpass("Admin password: "),
            )
        else:
            report = _report_database(options.db)
    except (PermissionError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
