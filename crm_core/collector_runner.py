"""Pure R1-13 collector orchestration: incremental cursor, full refresh, change/gone detection, alerts, event tasks."""

from __future__ import annotations

from datetime import timedelta
from typing import Mapping

from crm_core.account_facts import verified_event_date
from crm_core.calendar_dates import offset_months
from crm_core.directory_collector import (
    DEFAULT_PROMOTION_MODE,
    CollectorCursor,
    CollectorPort,
    advance_cursor,
    compute_gone_updates,
    evaluate_listing_delta,
    listing_content_hash,
    reset_cursor_for_full_refresh,
)
from crm_core.source_alerts import SourceAlertPort, dispatch_health_alert
from crm_core.task_fields import task_due_at


DEFAULT_PLANNING_MIN_MONTHS = 4
DEFAULT_PLANNING_MAX_MONTHS = 9


def event_task_request_key(account_id: int, event_date: str) -> str:
    return f"source-event:{account_id}:{event_date}"


def in_event_window(event_date_raw, today, *, min_months=DEFAULT_PLANNING_MIN_MONTHS,
                    max_months=DEFAULT_PLANNING_MAX_MONTHS) -> bool:
    event_day = verified_event_date(event_date_raw)
    if event_day is None or event_day < today:
        return False
    return offset_months(today, min_months) <= event_day <= offset_months(today, max_months)


def run_collector_cycle(
    store,
    collector: CollectorPort,
    *,
    source_slug: str,
    run_id: int,
    source_config: Mapping[str, object],
    observed_at,
    today,
    mode: str = "incremental",
    promotion_mode: str = DEFAULT_PROMOTION_MODE,
    policy: Mapping[str, object] | None = None,
    alert_port: SourceAlertPort | None = None,
    min_months: int = DEFAULT_PLANNING_MIN_MONTHS,
    max_months: int = DEFAULT_PLANNING_MAX_MONTHS,
) -> dict:
    """Execute one built-in collector cycle against storage ports without direct SQL or HTTP."""
    state = store.collector_state(source_slug)
    if not state["enabled"]:
        return {"skipped": True, "reason": "Source collector is disabled."}
    cursor = CollectorCursor.from_dict(state["cursor"])
    if mode == "full" and cursor.mode != "full":
        cursor = reset_cursor_for_full_refresh(cursor)
    elif mode == "incremental" and cursor.mode == "full":
        cursor = CollectorCursor(
            mode="incremental",
            partition_key=cursor.partition_key,
            last_page=cursor.last_page,
            last_updated_watermark=cursor.last_updated_watermark,
            last_full_run_at=cursor.last_full_run_at,
        )

    result = collector.run(source_config, cursor.to_dict())
    records = list(result.get("records") or ())
    new_cursor_raw = result.get("new_cursor") or {}
    interrupted = bool(result.get("interrupted"))
    all_complete = bool(result.get("all_partitions_complete", mode == "full")) and not interrupted
    stats = dict(result.get("stats") or {})
    observed_iso = observed_at.isoformat()

    if not records and not interrupted:
        message = f"Collector '{source_slug}' returned zero records."
        store.record_health_event(source_slug, run_id, "zero_records", message, observed_at)
        if alert_port is not None:
            dispatch_health_alert(
                alert_port, source_slug=source_slug, run_id=run_id,
                kind="zero_records", message=message, occurred_at=observed_iso,
            )
        store.record_run_metrics(
            run_id,
            pages_fetched=int(stats.get("pages_fetched") or 0),
            accounts_new=0, accounts_merged=0, errors=int(stats.get("errors") or 0),
        )
        store.finish_run(run_id, "failed", observed_at, error=message)
        return {"skipped": False, "state": "failed", "zero_records": True, "counts": {}}

    existing_states = store.listing_states(source_slug)
    seen_ids = set()
    promoted_crawl_ids: list[int] = []
    counts = {
        "new": 0, "changed": 0, "unchanged": 0, "gone": 0,
        "staged": 0, "created": 0, "merged": 0,
        "suppressed": 0, "review": 0, "invalid": 0,
        "crawls_queued": 0, "tasks_created": 0,
    }
    pages_fetched = int(stats.get("pages_fetched") or 0)
    effective_mode = "automatic" if promotion_mode == "automatic" else "preview"

    for row_number, record in enumerate(records, 1):
        source_id = str(record.get("source_id") or record.get("source_url") or row_number).strip()
        seen_ids.add(source_id)
        if record.get("source_url"):
            raw_html = record.get("_raw_html")
            if isinstance(raw_html, str) and raw_html:
                raw_content, content_kind = raw_html, "html"
            else:
                import json

                raw_content = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
                content_kind = "payload_json"
            try:
                store.save_raw_page(
                    run_id, str(record["source_url"]), raw_content, observed_at, content_kind=content_kind,
                )
            except TypeError:
                store.save_raw_page(run_id, str(record["source_url"]), raw_content, observed_at)
            if not stats.get("pages_fetched"):
                pages_fetched += 1
        digest = listing_content_hash(record)
        prev = existing_states.get(source_id)
        delta = evaluate_listing_delta(prev["content_hash"] if prev else None, digest)
        counts[delta] += 1
        region = str(record.get("collection_region") or "International")
        if region not in {"US", "Canada", "International"}:
            region = "International"
        store.upsert_listing_state(
            source_slug=source_slug,
            source_id=source_id,
            content_hash=digest,
            last_updated_text=str(record.get("last_updated") or ""),
            run_id=run_id,
            collection_region=region,
        )
        if delta != "unchanged":
            try:
                outcome = store.promote_or_stage_record(
                    source_slug, run_id, row_number, record,
                    promotion_mode=effective_mode, policy=policy,
                )
            except TypeError:
                outcome = store.promote_or_stage_record(source_slug, run_id, row_number, record)
            status = outcome.get("status", "review")
            if status in counts:
                counts[status] += 1
            account_id = outcome.get("account_id")
            if (effective_mode == "automatic" and account_id and not outcome.get("suppressed")
                    and status in {"created", "merged"} and outcome.get("eligible_for_crawl", True)):
                if account_id not in promoted_crawl_ids:
                    promoted_crawl_ids.append(account_id)
            event_date = record.get("start_date") or record.get("start_date_iso")
            if (account_id and event_date and outcome.get("owner_id")
                    and not outcome.get("suppressed")
                    and in_event_window(event_date, today, min_months=min_months, max_months=max_months)):
                key = event_task_request_key(account_id, str(event_date))
                if not store.task_exists(key):
                    due_on = today.isoformat()
                    store.create_event_task(
                        account_id=account_id,
                        owner_id=outcome["owner_id"],
                        request_key=key,
                        title=f"Upcoming event: {(record.get('event_name') or record.get('name') or 'Event')[:100]} on {event_date}",
                        due_on=due_on,
                        due_at=task_due_at(due_on, outcome.get("owner_timezone") or "UTC"),
                        created_at=observed_at,
                    )
                    counts["tasks_created"] += 1

    # Chain newly promoted eligible accounts into the existing R4-03 website crawl queue (respects D5).
    crawl_job_id = None
    if promoted_crawl_ids and callable(getattr(store, "queue_website_crawls", None)):
        crawl_job_id = store.queue_website_crawls(promoted_crawl_ids, observed_at)
        if crawl_job_id is not None:
            counts["crawls_queued"] = len(promoted_crawl_ids)

    # Three-run missing-listing detection runs ONLY on completed full refreshes (never deletes accounts).
    gone_updates = compute_gone_updates(
        existing_states, seen_ids,
        mode=cursor.mode, run_state="failed" if interrupted else "complete",
        all_partitions_complete=all_complete,
    )
    for sid, change in gone_updates.items():
        if change["status"] == "gone" and existing_states[sid]["status"] != "gone":
            counts["gone"] += 1
        store.update_listing_presence(source_slug, sid, change["missing_runs"], change["status"])

    next_cursor = advance_cursor(
        cursor,
        partition_key=str(new_cursor_raw.get("partition_key") if "partition_key" in new_cursor_raw else cursor.partition_key),
        page=int(new_cursor_raw.get("last_page") if new_cursor_raw.get("last_page") is not None else cursor.last_page),
        watermark=str(new_cursor_raw.get("last_updated_watermark") or cursor.last_updated_watermark),
    )
    saved_cursor = next_cursor.to_dict()
    if cursor.mode == "full" and all_complete:
        saved_cursor["mode"] = "incremental"
        saved_cursor["last_full_run_at"] = observed_iso
    store.save_collector_cursor(source_slug, saved_cursor, observed_at)

    if interrupted:
        err_msg = str(result.get("error") or "Collector interrupted before finishing; cursor checkpoint saved.")
        store.record_run_metrics(
            run_id,
            pages_fetched=pages_fetched,
            accounts_new=counts["created"],
            accounts_merged=counts["merged"],
            errors=int(stats.get("errors") or 1),
        )
        return {
            "skipped": False, "interrupted": True, "error": err_msg,
            "state": "failed", "zero_records": False, "counts": counts,
            "cursor": saved_cursor, "crawl_job_id": crawl_job_id,
        }

    # Low-yield check against average of last 5 completed runs (< 30%).
    recent = store.recent_completed_counts(source_slug, run_id)
    if len(recent) == 5 and len(records) * 50 < sum(recent) * 3:
        msg = f"Run collected {len(records)} records, below 30% of the previous five runs' average."
        store.record_health_event(source_slug, run_id, "low_yield", msg, observed_at)
        if alert_port is not None:
            dispatch_health_alert(
                alert_port, source_slug=source_slug, run_id=run_id,
                kind="low_yield", message=msg, occurred_at=observed_iso,
            )

    has_exceptions = bool(counts["review"] or counts["invalid"] or counts["suppressed"])
    if effective_mode == "preview" and (counts["staged"] or not (counts["created"] or counts["merged"])):
        final_state = "ready" if counts["staged"] else ("partial" if has_exceptions else "complete")
    else:
        final_state = "partial" if has_exceptions else "complete"
    store.record_run_metrics(
        run_id,
        pages_fetched=pages_fetched,
        accounts_new=counts["created"],
        accounts_merged=counts["merged"],
        errors=counts["review"] + counts["invalid"],
    )
    store.finish_run(run_id, final_state, observed_at)
    return {
        "skipped": False, "interrupted": False, "state": final_state,
        "zero_records": False, "counts": counts, "cursor": saved_cursor, "crawl_job_id": crawl_job_id,
    }
