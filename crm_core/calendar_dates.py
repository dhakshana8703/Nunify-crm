"""Calendar date calculations shared by the sales queues."""

from calendar import monthrange
from datetime import date

from crm_core.account_facts import verified_event_date


EVENT_WINDOWS = {"0-3": (0, 4), "4-9": (4, 10), "10-18": (10, 19)}

def offset_months(day, count):
    year, month = divmod(day.year * 12 + day.month - 1 + count, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def upcoming_date(value, today):
    day = verified_event_date(value)
    return day if day and day >= today else None


def event_window_bounds(window, today):
    return tuple(offset_months(today, offset) for offset in EVENT_WINDOWS[window]) if window in EVENT_WINDOWS else None


def matches_event_window(day, window, bounds):
    if window == "none":
        return day is None
    return not bounds or (day is not None and bounds[0] <= day < bounds[1])
