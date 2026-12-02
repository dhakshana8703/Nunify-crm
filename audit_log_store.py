"""Project sensitive workflow events into the structured R2-12 audit log."""

import json


ENTITY_ACTIONS = {
    "account_csv_export": ("export", None), "source_report_export": ("export", None),
    "account_deleted": ("account", None), "contact_deleted": ("person", "person_id"),
    "account_merge": ("account", "to_id"), "assignment": ("account", None),
    "task_reassigned": ("task", "task_id"),
    "user_role_changed": ("user", "user_id"), "sdr_quota_updated": ("user", "user_id"),
    "manager_team_membership_updated": ("team", "manager_id"),
    "suppression_add": ("suppression", "rule_id"), "suppression_remove": ("suppression", "rule_id"),
    "qualification_settings": ("config", None), "handoff_created": ("handoff", "handoff_id"),
    "handoff_requeued": ("handoff", "handoff_id"),
    "source_schedule_changed": ("source", "source"), "source_policy_changed": ("source", "source"),
    "source_key_rotated": ("source", "source"), "source_key_revoked": ("source", "source"),
    "scraper_promotion_changed": ("source", "source"),
}
QUALIFICATION_FIELDS = ("conference_terms", "platform_domains", "daily_auto_budget", "auto_enabled")
SUPPRESSION_FIELDS = ("kind", "value", "reason", "source", "removed_at")
HANDOFF_FIELDS = ("account_id", "account_stage", "person_id", "outreach_status", "ae_id", "outcome",
                  "meeting_at", "hubspot_status")
SOURCE_FIELDS = {
    "source_schedule_changed": ("calendar", "interval_days", "next_run_at"),
    "source_policy_changed": ("min_members", "types", "include_categories", "exclude_categories"),
    "source_key_rotated": ("key_active",), "source_key_revoked": ("key_active",),
    "scraper_promotion_changed": ("promotion",),
}


def _fields(data, names):
    if not isinstance(data, dict):
        return None
    return {key: data[key] for key in names if key in data} or None


def _source_snapshot(details, names):
    snapshot = _fields(details, names)
    if snapshot and "calendar" in snapshot:
        snapshot["calendar"] = _fields(snapshot["calendar"], ("cadence", "timezone", "local_time", "schedule_day"))
    return snapshot


def _projection(action, account_id, details, actor_id, at):
    entity, key = ENTITY_ACTIONS[action]
    entity_id = details.get(key) if key else account_id
    before = after = None
    if action.endswith("_export"):
        entity_id = "accounts" if action == "account_csv_export" else "source_report"
        after = _fields(details, ("scope", "rows"))
    elif action in {"account_deleted", "contact_deleted"}:
        before = {"deleted_at": None, "deleted_by": None}
        after = {"deleted_at": at, "deleted_by": actor_id}
    elif action == "account_merge":
        before = _fields(details, ("from_ids", "allocations_before", "qualifications_before"))
        after = _fields(details, ("to_id", "counts"))
    elif action in {"assignment", "task_reassigned"}:
        if "previous_owner_id" in details:
            before = {"owner_id": details["previous_owner_id"]}
        after = _fields(details, ("owner_id", "method"))
    elif action == "user_role_changed":
        before, after = (_fields(details.get(key), ("role",)) for key in ("before", "after"))
    elif action == "sdr_quota_updated":
        if "previous" in details:
            before = {"daily_unlock_quota": details["previous"]}
        if "quota" in details:
            after = {"daily_unlock_quota": details["quota"]}
    elif action == "manager_team_membership_updated":
        before, after = ({"sdr_ids": details[key]} if isinstance(details.get(key), list) else None
                         for key in ("before", "after"))
    elif action == "suppression_add":
        before, after = (_fields(details.get(key), SUPPRESSION_FIELDS) for key in ("before", "after"))
    elif action == "suppression_remove":
        before = _fields(details, SUPPRESSION_FIELDS)
        after = dict(before or {}, removed_at=at)
    elif action == "qualification_settings":
        entity_id = "qualification"
        before, after = (_fields(details.get(key), QUALIFICATION_FIELDS) for key in ("before", "after"))
        if after is None:
            fallback = {name: details[key] for key, name in (("budget", "daily_auto_budget"), ("enabled", "auto_enabled"))
                        if key in details}
            after = fallback or None
    elif action == "handoff_created":
        before = _fields(details.get("before"), HANDOFF_FIELDS)
        after = _fields(details.get("after"), HANDOFF_FIELDS) or _fields(details, HANDOFF_FIELDS)
    elif action == "handoff_requeued":
        before, after = {"delivery_status": "failed"}, {"delivery_status": "pending"}
    elif action in SOURCE_FIELDS:
        names = SOURCE_FIELDS[action]
        before = _source_snapshot(details.get("before"), names)
        after = _source_snapshot(details.get("after"), names) or _source_snapshot(details, names)
    return entity, str(entity_id) if entity_id is not None else None, before, after


def append_audit_log(connection, event_id, user_id, account_id, action, details, at):
    if action not in ENTITY_ACTIONS:
        return
    entity, entity_id, before, after = _projection(action, account_id, details, user_id, at)
    connection.execute("""
        INSERT INTO audit_log(id, user_id, action, entity, entity_id, "before", "after", at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING
    """, (event_id, user_id, action, entity, entity_id,
          json.dumps(before, sort_keys=True) if before is not None else None,
          json.dumps(after, sort_keys=True) if after is not None else None, at))


def initialize_audit_log(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            action TEXT NOT NULL,
            entity TEXT NOT NULL,
            entity_id TEXT,
            "before" JSON,
            "after" JSON,
            at TEXT NOT NULL
        )
    """)
    connection.execute("CREATE INDEX IF NOT EXISTS audit_log_actor_at ON audit_log(user_id, at, id)")
    connection.execute("CREATE INDEX IF NOT EXISTS audit_log_action_at ON audit_log(action, at, id)")
    actions = ", ".join("?" for _ in ENTITY_ACTIONS)
    rows = connection.execute(f"""
        SELECT e.id, e.actor_id, e.account_id, e.action, e.details, e.created_at FROM audit_events e
        WHERE e.action IN ({actions}) AND NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.id = e.id)
        ORDER BY e.id
    """, tuple(ENTITY_ACTIONS))
    for row in rows:
        try:
            details = json.loads(row["details"])
        except (TypeError, ValueError):
            details = {}
        append_audit_log(connection, row["id"], row["actor_id"], row["account_id"], row["action"],
                         details if isinstance(details, dict) else {}, row["created_at"])
