"""Claim and process staged source runs through storage and reader ports."""

import json
from dataclasses import dataclass
from datetime import timedelta
from typing import Callable, Protocol

from crm_core.account_facts import business_day
from crm_core.directory_fields import DEFAULT_DIRECTORY_POLICY, directory_upload_policy_reason
from crm_core.extraction_validation import event_extraction_flags
from crm_core.ingest import SourceRepository, evaluate_intake, evaluate_saved
from crm_core.source_alerts import dispatch_health_alert
from crm_core.file_uploads import map_row, matches_filters, validation_reason
from organization_identity import organization_host, text_value as _text
from source_schedule import next_calendar_run


LEASE_DURATION = timedelta(minutes=5)
SCHEDULED_RETRY_DELAYS = (60, 120, 240)
SAVED_EXPORT_BATCH_SIZE = 500
REVIEW_RESULTS = {"invalid", "review", "suppressed"}


@dataclass(frozen=True)
class SourceReader:
    input_name: str
    default_policy: dict
    read: Callable[[], list]


class WorkerRepository(Protocol):
    intake: SourceRepository

    def transaction(self): ...
    def expired_runs(self, slugs, observed): ...
    def due_sources(self, observed): ...
    def active_run(self, slug): ...
    def saved_policy(self, slug, default_policy): ...
    def queue_saved(self, slug, input_name, policy): ...
    def schedule_at(self, slug, next_at): ...
    def next_run(self, slugs, observed): ...
    def claim(self, run_id, observed, lease_until): ...
    def owns(self, run): ...
    def health_event(self, source, run_id, kind, message, observed): ...
    def retry(self, run_id, retry_after, message): ...
    def finish(self, run_id, state, observed, *, error=None): ...
    def saved_run(self, run_id): ...
    def file_upload_rows(self, run_id, *, after=None, limit=None): ...
    def file_upload_has_review_results(self, run_id): ...
    def has_staged(self, run_id): ...
    def stage(self, run_id, rows): ...
    def rows(self, run_id, *, after=None, limit=None): ...
    def save_results(self, results): ...
    def save_validation_flags(self, run_id, row_number, flags_json): ...
    def has_review_results(self, run_id): ...
    def replay(self, source, payload): ...
    def remember_progress(self, run_id, cursor, lease_until): ...
    def count_rows(self, run_id): ...
    def recent_row_counts(self, run): ...


def fail_run(store: WorkerRepository, run, message, *, observed, retryable, alert_port=None):
    retry_count = run["retry_count"]
    if run["trigger"] == "scheduled" and retryable and retry_count < len(SCHEDULED_RETRY_DELAYS):
        retry_after = observed + timedelta(seconds=SCHEDULED_RETRY_DELAYS[retry_count])
        store.retry(run["id"], retry_after, message)
    else:
        store.finish(run["id"], "failed", observed, error=message)
        store.health_event(run["source_slug"], run["id"], "failed", message, observed)
        if alert_port is not None:
            dispatch_health_alert(alert_port, source_slug=run["source_slug"], run_id=run["id"],
                                  kind="failed", message=message, occurred_at=observed.isoformat())


def _claim(store: WorkerRepository, readers, observed, *, collectors=None):
    collector_map = collectors or {}
    slugs = tuple(dict.fromkeys((*readers, *collector_map)))
    with store.transaction():
        for run in store.expired_runs(slugs, observed):
            fail_run(store, run, "Worker stopped before finishing. Retry this run.", observed=observed, retryable=True)
        for source in store.due_sources(observed):
            slug = source["slug"]
            reader = readers.get(slug)
            collector = collector_map.get(slug)
            if reader is None and collector is None:
                continue
            active = store.active_run(slug)
            if active:
                store.health_event(slug, active["id"], "skipped",
                                   "Scheduled run skipped because another run is still active.", observed)
            else:
                input_name = reader.input_name if reader is not None else f"{slug}-collector"
                default_policy = reader.default_policy if reader is not None else {}
                store.queue_saved(slug, input_name, store.saved_policy(slug, default_policy))
            next_at = (next_calendar_run(source, observed) if source["cadence"]
                       else observed + timedelta(days=source["schedule_days"]))
            store.schedule_at(slug, next_at)
        run = store.next_run(slugs, observed)
        if run is None:
            return None
        store.claim(run["id"], observed, observed + LEASE_DURATION)
        return dict(run, attempts=run["attempts"] + 1)


def _observe_yield(store: WorkerRepository, run, clock, alert_port=None):
    totals = store.recent_row_counts(run)
    count = store.count_rows(run["id"])
    if len(totals) == 5 and count * 50 < sum(totals) * 3:
        msg = f"The run collected {count} rows, below 30% of the previous five runs' average."
        observed = clock()
        store.health_event(run["source_slug"], run["id"], "low_yield", msg, observed)
        if alert_port is not None:
            dispatch_health_alert(alert_port, source_slug=run["source_slug"], run_id=run["id"],
                                  kind="low_yield", message=msg, occurred_at=observed.isoformat())


def _save_evidence_page(store, run_id, url, raw_html, fallback_payload, fetched_at):
    save = getattr(store, "save_raw_page", None)
    if not url or not callable(save):
        return
    if isinstance(raw_html, str) and raw_html:
        content, kind = raw_html, "html"
    else:
        content = fallback_payload if isinstance(fallback_payload, str) else json.dumps(
            fallback_payload, ensure_ascii=False, sort_keys=True, default=str,
        )
        kind = "payload_json"
    try:
        save(run_id, url, content, fetched_at, content_kind=kind)
    except TypeError:
        save(run_id, url, content, fetched_at)


def _process_saved(store: WorkerRepository, run, config, reader, clock, evaluator, batch_size, timezone_name):
    run_id = run["id"]
    promote = config["phase"] == "promote"
    policy = json.loads(config["policy_json"])
    if not store.has_staged(run_id):
        if promote:
            raise ValueError("The preview has no staged rows. Start a new preview.")
        records = reader.read()
        if not records:
            observed = clock()
            message = "The saved export did not contain any records."
            with store.transaction():
                if store.owns(run):
                    store.health_event(run["source_slug"], run_id, "zero_records", message, observed)
                    fail_run(store, run, message, observed=observed, retryable=False)
            return
        with store.transaction():
            if not store.owns(run):
                return
            store.stage(run_id, enumerate(records, 1))
    cursor = config["last_row"]
    observed_day = business_day(clock(), timezone_name)
    while True:
        with store.transaction():
            if not store.owns(run):
                return
            rows = store.rows(run_id, after=cursor, limit=batch_size)
            if not rows:
                if promote:
                    state = "partial" if store.has_review_results(run_id) else "complete"
                else:
                    state = "ready"
                    _observe_yield(store, run, clock)
                if callable(getattr(store, "run_yield_metrics", None)) and callable(getattr(store, "record_run_metrics", None)):
                    metrics = store.run_yield_metrics(run_id)
                    store.record_run_metrics(run_id, **metrics)
                store.finish(run_id, state, clock())
                return
            changes = []
            for row in rows:
                payload = json.loads(row["payload_json"])
                raw_url = _text(payload.get("source_url") or payload.get("url") or (payload.get("raw") or {}).get("url"))
                _save_evidence_page(store, run_id, raw_url, payload.get("_raw_html"), row["payload_json"], clock())
                decision = store.replay(run["adapter"], payload)
                if (run["adapter"] == "cvent" and "details" in payload
                        and not payload.get("error") and not payload.get("duplicate")):
                    flags = event_extraction_flags(payload["details"], payload.get("domain", ""), observed_day)
                    flags_json = json.dumps(flags, ensure_ascii=False)
                    if flags_json != dict(row).get("validation_flags", "[]"):
                        store.save_validation_flags(run_id, row["row_number"], flags_json)
                    if flags and not decision:
                        preview = evaluator(store.intake, run["adapter"], payload, policy, promote=False)
                        decision = preview if preview[0] == "suppressed" else (
                            "review", "Correct or verify the flagged extraction fields before promotion.",
                        )
                result, detail = decision or evaluator(store.intake, run["adapter"], payload, policy, promote=promote)
                changes.append((result, detail, run_id, row["row_number"]))
            store.save_results(changes)
            cursor = rows[-1]["row_number"]
            store.remember_progress(run_id, cursor, clock() + LEASE_DURATION)


def _apply_source_defaults(payload, defaults):
    if not defaults:
        return payload
    merged = dict(payload)
    for field in ("organization_type", "platform", "region"):
        if not merged.get(field) and defaults.get(field):
            merged[field] = defaults[field]
    if not merged.get("tags") and defaults.get("tags"):
        merged["tags"] = list(defaults["tags"])
    return merged


def _process_intake(store: WorkerRepository, run, clock):
    with store.transaction():
        if not store.owns(run):
            return
        rows = store.rows(run["id"])
        if not rows:
            raise ValueError("The source did not return any rows.")
        read_defaults = getattr(store, "saved_source_defaults", None)
        defaults = read_defaults(run["source_slug"]) if callable(read_defaults) else {}
        read_policy = getattr(store, "optional_policy", None)
        policy = read_policy(run["source_slug"]) if callable(read_policy) else None
        changes = []
        observed_day = business_day(clock(), "UTC")
        for row in rows:
            payload = _apply_source_defaults(json.loads(row["payload_json"]), defaults)
            raw_url = _text(payload.get("source_url") or payload.get("url"))
            _save_evidence_page(store, run["id"], raw_url, payload.get("_raw_html"), row["payload_json"], clock())
            if policy is not None:
                domain = organization_host(_text(payload.get("domain") or payload.get("website")))
                if domain and store.intake.organization_blocked(domain):
                    changes.append(("suppressed", "Domain is on the suppression list.", run["id"], row["row_number"]))
                    continue
                policy_detail = directory_upload_policy_reason(payload, payload, policy)
                if policy_detail:
                    changes.append(("staged", policy_detail, run["id"], row["row_number"]))
                    continue
            if any(k in payload for k in ("start_date", "start_date_iso", "end_date", "organizer_company")):
                details = {
                    "start_date": payload.get("start_date", ""),
                    "start_date_iso": payload.get("start_date_iso", ""),
                    "end_date": payload.get("end_date", ""),
                    "organizer_company": payload.get("organizer_company") or payload.get("name", ""),
                    "organizer_email": payload.get("organizer_email") or payload.get("contact_email", ""),
                }
                flags = event_extraction_flags(details, payload.get("domain") or payload.get("website", ""), observed_day)
                if flags and callable(getattr(store, "save_validation_flags", None)):
                    store.save_validation_flags(run["id"], row["row_number"], json.dumps(flags, ensure_ascii=False))
                    changes.append(("review", "Correct or verify the flagged extraction fields before promotion.", run["id"], row["row_number"]))
                    continue
            result, detail = evaluate_intake(store.intake, run["source_slug"], payload)
            changes.append((result, detail, run["id"], row["row_number"]))
        store.save_results(changes)
        if callable(getattr(store, "run_yield_metrics", None)) and callable(getattr(store, "record_run_metrics", None)):
            store.record_run_metrics(run["id"], **store.run_yield_metrics(run["id"]))
        state = "partial" if any(result in REVIEW_RESULTS for result, *_ in changes) else "complete"
        store.finish(run["id"], state, clock())


def upload_outcome(status, result, detail):
    """Return a single mutually exclusive persisted outcome for one staged file row."""
    if result == "imported":
        return "created" if str(detail or "").startswith("Created") else "merged"
    if result == "unchanged":
        return "unchanged"
    return status


def _process_file_upload(store: WorkerRepository, run, config, clock, batch_size):
    """Promote a confirmed upload in bounded, replay-safe batches via the shared intake use case."""
    run_id = run["id"]
    if not config["confirmed"] or not config["configured"]:
        raise ValueError("Save the upload mapping and confirm its preview before promotion.")
    cursor = int(config["last_row"] or 0)
    filters = config["filters"]
    read_policy = getattr(store, "saved_policy", None)
    confirmed_policy = config.get("policy")
    directory_policy = (
        confirmed_policy
        if isinstance(confirmed_policy, dict)
        else (read_policy("directory", DEFAULT_DIRECTORY_POLICY) if callable(read_policy) else DEFAULT_DIRECTORY_POLICY)
    ) if run["source_slug"] == "directory" else None
    terminal = {"imported", "unchanged"}
    observed_day = business_day(clock(), "UTC")
    while True:
        with store.transaction():
            if not store.owns(run):
                return
            rows = store.file_upload_rows(run_id, after=cursor, limit=batch_size)
            if not rows:
                if callable(getattr(store, "record_run_metrics", None)):
                    save_pages = callable(getattr(store, "raw_pages_count", None))
                    store.record_run_metrics(
                        run_id,
                        pages_fetched=store.raw_pages_count(run_id) if save_pages else None,
                    )
                state = "partial" if store.file_upload_has_review_results(run_id) else "complete"
                store.finish(run_id, state, clock())
                return
            statuses = store.file_upload_statuses(run_id, [row["row_number"] for row in rows])
            changes = []
            for row in rows:
                row_number = row["row_number"]
                raw = json.loads(row["payload_json"])
                state_info = statuses.get(row_number, "staged")
                if isinstance(state_info, tuple):
                    status, existing_detail = state_info
                else:
                    status, existing_detail = state_info, ""
                if status in terminal:
                    continue
                payload = map_row(raw, config["mapping"], config["defaults"], config["keep_columns"],
                                  run_id=run_id, row_number=row_number, source_slug=run["source_slug"],
                                  content_sha256=config["content_sha256"], sheet_name=config["sheet_name"])
                raw_url = _text(payload.get("source_url") or payload.get("url") or raw.get("source_url") or raw.get("url"))
                _save_evidence_page(store, run_id, raw_url, raw.get("_raw_html"), row["payload_json"], clock())
                invalid = validation_reason(payload)
                if invalid:
                    changes.append((run_id, row_number, "invalid", invalid, "invalid", "invalid"))
                    continue
                if status == "duplicate":
                    changes.append((run_id, row_number, "review",
                                    existing_detail or "Duplicate organization row in this file.",
                                    "duplicate", "duplicate"))
                    continue
                event_keys = ("start_date", "start_date_iso", "end_date", "organizer_company")
                if any(k in payload or k in raw for k in event_keys):
                    details = {
                        "start_date": _text(payload.get("start_date") or raw.get("start_date")),
                        "start_date_iso": _text(payload.get("start_date_iso") or raw.get("start_date_iso")),
                        "end_date": _text(payload.get("end_date") or raw.get("end_date")),
                        "organizer_company": _text(
                            payload.get("organizer_company") or raw.get("organizer_company") or payload.get("name")
                        ),
                        "organizer_email": _text(
                            payload.get("organizer_email") or raw.get("organizer_email")
                            or payload.get("contact_email") or raw.get("contact_email")
                        ),
                    }
                    flags = event_extraction_flags(
                        details, payload.get("domain") or payload.get("website") or raw.get("domain", ""), observed_day,
                    )
                    if flags:
                        summary = ", ".join(flag["rule"] for flag in flags)
                        changes.append((
                            run_id, row_number, "review",
                            f"Correct or verify flagged extraction fields before promotion: {summary}.",
                            "review", "review",
                        ))
                        continue
                if directory_policy is not None:
                    domain = organization_host(_text(payload.get("domain") or payload.get("website")))
                    if domain and store.intake.organization_blocked(domain):
                        changes.append((run_id, row_number, "suppressed",
                                        "Domain is on the suppression list.", "suppressed", "suppressed"))
                        continue
                policy_detail = directory_upload_policy_reason(raw, payload, directory_policy) if directory_policy is not None else ""
                if policy_detail or not matches_filters(raw, filters):
                    if status not in {"suppressed", "review"}:
                        changes.append((run_id, row_number, "staged",
                                        policy_detail or "Does not match the current promotion filters.",
                                        "filtered", "filtered"))
                    continue
                result, detail = evaluate_intake(store.intake, run["source_slug"], payload)
                changes.append((run_id, row_number, result, detail, result, upload_outcome(result, result, detail)))
            if changes:
                store.save_file_upload_results(changes)
            cursor = rows[-1]["row_number"]
            store.remember_file_progress(run_id, cursor, clock() + LEASE_DURATION)


def process_next(store: WorkerRepository, readers, clock, *, saved_evaluator=evaluate_saved,
                 batch_size=SAVED_EXPORT_BATCH_SIZE, storage_errors=(), timezone_name="Asia/Kolkata",
                 collectors=None, collector_store=None, alert_port=None):
    collector_map = collectors or {}
    run = _claim(store, readers, clock(), collectors=collector_map)
    if run is None:
        return None
    retryable = (OSError, RuntimeError, *storage_errors)
    try:
        reader = readers.get(run["source_slug"])
        collector = collector_map.get(run["source_slug"])
        upload_config = getattr(store, "file_upload_config", lambda _run_id: None)(run["id"])
        if upload_config is not None:
            _process_file_upload(store, run, upload_config, clock, batch_size)
        elif (collector is not None and collector_store is not None
              and collector_store.collector_state(run["source_slug"])["enabled"]):
            from crm_core.collector_runner import run_collector_cycle
            from crm_core.directory_collector import CollectorCursor, DEFAULT_PROMOTION_MODE

            observed = clock()
            with store.transaction():
                if store.owns(run):
                    cstate = collector_store.collector_state(run["source_slug"])
                    cursor = CollectorCursor.from_dict(cstate["cursor"])
                    saved_pol = store.saved_policy(
                        run["source_slug"],
                        DEFAULT_DIRECTORY_POLICY if run["source_slug"] == "directory" else {},
                    )
                    outcome = run_collector_cycle(
                        collector_store, collector,
                        source_slug=run["source_slug"], run_id=run["id"],
                        source_config={
                            "timezone": timezone_name,
                            "delay_min_seconds": cstate["delay_min_seconds"],
                            "delay_max_seconds": cstate["delay_max_seconds"],
                        },
                        observed_at=observed, today=business_day(observed, timezone_name),
                        mode=cursor.mode,
                        promotion_mode=saved_pol.get("promotion_mode", DEFAULT_PROMOTION_MODE),
                        policy=saved_pol,
                        alert_port=alert_port,
                    )
                    if outcome.get("interrupted"):
                        fail_run(
                            store, run,
                            str(outcome.get("error") or "Collector interrupted; checkpoint saved.")[:240],
                            observed=observed, retryable=True, alert_port=alert_port,
                        )
        elif reader is None:
            _process_intake(store, run, clock)
        else:
            config = store.saved_run(run["id"])
            if config is None:
                raise ValueError("This saved-file run predates full export staging. Start a new preview in Sources.")
            _process_saved(store, run, config, reader, clock, saved_evaluator, batch_size, timezone_name)
    except (ValueError, KeyError, *retryable) as error:
        message = str(error) if isinstance(error, ValueError) else f"{type(error).__name__} while reading source data."
        with store.transaction():
            if store.owns(run):
                fail_run(store, run, message[:240], observed=clock(), retryable=isinstance(error, retryable),
                         alert_port=alert_port)
    return run["id"]
