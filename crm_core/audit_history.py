"""Structured audit evidence shared by persistence adapters."""

from datetime import datetime, timezone


ENTITY_ACTIONS = {
    "account_csv_export": ("export", None), "source_report_export": ("export", None),
    "overview_report_export": ("export", None),
    "account_deleted": ("account", None), "contact_deleted": ("person", "person_id"),
    "account_merge": ("account", "to_id"), "assignment": ("account", None),
    "task_reassigned": ("task", "task_id"),
    "user_role_changed": ("user", "user_id"), "sdr_quota_updated": ("user", "user_id"),
    "manager_team_membership_updated": ("team", "manager_id"),
    "suppression_add": ("suppression", "rule_id"), "suppression_remove": ("suppression", "rule_id"),
    "qualification_settings": ("config", None), "qualification_overridden": ("account", None),
    "planning_window_updated": ("config", None),
    "handoff_created": ("handoff", "handoff_id"),
    "handoff_requeued": ("handoff", "handoff_id"),
    "handoff_rerouted": ("handoff", "handoff_id"),
    "source_schedule_changed": ("source", "source"), "source_policy_changed": ("source", "source"),
    "source_key_rotated": ("source", "source"), "source_key_revoked": ("source", "source"),
    "scraper_promotion_changed": ("source", "source"),
    "source_upload_staged": ("source", "source_slug"),
    "source_upload_mapping_saved": ("source", "source_slug"),
    "source_upload_previewed": ("source", "source_slug"),
    "source_upload_confirmed": ("source", "source_slug"),
    "source_upload_error_export": ("source", "source_slug"),
    "hubspot_connection_verified": ("config", None), "hubspot_settings_saved": ("config", None),
    "hubspot_properties_checked": ("config", None), "hubspot_default_ae_saved": ("config", None),
    "hubspot_suppression_synced": ("config", None),
    "sequencer_connection_verified": ("config", None), "sequencer_settings_saved": ("config", None),
    "sales_view_created": ("campaign", "view_id"), "sales_view_play_updated": ("campaign", "view_id"),
    "campaign_created": ("campaign", "campaign_id"), "campaign_updated": ("campaign", "campaign_id"),
    "campaign_member_added": ("campaign", "campaign_id"), "campaign_member_reenrolled": ("campaign", "campaign_id"),
    "campaign_member_status_changed": ("campaign", "campaign_id"),
    "campaign_step_created": ("campaign", "campaign_id"),
    "classification_settings_saved": ("config", None),
    "classification_backfill_run": ("config", None),
    "classification_confirmed": ("account", None),
    "organization_type_changed": ("account", None),
    "account_name_changed": ("account", None),
    "account_name_source_recorded": ("account", None),
}
QUALIFICATION_FIELDS = (
    "conference_terms", "platform_domains", "scoring_weights", "qualified_at", "daily_auto_budget", "auto_enabled",
)
QUALIFICATION_OVERRIDE_FIELDS = ("override", "decision")
SUPPRESSION_FIELDS = ("kind", "value", "reason", "source", "removed_at")
HANDOFF_FIELDS = ("account_id", "account_stage", "person_id", "outreach_status", "ae_id", "outcome",
                  "meeting_at", "hubspot_status", "routing_reason", "routing_region")
SOURCE_FIELDS = {
    "source_schedule_changed": ("calendar", "interval_days", "next_run_at"),
    "source_policy_changed": ("min_members", "types", "include_categories", "exclude_categories"),
    "source_key_rotated": ("key_active",), "source_key_revoked": ("key_active",),
    "scraper_promotion_changed": ("promotion",),
    "source_upload_staged": ("run_id", "source_slug", "filename", "sheet_name", "row_count", "content_sha256"),
    "source_upload_mapping_saved": ("run_id", "source_slug", "template_name", "mapped_fields", "kept_columns"),
    "source_upload_previewed": ("run_id", "source_slug", "selected_count", "filtered_count", "preview_counts"),
    "source_upload_confirmed": ("run_id", "source_slug", "selected_count"),
    "source_upload_error_export": ("run_id", "source_slug", "row_count"),
}

HUBSPOT_FIELDS = {
    "hubspot_connection_verified": ("revision",), "hubspot_settings_saved": ("revision", "mapped_users"),
    "hubspot_properties_checked": ("created", "existing"),
    "hubspot_default_ae_saved": ("revision", "previous_ae_id", "ae_id"),
    "hubspot_suppression_synced": ("added", "updated", "removed", "matched"),
}
SEQUENCER_FIELDS = {
    "sequencer_connection_verified": ("revision", "provider", "credential_source", "sequence_count", "mailbox_count"),
    "sequencer_settings_saved": ("revision", "mapped_fields", "has_default_mailbox"),
}
CAMPAIGN_FIELDS = {
    "sales_view_created": ("view_id", "is_play"),
    "sales_view_play_updated": ("view_id", "is_play"),
    "campaign_created": ("campaign_id", "channel", "status", "has_sequence", "owner_id"),
    "campaign_updated": ("campaign_id", "channel", "status", "has_sequence", "owner_id"),
    "campaign_member_added": ("campaign_id", "person_id"),
    "campaign_member_reenrolled": ("campaign_id", "person_id", "previous_status"),
    "campaign_member_status_changed": ("campaign_id", "person_id", "previous_status", "status", "removed_reason"),
    "campaign_step_created": ("campaign_id", "step_id", "step_order", "day_offset", "step_type"),
}

CLASSIFICATION_SETTINGS_FIELDS = (
    "agency_domains", "organizer_domains", "association_keywords", "agency_keywords", "organizer_keywords",
    "industry_rules",
)
CLASSIFICATION_RUN_FIELDS = ("updated", "total", "skipped_manual", "preserved_source", "pending_review", "type_counts")
CLASSIFICATION_CONFIRMED_FIELDS = ("organization_type", "type_rule", "type_review_status")
ORG_TYPE_CHANGED_FIELDS = ("organization_type", "type_rule")
ACCOUNT_NAME_FIELDS = ("name", "source", "reason")
ACCOUNT_NAME_SOURCE_FIELDS = ("name", "source")
MERGE_FIELDS = ("from_ids", "allocations_before", "qualifications_before", "to_id", "counts")
MERGE_COUNTS = {
    "source_records", "imported_source_evidence", "source_review_decisions", "people", "activities", "tasks",
    "audit_events", "coverages", "handoffs", "credit_jobs", "credit_ledger", "account_work", "qualifications",
    "qualification_job_accounts", "account_sources", "account_attributes",
}
MERGE_ROWS = {
    "allocations_before": ("account_id", "owner_id", "stage", "revision", "assigned_at"),
    "qualifications_before": ("account_id", "score", "observed_at", "override"),
}
SNAPSHOT_FIELDS = {
    "account_csv_export": ("scope", "rows"), "source_report_export": ("scope", "rows"),
    "overview_report_export": ("scope", "table", "rows", "breakdown", "start_date", "end_date"),
    "account_deleted": ("deleted_at", "deleted_by"), "contact_deleted": ("deleted_at", "deleted_by"),
    "account_merge": MERGE_FIELDS, "assignment": ("owner_id", "method"), "task_reassigned": ("owner_id", "method"),
    "user_role_changed": ("role",), "sdr_quota_updated": ("daily_unlock_quota",),
    "manager_team_membership_updated": ("sdr_ids",), "suppression_add": SUPPRESSION_FIELDS,
    "suppression_remove": SUPPRESSION_FIELDS, "qualification_settings": QUALIFICATION_FIELDS,
    "qualification_overridden": QUALIFICATION_OVERRIDE_FIELDS,
    "planning_window_updated": ("min_months", "max_months"),
    "handoff_created": HANDOFF_FIELDS, "handoff_requeued": ("delivery_status",),
    **SOURCE_FIELDS,
    "handoff_rerouted": ("ae_id", "method"),
    **HUBSPOT_FIELDS,
    **SEQUENCER_FIELDS,
    **CAMPAIGN_FIELDS,
    "classification_settings_saved": CLASSIFICATION_SETTINGS_FIELDS,
    "classification_backfill_run": CLASSIFICATION_RUN_FIELDS,
    "classification_confirmed": CLASSIFICATION_CONFIRMED_FIELDS,
    "organization_type_changed": ORG_TYPE_CHANGED_FIELDS,
    "account_name_changed": ACCOUNT_NAME_FIELDS,
    "account_name_source_recorded": ACCOUNT_NAME_SOURCE_FIELDS,
}


def audit_time(raw):
    """Return fixed-width UTC when the evidence actually identifies an instant."""
    try:
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).isoformat(timespec="microseconds"), 1
    except (TypeError, ValueError, OverflowError):
        pass
    return raw, 0


_INVALID = object()


def _field_value(key, value):
    if value is None:
        return None
    if key in MERGE_ROWS:
        if isinstance(value, list):
            return [row for item in value if (row := _fields(item, MERGE_ROWS[key]))]
    elif key == "counts":
        if isinstance(value, dict):
            return {name: count for name, count in value.items()
                    if name in MERGE_COUNTS and type(count) is int and count >= 0}
    elif key in {"from_ids", "sdr_ids"}:
        if isinstance(value, list) and all(type(item) is int for item in value):
            return value
    elif key in {"types", "conference_terms", "include_categories", "exclude_categories",
                 "agency_domains", "organizer_domains", "association_keywords", "agency_keywords",
                 "organizer_keywords"}:
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return value
    elif key == "calendar":
        if isinstance(value, dict):
            return _fields(value, ("cadence", "timezone", "local_time", "schedule_day"))
    elif key in {"platform_domains", "industry_rules"}:
        if isinstance(value, dict):
            return {domain: label for domain, label in value.items() if isinstance(label, str)}
    elif key == "scoring_weights":
        if isinstance(value, dict):
            return {k: v for k, v in value.items() if isinstance(k, str) and type(v) is int}
    elif key == "type_counts":
        if isinstance(value, dict):
            return {kind: count for kind, count in value.items()
                    if isinstance(kind, str) and type(count) is int and count >= 0}
    elif key in {"auto_enabled", "key_active"}:
        if isinstance(value, (bool, int)) and value in (0, 1):
            return value
    elif key.endswith("_id") or key in {"rows", "score", "revision", "min_members", "daily_auto_budget",
                                        "qualified_at", "override",
                                        "interval_days", "daily_unlock_quota", "deleted_by",
                                        "added", "updated", "removed", "matched",
                                        "total", "skipped_manual", "preserved_source", "pending_review",
                                        "run_id", "row_count", "selected_count", "filtered_count",
                                        "kept_columns", "mapped_fields"}:
        if type(value) is int:
            return value
    elif key == "preview_counts":
        allowed = {"new", "merge", "suppressed", "invalid", "duplicate", "review"}
        if isinstance(value, dict) and all(name in allowed and type(count) is int and count >= 0
                                           for name, count in value.items()):
            return value
    elif isinstance(value, (str, int, bool)):
        return value
    return _INVALID


def _fields(data, names):
    if not isinstance(data, dict):
        return None
    fields = {}
    for key in names:
        if key in data:
            value = _field_value(key, data[key])
            if value is not _INVALID:
                fields[key] = value
    return fields or None


def clean_snapshot(action, snapshot):
    return _fields(snapshot, SNAPSHOT_FIELDS[action])


def project_event(action, account_id, details, actor_id, at):
    entity, key = ENTITY_ACTIONS[action]
    entity_id = details.get(key) if key else account_id
    before = after = None
    if action == "overview_report_export":
        table = details.get("table")
        entity_id = f"overview:{table}" if isinstance(table, str) and table else "overview"
        after = _fields(details, ("scope", "table", "rows", "breakdown", "start_date", "end_date"))
    elif action in {"account_csv_export", "source_report_export"}:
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
    elif action == "qualification_overridden":
        before = _fields({"override": details.get("previous_override")}, QUALIFICATION_OVERRIDE_FIELDS)
        after = _fields({"override": details.get("override"), "decision": details.get("decision")},
                        QUALIFICATION_OVERRIDE_FIELDS)
    elif action == "planning_window_updated":
        entity_id = "planning_window"
        before = _fields(details.get("before"), ("min_months", "max_months"))
        after = _fields(details.get("after"), ("min_months", "max_months"))
    elif action == "handoff_created":
        before = _fields(details.get("before"), HANDOFF_FIELDS)
        after = _fields(details.get("after"), HANDOFF_FIELDS) or _fields(details, HANDOFF_FIELDS)
    elif action in HUBSPOT_FIELDS:
        entity_id = "hubspot"
        after = _fields(details, HUBSPOT_FIELDS[action])
    elif action in SEQUENCER_FIELDS:
        entity_id = "sequencer"
        after = _fields(details, SEQUENCER_FIELDS[action])
    elif action in CAMPAIGN_FIELDS:
        after = _fields(details, CAMPAIGN_FIELDS[action])
    elif action == "handoff_requeued":
        before, after = {"delivery_status": "failed"}, {"delivery_status": "pending"}
    elif action == "handoff_rerouted":
        before, after = (_fields(details.get(key), SNAPSHOT_FIELDS[action]) for key in ("before", "after"))
    elif action in SOURCE_FIELDS:
        names = SOURCE_FIELDS[action]
        before = _fields(details.get("before"), names)
        after = _fields(details.get("after"), names) or _fields(details, names)
    elif action == "classification_settings_saved":
        entity_id = "account_classification"
        before, after = (_fields(details.get(key), CLASSIFICATION_SETTINGS_FIELDS) for key in ("before", "after"))
    elif action == "classification_backfill_run":
        entity_id = "account_classification"
        summary = details.get("summary") if isinstance(details.get("summary"), dict) else {}
        after = _fields({
            "updated": details.get("updated"),
            "total": summary.get("total"),
            "skipped_manual": summary.get("skipped_manual"),
            "preserved_source": summary.get("preserved_source"),
            "pending_review": summary.get("pending_review"),
            "type_counts": summary.get("counts"),
        }, CLASSIFICATION_RUN_FIELDS)
    elif action == "classification_confirmed":
        before = _fields({
            "organization_type": details.get("type"),
            "type_rule": details.get("type_rule"),
            "type_review_status": details.get("previous_status"),
        }, CLASSIFICATION_CONFIRMED_FIELDS)
        after = _fields({
            "organization_type": details.get("type"),
            "type_rule": details.get("type_rule"),
            "type_review_status": "confirmed",
        }, CLASSIFICATION_CONFIRMED_FIELDS)
    elif action == "organization_type_changed":
        before = _fields({"organization_type": details.get("previous")}, ORG_TYPE_CHANGED_FIELDS)
        after = _fields({"organization_type": details.get("type"), "type_rule": "manual"}, ORG_TYPE_CHANGED_FIELDS)
    elif action == "account_name_changed":
        before_raw = details.get("before") if isinstance(details.get("before"), dict) else {}
        after_raw = details.get("after") if isinstance(details.get("after"), dict) else {}
        before = _fields({"name": before_raw.get("name"), "source": before_raw.get("source")}, ACCOUNT_NAME_FIELDS)
        after = _fields({"name": after_raw.get("name"), "source": after_raw.get("source"),
                         "reason": details.get("reason")}, ACCOUNT_NAME_FIELDS)
    elif action == "account_name_source_recorded":
        after = _fields({"name": details.get("name"), "source": details.get("source")}, ACCOUNT_NAME_SOURCE_FIELDS)
    recorded_id = str(entity_id) if type(entity_id) in (int, str) else None
    return entity, recorded_id, clean_snapshot(action, before), clean_snapshot(action, after)
