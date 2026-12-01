"""Filter and order the SDR's My Accounts list."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from crm_core.account_facts import verified_event_date
from crm_core.account_profile import ORGANIZATION_TYPES, organization_type_or_unknown
from crm_core.calendar_dates import offset_months
from crm_core.growth import ACCOUNT_STAGES


EVENT_WINDOWS = {
    "0-3": (0, 4),
    "4-9": (4, 10),
    "10-18": (10, 19),
}


def _platform(row, event_count):
    platform = row["platform"]
    if platform == "other_detected":
        return row["platform_detail"] or "Other platform detected"
    if platform == "none":
        return "None"
    if platform == "cvent" or event_count:
        return "Cvent"
    return "Unknown"


def filter_my_accounts(accounts, metrics, args, *, day, timezone_name):
    stage_options = (*ACCOUNT_STAGES, *sorted({row["stage"] for row in accounts} - set(ACCOUNT_STAGES)))
    stage = args.get("stage", "").strip().casefold()
    stage = stage if stage in stage_options else ""
    kind = args.get("org_type", "").strip().casefold()
    kind = next((value for value in ORGANIZATION_TYPES if value.casefold() == kind), "")
    window = args.get("event_window", "").casefold()
    window = window if window in EVENT_WINDOWS or window == "none" else ""
    bounds = tuple(offset_months(day, offset) for offset in EVENT_WINDOWS[window]) if window in EVENT_WINDOWS else None
    search = args.get("search", "").strip()
    needle = search.casefold()
    zone = ZoneInfo(timezone_name)

    rows = []
    for account in accounts:
        organization_type = organization_type_or_unknown(account["organization_type"])
        if (stage and account["stage"] != stage) or (kind and organization_type != kind):
            continue
        if needle and needle not in account["name"].casefold() and needle not in (account["domain"] or "").casefold():
            continue
        event_day = verified_event_date(account["next_event"])
        if event_day is not None and event_day < day:
            event_day = None
        if (window == "none" and event_day is not None) or (
            bounds and (event_day is None or not bounds[0] <= event_day < bounds[1])
        ):
            continue
        summary = metrics[account["id"]]
        last_touch = summary["last_touch_at"]
        rows.append(dict(
            account, **summary, organization_type=organization_type, next_event=event_day,
            saved_platform=_platform(account, summary["event_count"]),
            last_touch_date=datetime.fromisoformat(last_touch).astimezone(zone).date() if last_touch else None,
        ))

    def by_name(row):
        return row["name"].casefold(), row["id"]

    sort_keys = {
        "next_event": lambda row: (row["next_event"] is None, row["next_event"] or date.max,
                                   row["has_activity"], by_name(row)),
        "name": by_name,
        "stage": lambda row: (row["stage"], by_name(row)),
    }
    sort = args.get("sort", "next_event")
    sort = sort if sort in sort_keys else "next_event"
    rows.sort(key=sort_keys[sort])
    return rows, {
        "sort": sort, "search": search, "stage": stage, "org_type": kind, "event_window": window,
        "stage_options": stage_options, "organization_types": ORGANIZATION_TYPES,
    }
