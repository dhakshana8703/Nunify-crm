"""Pure business rules for R5-06 planning-window timing triggers."""

from __future__ import annotations

from datetime import timedelta

from crm_core.account_facts import verified_event_date
from crm_core.calendar_dates import offset_months
from crm_core.task_fields import task_due_at


DEFAULT_PLANNING_MIN_MONTHS = 4
DEFAULT_PLANNING_MAX_MONTHS = 9
MAX_PLANNING_MONTHS = 36
INACTIVITY_DAYS = 30
FALLBACK_EVENT_NAME = "Upcoming event"
IN_WINDOW_UNASSIGNED_LABEL = "In window - unassigned"


def validate_planning_window(min_raw, max_raw) -> tuple[int, int]:
    """Validate configurable month bounds for the buying/planning window."""
    try:
        min_months = int(str(min_raw).strip())
        max_months = int(str(max_raw).strip())
    except (TypeError, ValueError) as error:
        raise ValueError("Enter whole-number planning window months.") from error
    if min_months < 0 or max_months < 0:
        raise ValueError("Planning window months cannot be negative.")
    if min_months > max_months:
        raise ValueError("Minimum planning window months must be less than or equal to maximum.")
    if max_months > MAX_PLANNING_MONTHS:
        raise ValueError(f"Maximum planning window cannot exceed {MAX_PLANNING_MONTHS} months.")
    return min_months, max_months


def planning_window_dates(today, min_months: int, max_months: int) -> tuple[str, str]:
    return offset_months(today, min_months).isoformat(), offset_months(today, max_months).isoformat()


def in_planning_window(next_event, today, min_months: int, max_months: int) -> bool:
    event_day = verified_event_date(next_event)
    if event_day is None or event_day < today:
        return False
    start = offset_months(today, min_months)
    end = offset_months(today, max_months)
    return start <= event_day <= end


def timing_task_title(event_name: str | None, event_date: str) -> str:
    label = (event_name or "").strip() or FALLBACK_EVENT_NAME
    return f"Event in planning window: {label} on {event_date}"


def timing_request_key(account_id: int, event_date: str) -> str:
    return f"timing-window:{account_id}:{event_date}"


def run_timing_triggers(
    store,
    *,
    today,
    observed_at,
    min_months: int,
    max_months: int,
    force: bool = False,
) -> dict:
    """Create at most one planning-window task per owned account and event date."""
    day_iso = today.isoformat()
    if not force and store.last_run_day() == day_iso:
        return {
            "ran": False,
            "created": 0,
            "skipped_existing": 0,
            "skipped_recent_activity": 0,
        }
    start_iso, end_iso = planning_window_dates(today, min_months, max_months)
    activity_cutoff = observed_at - timedelta(days=INACTIVITY_DAYS)
    system_id = store.system_actor_id()
    created = 0
    skipped_existing = 0
    skipped_recent_activity = 0

    for candidate in store.owned_window_candidates(day_iso, start_iso, end_iso):
        account_id = candidate["account_id"]
        event_date = candidate["next_event"]
        if store.is_blocked(account_id):
            continue
        if store.has_activity_since(account_id, activity_cutoff):
            skipped_recent_activity += 1
            continue
        request_key = timing_request_key(account_id, event_date)
        if store.task_exists(system_id, request_key):
            skipped_existing += 1
            continue
        owner_tz = candidate["owner_timezone"] or "UTC"
        store.create_timing_task(
            account_id=account_id,
            owner_id=candidate["owner_id"],
            created_by=system_id,
            request_key=request_key,
            title=timing_task_title(candidate["event_name"], event_date),
            due_on=day_iso,
            due_at=task_due_at(day_iso, owner_tz),
            created_at=observed_at,
            note=f"Automated planning window trigger ({min_months}-{max_months} months out).",
        )
        created += 1

    store.mark_run_day(day_iso)
    return {
        "ran": True,
        "created": created,
        "skipped_existing": skipped_existing,
        "skipped_recent_activity": skipped_recent_activity,
    }
