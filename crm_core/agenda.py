"""Select and prioritize the CRM's daily work queue."""

from datetime import datetime, timedelta, timezone
from typing import Protocol

from crm_core.activity import DEFAULT_FOLLOW_UP_TITLE, DEFAULT_PERSON_FOLLOW_UP_PREFIX, REPLIES
from crm_core.calendar_dates import offset_months
from crm_core.task_fields import task_due_at, task_is_overdue
from crm_core.tasks import account_date, campaign_task_on_hold, can_manage_task


class AgendaStore(Protocol):
    def due_tasks(self, account_id, cutoff): ...

    def open_tasks(self, owner_id): ...

    def coverage_for(self, account, current_time): ...

    def restriction_for(self, account_id, person_id=None): ...

    def pending_replies(self, account_id, outcomes, *, contact_status=None, observed_through=None): ...

    def activity_since(self, account_id, since, *, observed_through=None): ...


def open_followups(store: AgendaStore, accounts, owner_id, actor_timezone, current_time):
    accounts_by_id = {account["id"]: account for account in accounts}
    rows = []
    for task in store.open_tasks(owner_id):
        account = accounts_by_id.get(task["account_id"])
        if account is None or campaign_task_on_hold(task) or store.restriction_for(task["account_id"], task["person_id"]):
            continue
        local_day = account_date(account, actor_timezone, current_time)
        rows.append(_task_row(task, account, local_day, reason="Follow-up"))
    return rows


def _task_row(task, account, local_day, *, reason="Follow-up due", task_only=False):
    fields = dict(task)
    local_day = local_day.isoformat()
    overdue = task_is_overdue(task, local_day)
    title = task["title"]
    if (task_only and fields.get("activity_id") is not None and task["person_id"] is not None
            and title.startswith(DEFAULT_PERSON_FOLLOW_UP_PREFIX)):
        title = DEFAULT_FOLLOW_UP_TITLE
    return {
        "account_id": account["id"], "account_name": account["name"], "task_id": task["id"], "reply_id": None,
        "person_id": None if task_only else task["person_id"], "title": title, "due_on": task["due_on"],
        "section": "tasks", "contact_name": None if task_only else fields.get("contact_name"),
        "owner_id": task["owner_id"], "owner_name": fields.get("owner_name", ""), "status": task["status"],
        "kind": task["kind"], "note": "" if task_only else task["note"], "local_day": local_day,
        "task_only": task_only, "overdue": overdue, "priority": 1 if overdue else 2,
        "reason": "Overdue" if overdue else reason,
    }


def _visible_due(task, local_day, bucket):
    due = task["due_on"]
    return due == (local_day + timedelta(days=1)).isoformat() if bucket == "tomorrow" else due <= local_day.isoformat()


def delegated_followups(store: AgendaStore, tasks, accounts, bucket, actor_timezone, current_time):
    rows = []
    for task in tasks:
        account = accounts.get(task["account_id"])
        if (account is None or not account["owner_id"] or campaign_task_on_hold(task)
                or store.restriction_for(account["id"], task["person_id"])):
            continue
        local_day = account_date(account, actor_timezone, current_time)
        if _visible_due(task, local_day, bucket):
            rows.append(_task_row(task, account, local_day, task_only=True))
    return rows


def _is_current_assignment(assigned_at, observed):
    if not assigned_at or observed is None:
        return bool(assigned_at)
    try:
        assigned = datetime.fromisoformat(assigned_at)
    except ValueError:
        return False
    return assigned.tzinfo is not None and assigned <= observed


def queue_items(store: AgendaStore, accounts, bucket, day, actor_timezone, current_time, min_months, max_months,
                *, sdr_id=None):
    rows = []
    start = offset_months(day, min_months).isoformat()
    end = offset_months(day, max_months).isoformat()
    personal_today = sdr_id is not None and bucket == "today"
    observed = current_time.astimezone(timezone.utc) if personal_today else None
    activity_cutoff = observed - timedelta(days=30) if personal_today else None
    for account in accounts:
        account_id = account["id"]
        local_day = account_date(account, actor_timezone, current_time)
        task_day = local_day + timedelta(days=int(bucket == "tomorrow"))
        base = {"account_id": account_id, "account_name": account["name"], "task_id": None, "reply_id": None,
                "person_id": None, "contact_name": None}
        for task in store.due_tasks(account_id, task_day):
            if not _visible_due(task, local_day, bucket):
                continue
            if sdr_id is not None and not can_manage_task(task, account, sdr_id):
                continue
            if account["relation"] == "Coverage" and (sdr_id is None or task["owner_id"] != sdr_id):
                grant = store.coverage_for(account, current_time)
                day_starts_at = datetime.fromisoformat(task_due_at(
                    task_day.isoformat(), account.get("owner_timezone") or actor_timezone,
                ))
                if not grant or datetime.fromisoformat(grant["ends_at"]) <= day_starts_at:
                    continue
            if campaign_task_on_hold(task) or store.restriction_for(account_id, task["person_id"]):
                continue
            rows.append(_task_row(task, account, local_day))
        if bucket == "tomorrow" or not account["owner_id"]:
            continue
        for reply in store.pending_replies(account_id, REPLIES, contact_status="replied" if personal_today else None,
                                           observed_through=observed):
            if reply["person_id"] and store.restriction_for(account_id, reply["person_id"]):
                continue
            rows.append(dict(base, outcome=reply["outcome"], contact_name=reply["name"], due_on=None, person_id=reply["person_id"],
                             reply_id=reply["id"], section="replies", priority=0, reason="Unanswered reply"))
        assigned_at = account["assigned_at"]
        owns_assignment = not personal_today or account["owner_id"] == sdr_id
        if owns_assignment and _is_current_assignment(assigned_at, observed) and not store.activity_since(
            account_id, assigned_at, observed_through=observed,
        ):
            rows.append(dict(base, title="Review account evidence", due_on=None, section="assignments",
                             priority=3, reason="Newly assigned"))
        if (account["next_event"] and start <= account["next_event"] <= end and not store.restriction_for(account_id)
                and (not personal_today or not store.activity_since(account_id, activity_cutoff,
                                                                    observed_through=observed))):
            rows.append(dict(base, title="Review upcoming event", due_on=account["next_event"],
                             section="timing", priority=4, reason="Event planning window"))
    return rows
