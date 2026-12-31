"""Standalone follow-up and reply decisions, independent of HTTP and SQL."""

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from crm_core.activity import REPLIES, InvalidActivity, OutreachBlocked, contact_for_submission
from crm_core.assignment import require_revision
from crm_core.task_fields import TASK_KINDS, task_due_at


class InvalidTask(ValueError):
    pass


class TaskConflict(ValueError):
    pass


class TaskAccessDenied(PermissionError):
    pass


class MissingWork(ValueError):
    pass


@dataclass(frozen=True)
class TaskSubmission:
    actor_id: int
    actor_timezone: str
    revision: int | None
    key: str
    person_key: str
    title: str
    due_on: str
    kind: str = "other"
    note: str = ""


class TaskStore(Protocol):
    def previous_task(self, actor_id: int, key: str): ...

    def person_for(self, account_id: int, person_id: int): ...

    def restriction_for(self, account_id: int, person_id: int | None) -> str | None: ...

    def save_task(self, task: dict, occurred_at: datetime) -> None: ...

    def complete_task(self, task_id: int, occurred_at: datetime) -> None: ...

    def snooze_task(self, task_id: int, due_on: str, due_at: str) -> None: ...

    def task_assignee(self, owner_id: int): ...

    def reassign_task(self, task: dict, owner_id: int, actor_id: int, occurred_at: datetime) -> None: ...


def account_date(account, actor_timezone, occurred_at):
    return occurred_at.astimezone(ZoneInfo(account.get("owner_timezone") or actor_timezone)).date()


def valid_due_on(value, relative_to):
    try:
        parsed = date.fromisoformat(value)
        if value == parsed.isoformat() and parsed >= relative_to:
            return value
    except ValueError:
        pass
    raise InvalidTask("Choose today or a future date in your timezone.")


def _require_follow_up_allowed(store, account_id, person_id):
    reason = store.restriction_for(account_id, person_id)
    if reason:
        raise OutreachBlocked(f"Outreach is blocked. {reason}.")


def create_task(store: TaskStore, account, submission: TaskSubmission, occurred_at):
    account_id = account["id"]
    if submission.kind not in TASK_KINDS:
        raise InvalidTask("Choose a valid task type.")
    fields = [account_id, submission.person_key, submission.title, submission.due_on]
    if submission.kind != "other" or submission.note:
        fields.extend((submission.kind, submission.note))
    request_hash = hashlib.sha256(json.dumps(fields).encode()).hexdigest()
    earlier = store.previous_task(submission.actor_id, submission.key)
    if earlier is not None:
        if earlier["request_hash"] != request_hash:
            raise TaskConflict("This form was used for another follow-up. Open a fresh form.")
        return earlier["person_id"]

    require_revision(account, submission.revision)
    valid_due_on(submission.due_on, account_date(account, submission.actor_timezone, occurred_at))
    try:
        person = contact_for_submission(store, account_id, submission.person_key)
    except InvalidActivity as error:
        raise InvalidTask(str(error)) from error
    person_id = person["id"] if person else None
    _require_follow_up_allowed(store, account_id, person_id)
    owner_timezone = account.get("owner_timezone") or submission.actor_timezone
    store.save_task({
        "account_id": account_id, "person_id": person_id, "owner_id": account["owner_id"],
        "title": submission.title, "due_on": submission.due_on, "actor_id": submission.actor_id,
        "kind": submission.kind, "note": submission.note, "due_at": task_due_at(submission.due_on, owner_timezone),
        "key": submission.key, "request_hash": request_hash,
    }, occurred_at)
    return person_id


def find_task(store, task_id):
    task = store.task(task_id)
    if task is None:
        raise MissingWork()
    return task


def can_manage_task(task, account, actor_id):
    """Check who owns the task after the caller establishes account or task access."""
    return task["owner_id"] in (actor_id, account["owner_id"])


def campaign_task_on_hold(task):
    return dict(task).get("campaign_member_status") not in (None, "active")


def update_task(store: TaskStore, task, account, action, due_on, actor_timezone, occurred_at, *, snooze_days=None):
    if task["status"] != "done" and campaign_task_on_hold(task):
        raise OutreachBlocked("Outreach is blocked. This campaign member is on hold.")
    if action == "complete":
        if task["status"] != "done":
            if dict(task).get("campaign_member_id") is not None:
                _require_follow_up_allowed(store, account["id"], task["person_id"])
            store.complete_task(task["id"], occurred_at)
        return
    if action != "snooze":
        raise InvalidTask("Choose a task action.")
    _require_follow_up_allowed(store, account["id"], task["person_id"])
    if snooze_days is not None and (str(snooze_days) not in {"1", "3", "7"} or due_on):
        raise InvalidTask("Choose one snooze option or enter a custom date.")
    today = account_date(account, actor_timezone, occurred_at)
    due_on = valid_due_on(due_on or (today + timedelta(days=int(snooze_days or 1))).isoformat(), today)
    if task["status"] != "done":
        owner_timezone = account.get("owner_timezone") or actor_timezone
        store.snooze_task(task["id"], due_on, task_due_at(due_on, owner_timezone))


def reassign_task(store: TaskStore, task, account, user, owner_id, expected_owner_id, occurred_at):
    if user["role"] != "manager":
        raise TaskAccessDenied("Only a Manager can reassign a follow-up.")
    if task["status"] == "done":
        raise TaskConflict("This follow-up was completed. Reload the page.")
    if campaign_task_on_hold(task):
        raise OutreachBlocked("Outreach is blocked. This campaign member is on hold.")
    if task["owner_id"] != expected_owner_id:
        raise TaskConflict("This follow-up has a different owner. Reload the page.")
    if not isinstance(owner_id, int) or not 0 < owner_id < 2**63:
        raise InvalidTask("Choose an active SDR.")
    assignee = store.task_assignee(owner_id)
    if not assignee or assignee["role"] != "sdr" or not assignee["active"]:
        raise InvalidTask("Choose an active SDR.")
    _require_follow_up_allowed(store, account["id"], task["person_id"])
    if task["owner_id"] == owner_id:
        return False
    store.reassign_task(task, owner_id, user["id"], occurred_at)
    return True


def find_reply(store, activity_id):
    activity = store.activity(activity_id)
    if activity is None or activity["outcome"] not in REPLIES:
        raise MissingWork()
    return activity


def acknowledge_reply(store, activity, actor_id, occurred_at):
    if activity["acknowledged_at"] is None:
        store.acknowledge_reply(activity["id"], actor_id, occurred_at)
