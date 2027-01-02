"""Run CRM jobs with explicitly selected enrichment providers."""

import argparse
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from functools import partial
from pathlib import Path

import worker_status
import workflow_store
from account_facts_store import crm_business_day, initialize_account_facts, refresh_daily_account_facts
from campaign_store import CampaignStore, initialize as initialize_campaigns
from crm_core.campaign import advance_campaign_steps
from account_classification_store import initialize_classification
from crm_core.growth import (
    CRAWL_BATCH_SIZE, QUALIFICATION_BATCH_SIZE, enrich_next, queue_eligible_auto_searches,
    run_nightly_fit_recalculation, run_qualification_batch, run_website_crawl_batch, score_qualification,
)
from crm_core.handoffs import deliver_pending_handoff
from website_crawler import crawl_batch_targets
from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_core.hubspot_outcomes import run_scheduled_hubspot_outcomes
from crm_core.hubspot_sync import NIGHTLY_SCHEDULE, matches_sync_portal, run_scheduled_hubspot_sync
from crm_core.source_alerts import RecordingAlertSink
from crm_core.timing_triggers import DEFAULT_PLANNING_MAX_MONTHS, DEFAULT_PLANNING_MIN_MONTHS, run_timing_triggers
from crm_store import configured_database, connect, initialize, is_postgres
from growth_store import OfflineApollo, SqlGrowthStore, initialize as initialize_growth
from handoff_email import configured_email_delivery
from handoff_store import OfflineAEProvider, SqlHandoffStore, initialize as initialize_handoffs
from hubspot_outcome_provider import HubSpotOutcomeProvider
from hubspot_outcome_store import SqlHubSpotOutcomeStore, initialize as initialize_hubspot_outcomes
from hubspot_store import initialize as initialize_hubspot
from hubspot_sync_provider import HubSpotInboundProvider
from hubspot_sync_store import SqlHubSpotSyncStore, initialize as initialize_hubspot_sync
from source_connectors import CVENT_DIR, DIRECTORY_DIR, configured_saved_exports
from source_run_store import initialize as initialize_sources
from source_schedule import next_calendar_run
from source_worker_service import work_one as process_source_run
from timing_trigger_store import SqlTimingTriggerStore, load_planning_window


def configured_collectors():
    """Return offline-safe collectors only when explicitly configured (never starts live scraping)."""
    fixture_raw = os.environ.get("CRM_COLLECTOR_FIXTURE_JSON", "").strip()
    if not fixture_raw:
        return {}
    import json
    from directory_fixture_collector import FixtureDirectoryCollector

    fixture_path = Path(fixture_raw)
    if not fixture_path.is_file():
        raise ValueError(f"Collector fixture file not found: {fixture_path}")
    data = json.loads(fixture_path.read_text(encoding="utf-8"))
    partitions = data.get("partitions") if isinstance(data, dict) else None
    if not isinstance(partitions, dict):
        raise ValueError("Collector fixture JSON must define a 'partitions' object.")
    return {"directory": FixtureDirectoryCollector(partitions)}


def configured_alert_port():
    """Return an offline alert sink only when explicitly requested (SMTP remains disabled)."""
    mode = os.environ.get("CRM_SOURCE_ALERT_MODE", "").strip().lower()
    if mode in {"", "none", "off"}:
        return None
    if mode == "recording":
        return RecordingAlertSink()
    raise ValueError("CRM_SOURCE_ALERT_MODE supports only 'none' or 'recording' until SMTP delivery is authorized.")


def run_pass(connection, cvent_dir, directory_dir, *, connectors=None, apollo=None,
             send_handoff_email=False, simulate_handoffs=False, hubspot_inbound=None, hubspot_outcomes=None,
             hubspot_portal=None, crawler=None, allow_private_crawl=False, collectors=None, alert_port=None):
    clock = workflow_store.utcnow
    growth = SqlGrowthStore(connection)
    handoffs = SqlHandoffStore(connection)
    mail = configured_email_delivery(handoffs)
    delivery = mail if send_handoff_email else None
    if simulate_handoffs and mail is None and not send_handoff_email:
        delivery = OfflineAEProvider(connection)
    handoff = deliver_pending_handoff(handoffs, delivery, clock=clock) if delivery else None
    if apollo is not None and getattr(apollo, "requires_confirmation", False) is True:
        with growth.atomic():
            queue_eligible_auto_searches(growth, observed=clock())
    credit = enrich_next(growth, apollo if apollo is not None else OfflineApollo(), clock=clock)
    sources = process_source_run(connection, cvent_dir=cvent_dir, directory_dir=directory_dir, connectors=connectors,
                                 clock=clock, collectors=collectors, alert_port=alert_port)
    qualification = run_qualification_batch(growth, partial(score_qualification, growth), clock=clock,
                                            limit=QUALIFICATION_BATCH_SIZE)
    crawl = run_website_crawl_batch(
        growth, crawler if crawler is not None else crawl_batch_targets, clock=clock, limit=CRAWL_BATCH_SIZE,
        allow_private_hosts=allow_private_crawl,
    )
    portal = os.environ.get("CRM_HUBSPOT_TEST_ACCOUNT_ID", "") if hubspot_portal is None else hubspot_portal
    if portal and os.environ.get("CRM_HUBSPOT_ENCRYPTION_KEY"):
        run_scheduled_hubspot_sync(
            SqlHubSpotSyncStore(connection),
            hubspot_inbound if hubspot_inbound is not None else HubSpotInboundProvider(),
            portal, clock=clock,
        )
        run_scheduled_hubspot_outcomes(
            SqlHubSpotOutcomeStore(connection),
            hubspot_outcomes if hubspot_outcomes is not None else HubSpotOutcomeProvider(),
            portal, clock=clock,
        )
    timezone_name = os.environ.get("CRM_BUSINESS_TIMEZONE", "Asia/Kolkata")
    refresh_daily_account_facts(connection, clock())
    with workflow_store.transaction(connection):
        advance_campaign_steps(CampaignStore(connection), crm_business_day(clock()), clock(), timezone_name=timezone_name)
    default_min = int(os.environ.get("CRM_PLANNING_MONTHS_MIN", str(DEFAULT_PLANNING_MIN_MONTHS)))
    default_max = int(os.environ.get("CRM_PLANNING_MONTHS_MAX", str(DEFAULT_PLANNING_MAX_MONTHS)))
    with workflow_store.transaction(connection):
        min_months, max_months = load_planning_window(connection, default_min, default_max)
        observed = clock()
        run_timing_triggers(
            SqlTimingTriggerStore(connection),
            today=crm_business_day(observed),
            observed_at=observed,
            min_months=min_months,
            max_months=max_months,
        )
    run_nightly_fit_recalculation(
        growth,
        clock=clock,
        limit=QUALIFICATION_BATCH_SIZE,
        timezone_name=timezone_name,
    )
    return handoff, credit, sources, (qualification or crawl)


def run_outcome_worker(database, branch, *, once):
    if not is_postgres(database):
        raise SystemExit("The outcome worker requires a PostgreSQL DATABASE_URL for the demo branch.")
    if not branch.startswith("br-"):
        raise SystemExit("Supply the expected Neon branch ID.")
    portal = os.environ.get("CRM_HUBSPOT_TEST_ACCOUNT_ID", "").strip()
    if not portal or not os.environ.get("CRM_HUBSPOT_ENCRYPTION_KEY"):
        raise SystemExit("Configure the HubSpot developer test account and encryption key on the worker.")

    while True:
        try:
            with closing(connect(database)) as db:
                actual = db.execute("SELECT current_setting('neon.branch_id', true)").fetchone()[0]
                if actual != branch:
                    raise SystemExit("The connected database does not match the expected Neon branch.")
                store = SqlHubSpotOutcomeStore(db)
                if not matches_sync_portal(portal, store.portal_id()) or not store.connected():
                    raise SystemExit("The saved HubSpot connection does not match the configured test portal.")
                store.credentials()  # Check the vault before the scheduler can claim a run.
                result = run_scheduled_hubspot_outcomes(store, HubSpotOutcomeProvider(), portal,
                                                      clock=workflow_store.utcnow)
                state = store.sync_state()
        except SafeHubSpotFailure:
            raise SystemExit("The worker cannot decrypt the saved HubSpot Service Key.") from None
        except sqlite3.Error:
            raise SystemExit("Check the demo database connection and applied R3-05 migration.") from None

        status = result["status"] if result else "not due"
        if status == "ok":
            print(f"R3-05 synced: updated={result['updated']} missing={result['missing']} recycled={result['recycled']}",
                  flush=True)
        elif status == "failed" or (status == "not due" and state["status"] == "failed"):
            message = f"R3-05 sync failed. Next scheduled attempt: {state.get('next_run_at')}."
            if once:
                raise SystemExit(message)
            print(message, flush=True)
        else:
            print(f"R3-05 sync {status}.", flush=True)
        if once:
            return

        now = workflow_store.utcnow()
        wake_at = state.get("lease_until") if status == "busy" else state.get("next_run_at")
        due = datetime.fromisoformat(wake_at) if wake_at else next_calendar_run(NIGHTLY_SCHEDULE, now)
        time.sleep(max(1, (due - now).total_seconds()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="SQLite file or PostgreSQL URL. Defaults to DATABASE_URL when set.")
    parser.add_argument("--cvent-dir", type=Path, default=CVENT_DIR)
    parser.add_argument("--directory-dir", type=Path, default=DIRECTORY_DIR)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="Simulate Apollo and use a local AE inbox when email is disabled.")
    mode.add_argument("--live-apollo", action="store_true", help="Allow real Apollo lookups and credit usage.")
    mode.add_argument("--hubspot-outcomes-branch", metavar="BRANCH_ID",
                      help="Run only the scheduled HubSpot deal outcome sync on this Neon branch.")
    parser.add_argument("--once", action="store_true", help="Drain current jobs and exit.")
    parser.add_argument("--send-handoff-email", action="store_true", help="Allow configured handoff notification email.")
    args = parser.parse_args()
    if args.hubspot_outcomes_branch is not None:
        if args.send_handoff_email:
            parser.error("The outcome worker does not deliver handoff email.")
        return run_outcome_worker(args.db or configured_database(), args.hubspot_outcomes_branch, once=args.once)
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
    collectors = configured_collectors()
    alert_port = configured_alert_port()
    initialize(database)
    with closing(connect(database)) as connection:
        workflow_store.initialize(connection)
        initialize_handoffs(connection)
        initialize_sources(connection)
        initialize_growth(connection)
        initialize_hubspot(connection)
        initialize_hubspot_sync(connection)
        initialize_hubspot_outcomes(connection)
        initialize_campaigns(connection)
        initialize_account_facts(connection)
        initialize_classification(connection)
        if collectors:
            from collector_store import initialize_collector

            initialize_collector(connection)
        next_status_update = 0
        while True:
            try:
                handoff, credit, sources, qualification = run_pass(
                    connection, args.cvent_dir, args.directory_dir, connectors=connectors, apollo=apollo,
                    send_handoff_email=args.send_handoff_email, simulate_handoffs=args.offline,
                    collectors=collectors or None, alert_port=alert_port,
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
