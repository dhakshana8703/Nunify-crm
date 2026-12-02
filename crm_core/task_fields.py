"""Shared task fields for follow-ups created by different workflows."""

from datetime import date, datetime, time
from zoneinfo import ZoneInfo


ACTIVITY_TASK_KINDS = ("call", "email", "linkedin")
TASK_KINDS = (*ACTIVITY_TASK_KINDS, "research", "other")


def activity_task_kind(channel):
    return channel if channel in ACTIVITY_TASK_KINDS else "other"


def task_due_at(due_on: str, timezone_name: str) -> str:
    return datetime.combine(date.fromisoformat(due_on), time.min, ZoneInfo(timezone_name)).isoformat()


def task_is_overdue(task, local_day):
    return task["status"] in {"open", "snoozed"} and task["due_on"] < local_day
