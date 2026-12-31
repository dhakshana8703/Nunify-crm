"""Review staged source evidence through a persistence port."""

import hashlib
import json
from typing import Protocol
from urllib.parse import unquote, urlsplit

from crm_core.account_profile import organization_type_or_unknown
from organization_identity import is_platform_domain, organization_host, organization_name_keys, root_domain
from source_identity import cvent_event_id, cvent_url_matches_event, directory_listing_key


SOURCES = {"cvent": "Cvent", "directory": "Directory of Associations"}
RECOVERY_CLASS_LABELS = {
    "strong_non_platform": "Needs double review - strong candidate",
    "web_cvent_review": "Needs double review - web clue",
    "agency_or_microsite_review": "Needs double review - agency / microsite",
    "directory_merge_candidate": "Needs double review - directory merge",
}
_DISALLOWED_NEW_NAMES = {
    "unknown", "n a", "none", "not specified", "event organizer", "cventevents", "events",
    "registration", "home", "cvent", "cvent inc", "cvent llc", "cvent inc llc",
}


class ReviewError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class ReviewRepository(Protocol):
    def review_row(self, run_id, row_number): ...
    def active_run(self, source): ...
    def has_newer_snapshot(self, source, run_id, source_id, payload_json): ...
    def existing_link(self, source, source_id): ...
    def account(self, account_id): ...
    def is_blocked(self, account_id): ...
    def domain_blocked(self, domain): ...
    def account_for_root(self, root): ...
    def create_account(self, name, domain, organization_type): ...
    def save_link(self, source, source_id, account_id, details, payload): ...
    def save_decision(self, row, state, reason, evidence_url, account_id, actor_id, observed,
                      *, audit_action=None): ...
    def replay_decision(self, source, source_id): ...
    def linked_record(self, source, source_id): ...
    def update_linked_details(self, source, source_id, account_id, details): ...
    def record_linked_edit(self, row, reason, actor_id, observed, diff): ...


LINKED_EDIT_FIELDS = {
    "cvent": ("event_name", "organizer_company", "city", "state", "country", "venue_name", "start_date", "end_date"),
    "directory": ("name", "city", "state", "country", "members", "category", "listing_type"),
}


def version(row):
    values = (
        row["run_id"], row["row_number"], row["payload_json"], row["result"], row["detail"],
        dict(row).get("validation_flags", "[]"), row["revision"],
    )
    return hashlib.sha256(json.dumps(values).encode("utf-8")).hexdigest()


def identity(row, payload):
    details = payload["details"]
    if row["source_slug"] == "cvent":
        return details.get("organizer_company", ""), organization_host(payload.get("domain"))
    return details.get("name", ""), organization_host(details.get("host"))


def source_row_id(row, payload):
    if row["result"] == "invalid" or payload.get("error") or payload.get("duplicate") or payload.get("duplicate_id"):
        return ""
    source_url = payload.get("source_url", "")
    if row["source_slug"] == "directory":
        valid = directory_listing_key(source_url)
    else:
        valid = cvent_event_id(row["source_id"])
        if not cvent_url_matches_event(source_url, valid):
            return ""
    return valid if valid == row["source_id"] else ""


def _proof_host(evidence_url):
    try:
        url = urlsplit(evidence_url)
        if url.scheme == "https" and not url.username and not url.password and url.port in (None, 443):
            if "@" not in unquote(evidence_url):
                return organization_host(evidence_url)
    except ValueError:
        pass
    return ""


def reviewed_link(row, payload, account, evidence_url, corrected_name, *, blocked, linked):
    organizer, staged_host = identity(row, payload)
    account_host = organization_host(account["domain"])
    if not account_host or is_platform_domain(account_host) or _proof_host(evidence_url) != account_host:
        raise ReviewError(400, "Use a first-party HTTPS evidence link on the selected account's organization domain.")
    if blocked:
        raise ReviewError(409, "The selected account matches an outreach restriction.")
    if staged_host and staged_host != account_host:
        raise ReviewError(409, "The staged organization domain differs from the selected account domain.")
    account_name_keys = organization_name_keys(account["name"])
    if organization_name_keys(organizer).isdisjoint(account_name_keys):
        if payload.get("shared_host") or payload.get("shared_domain"):
            raise ReviewError(409, "Review the original evidence before linking a differently named organization on a shared domain.")
        if not corrected_name or organization_name_keys(corrected_name).isdisjoint(account_name_keys):
            raise ReviewError(400, "Enter the organization name shown on the first-party evidence when correcting a mismatch.")
    elif corrected_name and organization_name_keys(corrected_name).isdisjoint(account_name_keys):
        raise ReviewError(400, "The corrected organization name must match the selected account.")
    if linked:
        raise ReviewError(409, "There is already an account link for this source ID. The existing link is preserved.")
    details = dict(payload["details"], identity_evidence="Organization confirmed in source review",
                   identity_review_url=evidence_url)
    if row["source_slug"] == "cvent":
        details.update(organizer_company=corrected_name or organizer, organizer_domain=account_host)
    else:
        details.update(name=corrected_name or organizer, host=account_host)
    return details


def _new_account_details(payload, new_name, new_domain, evidence_url, organization_type, *, store, source, source_id):
    name = (new_name or "").strip()
    if not name or len(name) > 200:
        raise ReviewError(400, "Enter a valid organization name.")
    if " ".join(name.casefold().split()) in _DISALLOWED_NEW_NAMES:
        raise ReviewError(400, "Enter the actual organization name, not a placeholder or platform label.")
    host = organization_host(new_domain)
    root = root_domain(host) if host else ""
    if not root or is_platform_domain(host) or is_platform_domain(root):
        raise ReviewError(400, "Enter a valid non-platform organization domain.")
    proof_host = _proof_host(evidence_url)
    if not proof_host or root_domain(proof_host) != root:
        raise ReviewError(400, "Use a first-party HTTPS evidence link on the organization's domain.")
    if store.domain_blocked(root) or store.domain_blocked(host):
        raise ReviewError(409, "This organization domain matches an outreach restriction.")
    existing_account = store.account_for_root(root)
    if existing_account:
        raise ReviewError(409, "An account already exists for this root domain. Use Link to existing account instead.")
    if store.existing_link(source, source_id):
        raise ReviewError(409, "There is already an account link for this source ID. The existing link is preserved.")
    details = dict(
        payload["details"],
        identity_evidence="Organization created and confirmed in Admin source review",
        identity_review_url=evidence_url,
    )
    if source == "cvent":
        details.update(organizer_company=name, organizer_domain=root)
    else:
        details.update(name=name, host=root)
    return name, root, organization_type_or_unknown(organization_type), details


def _revalidate_extraction(row, details, observed_day, start_date, end_date):
    from crm_core.extraction_validation import event_extraction_flags
    from source_identity import parse_date_to_iso

    if row["source_slug"] != "cvent" or not json.loads(dict(row).get("validation_flags", "[]")):
        return details
    corrected = dict(details)
    for field, value in (("start_date", start_date), ("end_date", end_date)):
        if value:
            parsed = parse_date_to_iso(value)
            if not parsed:
                raise ReviewError(400, "Use a valid date for the corrected event fields.")
            corrected[field] = parsed
    flags = event_extraction_flags(corrected, corrected.get("organizer_domain", ""), observed_day)
    if flags:
        raise ReviewError(409, "The record still has extraction flags: " + ", ".join(flag["rule"] for flag in flags) + ".")
    corrected["start_date_iso"] = parse_date_to_iso(corrected.get("start_date") or corrected.get("start_date_iso", ""))
    corrected.pop("date_review", None)
    return corrected


def decide(store: ReviewRepository, run_id, row_number, state, reason, expected_version,
           evidence_url, corrected_name, account_id, actor_id, observed,
           *, new_domain="", new_name="", organization_type="Unknown", start_date="", end_date="",
           validation_day=None):
    if state not in {"held", "excluded", "linked", "created"}:
        raise ReviewError(400, "Choose a review decision.")
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise ReviewError(400, "Enter a valid reason.")
    row = store.review_row(run_id, row_number)
    if row is None:
        raise ReviewError(404, "This row is unavailable for review.")
    if row["decision"] in {"excluded", "linked"} or expected_version != version(row):
        raise ReviewError(409, "This review changed. Reload the row before recording a decision.")
    source = row["source_slug"]
    if store.active_run(source):
        raise ReviewError(409, "Wait for the active source run to finish before recording a decision.")
    if not row["decision_key"].startswith("row:") and store.has_newer_snapshot(
        source, run_id, row["source_id"], row["payload_json"],
    ):
        raise ReviewError(409, "A newer source snapshot changed this record. Review the latest run.")
    audit_action = None
    stored_state = state
    if state == "linked":
        payload = json.loads(row["payload_json"])
        source_id = source_row_id(row, payload)
        if not source_id:
            raise ReviewError(409, "Correct the invalid or repeated source ID in a new source run before linking.")
        evidence_url, corrected_name = evidence_url.strip(), corrected_name.strip()
        if not evidence_url or len(evidence_url) > 500:
            raise ReviewError(400, "Enter a valid evidence url.")
        if len(corrected_name) > 200:
            raise ReviewError(400, "Enter a valid corrected name.")
        account = store.account(account_id)
        if not account:
            raise ReviewError(400, "Choose an existing account to link.")
        details = reviewed_link(row, payload, account, evidence_url, corrected_name,
                                blocked=store.is_blocked(account_id), linked=store.existing_link(source, source_id))
        details = _revalidate_extraction(row, details, validation_day or observed.date(), start_date, end_date)
        store.save_link(source, source_id, account_id, details, payload)
    elif state == "created":
        payload = json.loads(row["payload_json"])
        source_id = source_row_id(row, payload)
        if not source_id:
            raise ReviewError(409, "Correct the invalid or repeated source ID in a new source run before approving.")
        evidence_url = evidence_url.strip()
        if not evidence_url or len(evidence_url) > 500:
            raise ReviewError(400, "Enter a valid evidence url.")
        name, root, org_type, details = _new_account_details(
            payload, new_name, new_domain, evidence_url, organization_type,
            store=store, source=source, source_id=source_id,
        )
        details = _revalidate_extraction(row, details, validation_day or observed.date(), start_date, end_date)
        account_id = store.create_account(name, root, org_type)
        if account_id is None:
            raise ReviewError(409, "An account already exists for this root domain. Use Link to existing account instead.")
        store.save_link(source, source_id, account_id, details, payload)
        stored_state = "linked"
        audit_action = "created"
    else:
        evidence_url, account_id = "", None
    store.save_decision(row, stored_state, reason, evidence_url, account_id, actor_id, observed,
                        audit_action=audit_action)


def replay_result(store: ReviewRepository, source, payload):
    """Retain manual exclusions and exact confirmed links through source replay."""
    source_id = payload.get("source_id")
    if (source not in SOURCES or not source_id or payload.get("error")
            or payload.get("duplicate") or payload.get("duplicate_id")):
        return None
    prior = store.replay_decision(source, source_id)
    if prior is None:
        return None
    if prior["state"] == "excluded":
        return "review", f"Excluded in source review. {prior['reason']}"
    if prior["linked_account_id"] == prior["account_id"] and json.loads(prior["payload_json"]) == payload:
        if store.is_blocked(prior["account_id"]):
            return "suppressed", "The confirmed account matches an outreach restriction."
        return "unchanged", "Previously linked in source review."
    return None


def edit_linked_record(store: ReviewRepository, run_id, row_number, edits, reason,
                       expected_version, actor_id, observed, *, validation_day=None):
    """Edit allow-listed non-date and date fields on an already-linked review record without altering raw evidence."""
    from crm_core.extraction_validation import event_extraction_flags
    from source_identity import parse_date_to_iso

    reason = (reason or "").strip()
    if not reason or len(reason) > 500:
        raise ReviewError(400, "Enter a valid reason.")
    row = store.review_row(run_id, row_number)
    if row is None:
        raise ReviewError(404, "This row is unavailable for review.")
    if row["decision"] != "linked" or expected_version != version(row):
        raise ReviewError(409, "Reload the linked record before saving changes.")
    source = row["source_slug"]
    if store.active_run(source):
        raise ReviewError(409, "Wait for the active source run to finish before editing.")
    payload = json.loads(row["payload_json"])
    source_id = source_row_id(row, payload)
    linked = store.linked_record(source, source_id) if source_id else None
    if linked is None:
        raise ReviewError(409, "No linked source record was found to edit.")

    current = dict(linked["details"])
    updated = dict(current)
    diff = {}
    for field in LINKED_EDIT_FIELDS[source]:
        if field not in edits:
            continue
        raw_val = (edits.get(field) or "").strip()
        if len(raw_val) > 200:
            raise ReviewError(400, f"Field '{field}' must be 200 characters or fewer.")
        if field in {"start_date", "end_date"} and raw_val:
            parsed = parse_date_to_iso(raw_val)
            if not parsed:
                raise ReviewError(400, "Use a valid date for the corrected event fields.")
            raw_val = parsed
        if field in {"organizer_company", "name"} and raw_val:
            if " ".join(raw_val.casefold().split()) in _DISALLOWED_NEW_NAMES:
                raise ReviewError(400, "Enter the actual organization name, not a placeholder or platform label.")
        if raw_val != str(current.get(field) or ""):
            updated[field] = raw_val
            diff[field] = {"before": current.get(field, ""), "after": raw_val}
            if field == "start_date":
                updated["start_date_iso"] = raw_val
    if not diff:
        raise ReviewError(400, "Change at least one field before saving.")
    if source == "cvent":
        flags = event_extraction_flags(
            updated, updated.get("organizer_domain", "") or payload.get("domain", ""),
            validation_day or observed.date(),
        )
        if flags:
            raise ReviewError(409, "The record still has extraction flags: " + ", ".join(f["rule"] for f in flags) + ".")
    store.update_linked_details(source, source_id, linked["account_id"], updated)
    store.record_linked_edit(row, reason, actor_id, observed, diff)
    return diff
