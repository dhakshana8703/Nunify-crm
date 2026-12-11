"""Run CRM jobs with explicitly selected enrichment providers."""

import argparse
import os
import sqlite3
import time
from contextlib import closing
from functools import partial
from pathlib import Path

import worker_status
import workflow_store
from account_facts_store import initialize_account_facts, refresh_daily_account_facts
from crm_core.growth import QUALIFICATION_BATCH_SIZE, enrich_next, run_qualification_batch, score_qualification
from crm_core.handoffs import deliver_pending_handoff
from crm_core.hubspot_sync import run_scheduled_hubspot_sync
from crm_store import configured_database, connect, initialize
from growth_store import OfflineApollo, SqlGrowthStore, initialize as initialize_growth
from handoff_email import configured_email_delivery
from handoff_store import OfflineAEProvider, SqlHandoffStore, initialize as initialize_handoffs
from hubspot_store import initialize as initialize_hubspot
from hubspot_sync_provider import HubSpotInboundProvider
from hubspot_sync_store import SqlHubSpotSyncStore, initialize as initialize_hubspot_sync
from source_connectors import CVENT_DIR, DIRECTORY_DIR, configured_saved_exports
from source_run_store import initialize as initialize_sources
from source_worker_service import work_one as process_source_run


def run_pass(connection, cvent_dir, directory_dir, *, connectors=None, apollo=None,
             send_handoff_email=False, simulate_handoffs=False, hubspot_inbound=None, hubspot_portal=None):
    clock = workflow_store.utcnow
    growth = SqlGrowthStore(connection)
    handoffs = SqlHandoffStore(connection)
    mail = configured_email_delivery(handoffs)
    delivery = mail if send_handoff_email else None
    if simulate_handoffs and mail is None and not send_handoff_email:
        delivery = OfflineAEProvider(connection)
    handoff = deliver_pending_handoff(handoffs, delivery, clock=clock) if delivery else None
    credit = enrich_next(growth, apollo if apollo is not None else OfflineApollo(), clock=clock)
    sources = process_source_run(connection, cvent_dir=cvent_dir, directory_dir=directory_dir, connectors=connectors,
                                 clock=clock)
    qualification = run_qualification_batch(growth, partial(score_qualification, growth), clock=clock,
                                            limit=QUALIFICATION_BATCH_SIZE)
    portal = os.environ.get("CRM_HUBSPOT_TEST_ACCOUNT_ID", "") if hubspot_portal is None else hubspot_portal
    if portal and os.environ.get("CRM_HUBSPOT_ENCRYPTION_KEY"):
        run_scheduled_hubspot_sync(
            SqlHubSpotSyncStore(connection),
            hubspot_inbound if hubspot_inbound is not None else HubSpotInboundProvider(),
            portal, clock=clock,
        )
    refresh_daily_account_facts(connection, clock())
    return handoff, credit, sources, qualification


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="SQLite file or PostgreSQL URL. Defaults to DATABASE_URL when set.")
    parser.add_argument("--cvent-dir", type=Path, default=CVENT_DIR)
    parser.add_argument("--directory-dir", type=Path, default=DIRECTORY_DIR)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="Simulate Apollo and use a local AE inbox when email is disabled.")
    mode.add_argument("--live-apollo", action="store_true", help="Allow real Apollo lookups and credit usage.")
    parser.add_argument("--once", action="store_true", help="Drain current jobs and exit.")
    parser.add_argument("--send-handoff-email", action="store_true", help="Allow configured handoff notification email.")
    args = parser.parse_args()
    if args.send_handoff_email and os.environ.get("CRM_HANDOFF_EMAIL_ENABLED") != "1":
        parser.error("Email notifications require CRM_HANDOFF_EMAIL_ENABLED=1.")
    apollo = None
    if args.live_apollo:
        from apollo_provider import ApolloProvider

        key = os.environ.get("APOLLO_API_KEY", "").strip()
        if not key:
            parser.error("Set APOLLO_API_KEY for --live-apollo.")
        apollo = ApolloProvider(key)
    database = args.db or configured_database()
    connectors = configured_saved_exports(cvent_dir=args.cvent_dir, directory_dir=args.directory_dir)
    initialize(database)
    with closing(connect(database)) as connection:
        workflow_store.initialize(connection)
        initialize_handoffs(connection)
        initialize_sources(connection)
        initialize_growth(connection)
        initialize_hubspot(connection)
        initialize_hubspot_sync(connection)
        initialize_account_facts(connection)
        next_status_update = 0
        while True:
            try:
                handoff, credit, sources, qualification = run_pass(
                    connection, args.cvent_dir, args.directory_dir, connectors=connectors, apollo=apollo,
                    send_handoff_email=args.send_handoff_email, simulate_handoffs=args.offline,
                )
                observed_at = time.monotonic()
                if observed_at >= next_status_update:
                    worker_status.record_pass(connection)
                    next_status_update = observed_at + 30
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                    raise
                connection.rollback()
                print("SQLite is busy. Retrying the worker pass.", flush=True)
                time.sleep(2)
                continue
            if handoff:
                print(f"Handoff {handoff['id']} - {handoff['status']}", flush=True)
            if credit:
                print(f"Processed enrichment job {credit}", flush=True)
            if sources:
                print(f"Processed source run {sources}", flush=True)
            if qualification:
                print(f"Processed qualification batch for job {qualification}", flush=True)
            if not (handoff or credit or sources or qualification):
                if args.once:
                    break
                time.sleep(2)


if __name__ == "__main__":
    main()
