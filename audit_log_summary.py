"""Readable summaries of recorded audit evidence for the Admin screen."""


FALLBACK = {
    "assignment": "Recorded an account assignment.",
    "task_reassigned": "Recorded a task assignment.",
    "account_csv_export": "Exported an account list.",
    "source_report_export": "Exported the source report.",
    "overview_report_export": "Exported an overview report.",
    "account_deleted": "Archived the account.",
    "contact_deleted": "Archived the contact.",
    "account_merge": "Merged duplicate accounts.",
    "user_role_changed": "Saved the user's role.",
    "sdr_quota_updated": "Saved the daily unlock quota.",
    "manager_team_membership_updated": "Saved the manager's team membership.",
    "suppression_add": "Added a suppression rule.",
    "suppression_remove": "Removed a suppression rule.",
    "qualification_settings": "Saved the account qualification settings.",
    "qualification_overridden": "Updated manual qualification stage override.",
    "planning_window_updated": "Updated planning window bounds.",
    "handoff_created": "Marked positive and created a handoff.",
    "handoff_requeued": "Queued the handoff for another delivery attempt.",
    "handoff_rerouted": "Rerouted the handoff.",
    "source_schedule_changed": "Saved the source import schedule.",
    "source_policy_changed": "Saved the source import rules.",
    "source_key_rotated": "Issued a source API key.",
    "source_key_revoked": "Revoked the source API key.",
    "scraper_promotion_changed": "Saved the source import mode.",
    "source_upload_staged": "Staged a file upload for review.",
    "source_upload_mapping_saved": "Saved a file upload mapping.",
    "source_upload_previewed": "Previewed a file upload.",
    "source_upload_confirmed": "Confirmed a file upload for promotion.",
    "source_upload_error_export": "Downloaded a file upload error report.",
    "hubspot_connection_verified": "Verified the HubSpot connection.",
    "hubspot_settings_saved": "Saved the HubSpot settings.",
    "hubspot_properties_checked": "Checked HubSpot company and deal properties.",
    "hubspot_default_ae_saved": "Saved the HubSpot default AE.",
    "hubspot_suppression_synced": "Synced HubSpot suppression rules.",
    "sequencer_connection_verified": "Verified the sequencer connection.",
    "sequencer_settings_saved": "Saved the sequencer settings.",
    "sales_view_created": "Created a saved view or play.",
    "sales_view_play_updated": "Updated play settings.",
    "campaign_created": "Created a campaign.",
    "campaign_updated": "Updated campaign settings.",
    "campaign_member_added": "Added a contact to a campaign locally.",
    "campaign_member_reenrolled": "Re-enrolled a contact into a campaign locally.",
    "campaign_member_status_changed": "Updated a campaign member status.",
    "campaign_step_created": "Added a manual campaign step.",
    "classification_settings_saved": "Saved the account classification rules.",
    "classification_backfill_run": "Ran account type classification.",
    "classification_confirmed": "Confirmed the account organization type classification.",
    "organization_type_changed": "Updated the organization type.",
    "account_name_changed": "Updated the account name.",
    "account_name_source_recorded": "Recorded account name provenance.",
    "enrichment_auto_queued": "Queued an automatic free Apollo contact search.",
    "enrichment_approved": "Approved a free Apollo contact search.",
}

SETTING_NAMES = {
    "qualification_settings": {"daily_auto_budget": "daily automatic credit budget", "auto_enabled": "automatic search setting",
                               "conference_terms": "conference terms", "platform_domains": "platform domains",
                               "scoring_weights": "fit scoring weights", "qualified_at": "qualified score threshold"},
    "source_policy_changed": {"min_members": "minimum membership", "types": "organization types",
                              "include_categories": "included categories", "exclude_categories": "excluded categories"},
    "source_schedule_changed": {"calendar": "schedule", "interval_days": "import interval", "next_run_at": "next import time"},
}
ROLES = {"sdr": "SDR", "ae": "AE", "manager": "Manager", "admin": "Admin"}
RULE_KINDS = {"email": "an email", "account": "an account", "domain": "a domain"}
REASONS = {"competitor": "competitor", "customer": "customer", "open_deal": "open deal",
           "opt_out": "opt-out", "bounced": "bounced email"}


def _name(labels, value):
    if type(value) is int and value > 0:
        return labels.get(value) or f"User #{value}"
    return None


def _count(value):
    return type(value) is int and value >= 0


def _ids(value):
    return isinstance(value, list) and all(type(n) is int and n > 0 for n in value)


def _join(words):
    if len(words) < 3:
        return " and ".join(words)
    return ", ".join(words[:-1]) + ", and " + words[-1]


def _owner(action, before, after, labels):
    subject = "Account" if action == "assignment" else "Task"
    previous = _name(labels, before.get("owner_id"))
    current = _name(labels, after.get("owner_id"))
    if current:
        if previous and before["owner_id"] != after["owner_id"]:
            return f"{subject} owner changed from {previous} to {current}."
        if "owner_id" in before and before["owner_id"] is None:
            return f"Previously unassigned {subject.lower()} assigned to {current}."
        return f"{subject} owner recorded as {current}."
    if "owner_id" in after and after["owner_id"] is None:
        return f"{subject} unassigned from {previous}." if previous else f"{subject} recorded as unassigned."
    return FALLBACK[action]


def _label(labels, value):
    return labels.get(value) if isinstance(value, str) else None


def summarize_audit_entry(item, user_labels):
    action = item["action"]
    before = item["before"] if isinstance(item.get("before"), dict) else {}
    after = item["after"] if isinstance(item.get("after"), dict) else {}
    if action in ("assignment", "task_reassigned"):
        return _owner(action, before, after, user_labels)
    if action == "overview_report_export" and _count(after.get("rows")):
        rows = after["rows"]
        table = after.get("table")
        label = {"source_overlap": "source overlap row", "currency_totals": "currency total row",
                 "campaigns": "campaign summary row"}.get(table, "overview report row")
        return f"Exported {rows} {label}{'' if rows == 1 else 's'}."
    if action in ("account_csv_export", "source_report_export") and _count(after.get("rows")):
        rows = after["rows"]
        noun = "source report row" if action == "source_report_export" else "account"
        if action == "account_csv_export" and after.get("scope") == "team":
            noun = "team account"
        return f"Exported {rows} {noun}{'' if rows == 1 else 's'}."
    if action == "account_merge" and type(after.get("to_id")) is int and after["to_id"] > 0:
        retired = before.get("from_ids")
        subject = "duplicate accounts"
        if retired and _ids(retired):
            if len(retired) <= 3:
                noun = "account" if len(retired) == 1 else "accounts"
                subject = noun + " " + _join([f"#{n}" for n in retired])
            else:
                subject = f"{len(retired)} accounts"
        return f"Merged {subject} into account #{after['to_id']}."
    if action == "user_role_changed":
        previous, current = (_label(ROLES, side.get("role")) for side in (before, after))
        if previous and current and previous != current:
            return f"Role changed from {previous} to {current}."
        if current:
            return f"Role recorded as {current}."
    if action == "sdr_quota_updated":
        previous, current = (side.get("daily_unlock_quota") for side in (before, after))
        if _count(current):
            if _count(previous) and previous != current:
                return f"Daily unlock quota changed from {previous} to {current}."
            return f"Daily unlock quota set to {current}."
    if action == "manager_team_membership_updated":
        previous, current = (side.get("sdr_ids") for side in (before, after))
        if _ids(previous) and _ids(current):
            added, removed = len(set(current) - set(previous)), len(set(previous) - set(current))
            if added or removed:
                return f"Team membership changed ({added} added, {removed} removed)."
        if _ids(current):
            count = len(set(current))
            return f"Saved team membership with {count} SDR{'' if count == 1 else 's'}."
    if action in ("suppression_add", "suppression_remove"):
        rule = (after or before) if action == "suppression_add" else (before or after)
        kind = _label(RULE_KINDS, rule.get("kind"))
        if kind:
            verb = "Added" if action == "suppression_add" else "Removed"
            if action == "suppression_add" and before.get("removed_at"):
                verb = "Restored"
            reason = _label(REASONS, rule.get("reason"))
            return f"{verb} {kind} suppression rule" + (f" for {reason}." if reason else ".")
    if action == "handoff_created":
        ae = _name(user_labels, after.get("ae_id"))
        if ae:
            reason = after.get("routing_reason")
            if reason == "suggested":
                return f"Marked positive and created a handoff for {ae} (suggested)."
            if reason == "region_round_robin":
                region = after.get("routing_region")
                scope = f"{region.strip()} round robin" if isinstance(region, str) and region.strip() else "regional round robin"
                return f"Marked positive and created a handoff for {ae} ({scope})."
            if reason == "default":
                return f"Marked positive and created a handoff for {ae} (default AE)."
            return f"Marked positive and created a handoff for {ae}."
    if action == "handoff_rerouted":
        previous = _name(user_labels, before.get("ae_id"))
        current = _name(user_labels, after.get("ae_id"))
        if previous and current:
            return f"Rerouted handoff from {previous} to {current}."
        if current:
            return f"Rerouted handoff to {current}."
    if action == "hubspot_suppression_synced":
        if all(_count(after.get(key)) for key in ("added", "updated", "removed")):
            return (f"Synced HubSpot suppression ({after['added']} added, {after['updated']} updated, "
                    f"{after['removed']} removed).")
    if action == "hubspot_default_ae_saved":
        if "ae_id" in after and after["ae_id"] is None:
            return "Cleared the HubSpot default AE."
        previous = _name(user_labels, after.get("previous_ae_id"))
        current = _name(user_labels, after.get("ae_id"))
        if previous and current and previous != current:
            return f"Changed HubSpot default AE from {previous} to {current}."
        if current:
            return f"Set HubSpot default AE to {current}."
    if action == "planning_window_updated" and _count(after.get("min_months")) and _count(after.get("max_months")):
        return f"Set planning window bounds to {after['min_months']}-{after['max_months']} months."
    if action == "qualification_overridden":
        decision = after.get("decision")
        if decision == "qualified":
            return "Manually overrode qualification stage to Qualified."
        if decision == "disqualified":
            return "Manually overrode qualification stage to Disqualified."
        if decision == "auto":
            return "Cleared manual qualification override (restored automatic scoring)."
    if action in SETTING_NAMES:
        fields = [name for key, name in SETTING_NAMES[action].items()
                  if key in before and key in after and before[key] != after[key]]
        if fields:
            return "Changed the " + _join(fields) + "."
    if action == "scraper_promotion_changed":
        mode = _label({"automatic": "automatic", "preview": "preview"}, after.get("promotion"))
        if mode:
            return f"Set the source import mode to {mode}."
    if action == "source_key_rotated" and after.get("key_active") in (True, 1):
        if before.get("key_active") in (False, 0):
            return "Activated a source API key."
        if before.get("key_active") in (True, 1):
            return "Replaced the active source API key."
    if action == "classification_backfill_run" and _count(after.get("updated")):
        count = after["updated"]
        return f"Classified {count} account{'' if count == 1 else 's'}."
    if action == "classification_confirmed" and isinstance(after.get("organization_type"), str):
        return f"Confirmed organization type as {after['organization_type']}."
    if action == "organization_type_changed" and isinstance(after.get("organization_type"), str):
        if isinstance(before.get("organization_type"), str):
            return f"Changed organization type from {before['organization_type']} to {after['organization_type']}."
        return f"Set organization type to {after['organization_type']}."
    if action == "account_name_changed" and isinstance(after.get("name"), str):
        if isinstance(before.get("name"), str) and before["name"] != after["name"]:
            return f"Changed account name from {before['name']} to {after['name']}."
        return f"Set account name to {after['name']}."
    if action == "account_name_source_recorded" and isinstance(after.get("name"), str):
        source = f" ({after['source']})" if isinstance(after.get("source"), str) and after["source"] else ""
        return f"Recorded name source for {after['name']}{source}."
    return FALLBACK.get(action, "Change details are unavailable.")
