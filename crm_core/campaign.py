"""Campaign membership, play definitions, eligibility, and sequencer event decisions."""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import NamedTuple, Protocol

from crm_core.account_facts import business_day
from crm_core.calendar_dates import event_window_bounds, matches_event_window, upcoming_date
from crm_core.outreach_status import event_outreach_status, observed_outreach_status
from crm_core.task_fields import task_due_at


EVENT_OUTCOMES = {"sent": "sent", "replied": "replied", "bounced": "bounced", "unsubscribed": "opted_out"}
EVENT_COUNTER_FIELDS = {"opened": "open_count", "clicked": "click_count"}
EVENT_TYPES = {*EVENT_OUTCOMES, *EVENT_COUNTER_FIELDS}
PLATFORMS = {"", "cvent", "unknown", "none", "unknown_or_none"}
EVENT_WINDOWS = {"", "0-3", "4-9", "10-18", "none"}
PLATFORM_SIGNAL = "Registration platform - "
WORKABLE_STAGES = {"discovered", "qualified", "enriched", "assigned", "nurture"}
EXCLUDED_ACCOUNT_STAGES = frozenset({"handed_off", "won", "lost"})
CAMPAIGN_CHANNELS = ("email", "linkedin", "call", "multi")
CAMPAIGN_STATUSES = ("draft", "active", "paused", "done")
MEMBER_STATUSES = ("active", "paused", "finished", "removed")
PERSONA_TIERS = ("P1", "P2", "other")
MANUAL_STEP_TYPES = ("linkedin_connect", "linkedin_message", "call")
STEP_TYPE_LABELS = {
    "linkedin_connect": "LinkedIn connect",
    "linkedin_message": "LinkedIn message",
    "call": "Call",
}
STEP_TASK_KINDS = {
    "linkedin_connect": "linkedin",
    "linkedin_message": "linkedin",
    "call": "call",
}

# Authoritative R5-02 seeded plays from docs/architecture.md section 4.5.
# Uses the story name "Timing window" per R5-02 decision.
SEEDED_PLAYS = (
    {
        "seed_key": "displacement-associations",
        "name": "Displacement - associations",
        "organization_type": "Association",
        "platform": "cvent",
        "min_members": None,
        "event_window": "",
        "description": "Associations with confirmed Cvent usage.",
        "message_angle": "Switch from Cvent; member pricing, cost, ease",
    },
    {
        "seed_key": "displacement-corporate",
        "name": "Displacement - corporate",
        "organization_type": "Corporate",
        "platform": "cvent",
        "min_members": None,
        "event_window": "",
        "description": "Corporate accounts with confirmed Cvent usage.",
        "message_angle": "Switch from Cvent; AI, experience, cost",
    },
    {
        "seed_key": "agency-multiplier",
        "name": "Agency multiplier",
        "organization_type": "Agency",
        "platform": "",
        "min_members": None,
        "event_window": "",
        "description": "Event agencies managing multiple client events.",
        "message_angle": "One platform across client events",
    },
    {
        "seed_key": "greenfield-associations",
        "name": "Greenfield - associations",
        "organization_type": "Association",
        "platform": "unknown_or_none",
        "min_members": 10000,
        "event_window": "",
        "description": "Large associations (10,000+ members) with no known event platform.",
        "message_angle": "Modernize registration and conference",
    },
    {
        "seed_key": "timing-window",
        "name": "Timing window",
        "organization_type": "",
        "platform": "",
        "min_members": None,
        "event_window": "4-9",
        "description": "Accounts with an upcoming event 4-9 months out.",
        "message_angle": "Planning-window outreach",
    },
)


class CampaignError(Exception):
    def __init__(self, status, message=""):
        super().__init__(message)
        self.status = status


class EventPlan(NamedTuple):
    outcome: str | None
    direction: str | None
    pause: bool
    person_status: str | None
    stage: str | None
    suppression: str | None


class CampaignRepository(Protocol):
    def view(self, view_id): ...
    def create_view(self, name, account_type, platform, actor_id, occurred_at,
                    *, is_play=False, description="", message_angle="", min_members=None, event_window=""): ...
    def update_play(self, view_id, *, name, description, message_angle, is_play): ...
    def create_campaign(self, name, view_id, actor_id, occurred_at,
                        *, channel="email", sequencer_sequence_id="", owner_id=None, status="draft"): ...
    def update_campaign(self, campaign_id, *, channel, sequencer_sequence_id, owner_id, status): ...
    def owner_exists(self, owner_id): ...
    def has_cvent_evidence(self, account_id): ...
    def qualification_signals(self, account_id): ...
    def is_blocked(self, account_id, person_id): ...
    def available_people(self, campaign_id): ...
    def insert_member(self, campaign_id, person_id, actor_id, occurred_at): ...
    def member_row(self, campaign_id, person_id): ...
    def reactivate_member(self, member_id, actor_id, occurred_at): ...
    def update_member_status(self, member_id, status, removed_reason): ...
    def membership_exists(self, campaign_id, person_id): ...
    def active_in_other_campaign(self, campaign_id, person_id): ...
    def event_hash(self, event_id): ...
    def event_member(self, member_id): ...
    def system_actor(self): ...
    def save_event(self, event_id, member_id, event_type, note, content_hash,
                   occurred_at, received_at, member, actor_id, plan): ...
    def create_campaign_step(self, campaign_id, *, day_offset, step_type, instruction_text): ...
    def active_step_members(self): ...
    def next_incomplete_step(self, campaign_id, member_id): ...
    def previous_step_completion(self, campaign_id, member_id, before_step_order): ...
    def step_task_exists(self, member_id, step_id): ...
    def create_step_task(self, *, account_id, person_id, owner_id, campaign_member_id, campaign_step_id,
                         title, kind, note, due_on, due_at, created_at): ...
    def audit(self, actor_id, account_id, action, details, occurred_at): ...


def require_campaign_access(user):
    if user["role"] not in {"admin", "manager", "sdr"}:
        raise CampaignError(403)


def persona_tier(person):
    raw = (person.get("persona") if isinstance(person, dict) else person["persona"]) or ""
    normalized = raw.strip().upper()
    return normalized if normalized in {"P1", "P2"} else "other"


def _row_value(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _clean_text(value, max_length):
    cleaned = (value or "").strip() if isinstance(value, str) else ""
    if len(cleaned) > max_length:
        raise CampaignError(400, f"Value must be at most {max_length} characters.")
    return cleaned


def save_view(store: CampaignRepository, name, account_type, platform, actor_id, occurred_at,
              *, is_play=False, description="", message_angle="", min_members=None, event_window="",
              filters=None):
    if platform not in PLATFORMS:
        raise CampaignError(400, "Choose an available platform filter.")
    if event_window not in EVENT_WINDOWS:
        raise CampaignError(400, "Choose an available event window filter.")
    if min_members is not None and (type(min_members) is not int or min_members < 0):
        raise CampaignError(400, "Minimum members must be a non-negative whole number.")
    desc = _clean_text(description, 500)
    angle = _clean_text(message_angle, 300)
    import json
    allowed_keys = (
        "filter", "source", "owner", "stage", "org_type", "region", "platform",
        "event_window", "scoring_filter", "score_min", "score_max", "show_suppressed", "sort",
    )
    cleaned_filters = {}
    if isinstance(filters, dict):
        for key in allowed_keys:
            val = filters.get(key)
            if val not in (None, ""):
                cleaned_filters[key] = str(val).strip()[:120]
    try:
        view_id = store.create_view(
            name, account_type, platform, actor_id, occurred_at,
            is_play=bool(is_play), description=desc, message_angle=angle,
            min_members=min_members, event_window=event_window,
            filters_json=json.dumps(cleaned_filters, sort_keys=True),
        )
    except TypeError:
        view_id = store.create_view(
            name, account_type, platform, actor_id, occurred_at,
            is_play=bool(is_play), description=desc, message_angle=angle,
            min_members=min_members, event_window=event_window,
        )
    if view_id is None:
        raise CampaignError(409, "A saved view with this name already exists.")
    store.audit(actor_id, None, "sales_view_created", {
        "view_id": view_id, "is_play": bool(is_play),
    }, occurred_at)
    return view_id


def update_play(store: CampaignRepository, view, *, name, description, message_angle, is_play, actor_id, occurred_at):
    clean_name = _clean_text(name, 120)
    if not clean_name:
        raise CampaignError(400, "Enter a name for this saved view or play.")
    desc = _clean_text(description, 500)
    angle = _clean_text(message_angle, 300)
    updated = store.update_play(
        view["id"], name=clean_name, description=desc, message_angle=angle, is_play=bool(is_play),
    )
    if not updated:
        raise CampaignError(409, "A saved view with this name already exists.")
    store.audit(actor_id, None, "sales_view_play_updated", {
        "view_id": view["id"], "is_play": bool(is_play),
    }, occurred_at)


def save_campaign(store: CampaignRepository, name, view_id, actor_id, occurred_at,
                  *, channel="email", sequencer_sequence_id="", owner_id=None, status="draft"):
    if view_id is not None and store.view(view_id) is None:
        raise CampaignError(404)
    if channel not in CAMPAIGN_CHANNELS:
        raise CampaignError(400, "Choose an available campaign channel.")
    if status not in CAMPAIGN_STATUSES:
        raise CampaignError(400, "Choose an available campaign status.")
    sequence_id = _clean_text(sequencer_sequence_id, 128)
    resolved_owner = actor_id if owner_id is None else owner_id
    if not store.owner_exists(resolved_owner):
        raise CampaignError(400, "Choose an active campaign owner.")
    campaign_id = store.create_campaign(
        name, view_id, actor_id, occurred_at,
        channel=channel, sequencer_sequence_id=sequence_id, owner_id=resolved_owner, status=status,
    )
    if campaign_id is None:
        raise CampaignError(409, "A campaign with this name already exists.")
    store.audit(actor_id, None, "campaign_created", {
        "campaign_id": campaign_id, "channel": channel, "status": status,
        "has_sequence": bool(sequence_id), "owner_id": resolved_owner,
    }, occurred_at)
    return campaign_id


def update_campaign(store: CampaignRepository, campaign, *, channel, sequencer_sequence_id,
                    owner_id, status, actor_id, occurred_at):
    if channel not in CAMPAIGN_CHANNELS:
        raise CampaignError(400, "Choose an available campaign channel.")
    if status not in CAMPAIGN_STATUSES:
        raise CampaignError(400, "Choose an available campaign status.")
    sequence_id = _clean_text(sequencer_sequence_id, 128)
    if not store.owner_exists(owner_id):
        raise CampaignError(400, "Choose an active campaign owner.")
    store.update_campaign(
        campaign["id"], channel=channel, sequencer_sequence_id=sequence_id,
        owner_id=owner_id, status=status,
    )
    store.audit(actor_id, None, "campaign_updated", {
        "campaign_id": campaign["id"], "channel": channel, "status": status,
        "has_sequence": bool(sequence_id), "owner_id": owner_id,
    }, occurred_at)


def _account_platform_kind(store: CampaignRepository, account):
    if store.has_cvent_evidence(account["id"]):
        return "cvent"
    stored_platform = (_row_value(account, "platform") or "").strip().casefold()
    if stored_platform == "cvent":
        return "cvent"
    if stored_platform == "other_detected":
        return "other_detected"
    if stored_platform == "none":
        return "none"
    platforms = {
        signal["label"].removeprefix(PLATFORM_SIGNAL).casefold()
        for signal in store.qualification_signals(account["id"])
        if signal["label"].startswith(PLATFORM_SIGNAL)
    }
    if "cvent" in platforms:
        return "cvent"
    return "other_detected" if platforms else "unknown"


def matches_view(store: CampaignRepository, account, view, *, today=None):
    if view is None:
        return True
    if view["organization_type"] and (account["organization_type"] or "").casefold() != view["organization_type"].casefold():
        return False
    platform_filter = view["platform"] or ""
    if platform_filter:
        kind = _account_platform_kind(store, account)
        if platform_filter == "cvent" and kind != "cvent":
            return False
        if platform_filter == "unknown" and kind != "unknown":
            return False
        if platform_filter == "none" and kind != "none":
            return False
        if platform_filter == "unknown_or_none" and kind not in {"unknown", "none"}:
            return False
    min_members = _row_value(view, "min_members")
    if min_members is not None:
        members = _row_value(account, "members")
        if members is None or members < min_members:
            return False
    event_window = _row_value(view, "event_window") or ""
    if event_window:
        if today is None:
            return False
        bounds = event_window_bounds(event_window, today)
        next_event = _row_value(account, "next_event") or _row_value(account, "next_event_date")
        if not matches_event_window(upcoming_date(next_event, today), event_window, bounds):
            return False
    return True


def eligibility_reason(person, account, *, blocked):
    """Return None if eligible under all six R5-02 rules, else a concise explanation."""
    if not person["unlocked"]:
        return "Contact is locked."
    if not person["email_verified"] or not person["email"]:
        return "Email is missing or unverified."
    if blocked:
        return "Contact or account is suppressed or marked do not contact."
    if account["stage"] in EXCLUDED_ACCOUNT_STAGES:
        return "Account is already handed off or closed."
    return None


def eligible(person, account, *, blocked):
    return eligibility_reason(person, account, blocked=blocked) is None


def campaign_candidates(store: CampaignRepository, campaign_id, scope, view, *, today=None):
    candidates = []
    for person in store.available_people(campaign_id):
        account = scope.get(person["account_id"])
        if (account and account["owner_id"] and matches_view(store, account, view, today=today)
                and eligible(person, account, blocked=store.is_blocked(account["id"], person["id"]))):
            candidates.append(dict(person, account_name=account["name"], persona_tier=persona_tier(person)))
    return candidates


def enroll(store: CampaignRepository, campaign, person, account, view, actor_id, occurred_at, *, today=None):
    reason = eligibility_reason(person, account, blocked=store.is_blocked(account["id"], person["id"]))
    if reason is not None:
        raise CampaignError(403, f"This contact is ineligible for the campaign. {reason}")
    if not matches_view(store, account, view, today=today):
        raise CampaignError(403, "This contact is ineligible for the campaign. Account does not match this play.")
    existing = store.member_row(campaign["id"], person["id"])
    if existing is not None:
        if existing["status"] in {"active", "paused"}:
            return "existing"
        if store.active_in_other_campaign(campaign["id"], person["id"]):
            raise CampaignError(409, "This contact is active in another campaign.")
        if not store.reactivate_member(existing["id"], actor_id, occurred_at):
            raise CampaignError(409, "This contact is active in another campaign.")
        if observed_outreach_status(person) == "not_contacted":
            store.mark_in_sequence(person["id"])
        store.audit(actor_id, account["id"], "campaign_member_reenrolled",
                    {"campaign_id": campaign["id"], "person_id": person["id"], "previous_status": existing["status"]},
                    occurred_at)
        return "reactivated"
    if store.insert_member(campaign["id"], person["id"], actor_id, occurred_at):
        if observed_outreach_status(person) == "not_contacted":
            store.mark_in_sequence(person["id"])
        store.audit(actor_id, account["id"], "campaign_member_added",
                    {"campaign_id": campaign["id"], "person_id": person["id"]}, occurred_at)
        return "added"
    if not store.membership_exists(campaign["id"], person["id"]):
        raise CampaignError(409, "This contact is active in another campaign.")
    return "existing"


def enroll_from_play(store: CampaignRepository, campaign, view, scope, persona_tiers,
                     actor_id, occurred_at, *, today=None):
    """Bulk-enroll eligible contacts on owned accounts matching the play and selected persona tiers."""
    selected_tiers = {tier for tier in persona_tiers if tier in PERSONA_TIERS}
    if not selected_tiers:
        raise CampaignError(400, "Select at least one persona tier.")
    summary = {"added": 0, "reactivated": 0, "skipped": 0, "reasons": {}}
    for person in store.available_people(campaign["id"]):
        if persona_tier(person) not in selected_tiers:
            continue
        account = scope.get(person["account_id"])
        if not account or not account["owner_id"]:
            continue
        if not matches_view(store, account, view, today=today):
            continue
        try:
            outcome = enroll(store, campaign, person, account, view, actor_id, occurred_at, today=today)
        except CampaignError as error:
            summary["skipped"] += 1
            text = str(error) or "Ineligible"
            summary["reasons"][text] = summary["reasons"].get(text, 0) + 1
            continue
        if outcome in {"added", "reactivated"}:
            summary[outcome] += 1
        else:
            summary["skipped"] += 1
    return summary


def update_member_status(store: CampaignRepository, campaign, member, *, status, removed_reason,
                         actor_id, occurred_at):
    if status not in MEMBER_STATUSES:
        raise CampaignError(400, "Choose an available member status.")
    reason = _clean_text(removed_reason, 300) if status == "removed" else ""
    if status == "removed" and not reason:
        raise CampaignError(400, "Enter a reason when removing a contact from a campaign.")
    if status == "active" and store.is_blocked(member["account_id"], member["person_id"]):
        raise CampaignError(403, "Contact or account is suppressed or marked do not contact.")
    if status == "active" and member["status"] != "active":
        if store.active_in_other_campaign(campaign["id"], member["person_id"]):
            raise CampaignError(409, "This contact is active in another campaign.")
    if member["status"] == status and (status != "removed" or member["removed_reason"] == reason):
        return False
    if not store.update_member_status(member["id"], status, reason):
        raise CampaignError(409, "This contact is active in another campaign.")
    store.audit(actor_id, member["account_id"], "campaign_member_status_changed", {
        "campaign_id": campaign["id"], "person_id": member["person_id"],
        "previous_status": member["status"], "status": status, "removed_reason": reason,
    }, occurred_at)
    return True


def save_campaign_step(store: CampaignRepository, campaign, *, day_offset, step_type, instruction_text,
                       actor_id, occurred_at):
    if step_type not in MANUAL_STEP_TYPES:
        raise CampaignError(400, "Choose LinkedIn connect, LinkedIn message, or Call.")
    if type(day_offset) is not int or day_offset < 0 or day_offset > 3650:
        raise CampaignError(400, "Day offset must be a non-negative whole number.")
    instruction = _clean_text(instruction_text, 1000)
    step_id, step_order = store.create_campaign_step(
        campaign["id"], day_offset=day_offset, step_type=step_type, instruction_text=instruction,
    )
    store.audit(actor_id, None, "campaign_step_created", {
        "campaign_id": campaign["id"], "step_id": step_id, "step_order": step_order,
        "day_offset": day_offset, "step_type": step_type,
    }, occurred_at)
    return step_id


def _anchor_day(value, timezone_name):
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return business_day(parsed, timezone_name)


def advance_campaign_steps(store: CampaignRepository, today, occurred_at, timezone_name="Asia/Kolkata"):
    """Create the next due manual step task for each active member of an active campaign.

    Step 1 anchors on campaign_members.added_at; each subsequent step anchors on the
    preceding completed step's tasks.completed_at for the same campaign_member_id.
    Both anchor timestamps are evaluated in timezone_name.
    """
    created = 0
    for member in store.active_step_members():
        if store.is_blocked(member["account_id"], member["person_id"]):
            continue
        step = store.next_incomplete_step(member["campaign_id"], member["id"])
        if step is None:
            continue
        if store.step_task_exists(member["id"], step["id"]):
            continue
        previous = store.previous_step_completion(member["campaign_id"], member["id"], step["step_order"])
        anchor_raw = member["added_at"] if previous is None else previous["completed_at"]
        anchor_day = _anchor_day(anchor_raw, timezone_name)
        if anchor_day is None:
            continue
        due_day = anchor_day + timedelta(days=int(step["day_offset"]))
        if due_day > today:
            continue
        due_on = due_day.isoformat()
        owner_timezone = member["owner_timezone"] or "UTC"
        title = f"{STEP_TYPE_LABELS[step['step_type']]} - {member['person_name']}"
        if store.create_step_task(
            account_id=member["account_id"],
            person_id=member["person_id"],
            owner_id=member["owner_id"],
            campaign_member_id=member["id"],
            campaign_step_id=step["id"],
            title=title,
            kind=STEP_TASK_KINDS[step["step_type"]],
            note=step["instruction_text"] or "",
            due_on=due_on,
            due_at=task_due_at(due_on, owner_timezone),
            created_at=occurred_at,
        ):
            created += 1
    return created


def plan_sequence_event(event_type, person_status, account_stage, do_not_contact):
    outcome = EVENT_OUTCOMES.get(event_type)
    if event_type == "replied":
        status = event_outreach_status(person_status, outcome, restricted=do_not_contact)
        stage = "engaged" if account_stage in WORKABLE_STAGES or account_stage == "working" else None
        return EventPlan(outcome, "inbound", True, status, stage, None)
    if event_type == "sent":
        stage = "working" if account_stage in WORKABLE_STAGES else None
        return EventPlan(outcome, "outbound", False, None, stage, None)
    if event_type in {"bounced", "unsubscribed"}:
        status = event_outreach_status(person_status, outcome, restricted=do_not_contact)
        reason = "opt_out" if outcome == "opted_out" else "bounced"
        return EventPlan(outcome, "inbound", True, status, None, reason)
    return EventPlan(None, None, False, None, None, None)


def record_sequence_event(store: CampaignRepository, event, received_at):
    event_id, member_id, event_type = (event.get(key) for key in ("event_id", "member_id", "type"))
    note = event.get("note", "")
    raw_ext_contact = event.get("external_contact_id", "")
    if (not isinstance(event_id, str) or not event_id.strip() or len(event_id) > 180
            or type(member_id) is not int or not 0 < member_id < 2**63
            or not isinstance(event_type, str) or event_type not in EVENT_TYPES
            or not isinstance(note, str) or len(note) > 4000
            or not isinstance(raw_ext_contact, str) or len(raw_ext_contact.strip()) > 180
            or any(ord(ch) < 32 for ch in raw_ext_contact)):
        raise CampaignError(400, "Event ID, member ID, or event type is invalid.")
    external_contact_id = raw_ext_contact.strip()
    occurred_at = received_at
    if "occurred_at" in event:
        try:
            occurred_at = datetime.fromisoformat(event["occurred_at"])
            if occurred_at.utcoffset() is None:
                raise ValueError
            occurred_at.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError) as error:
            raise CampaignError(400, "Use an ISO 8601 event timestamp with a timezone.") from error
    content_hash = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()
    previous = store.event_hash(event_id)
    if previous is not None:
        if previous != content_hash:
            raise CampaignError(409, "That event ID has already been used for another event.")
        return False
    member = store.event_member(member_id)
    if member is None:
        raise CampaignError(404, "Campaign member not found.")
    restricted = member["do_not_contact"] or (event_type == "replied" and store.is_blocked(member["account_id"], member["id"]))
    plan = plan_sequence_event(event_type, observed_outreach_status(member), member["stage"], restricted)
    actor_id = None
    if plan.outcome:
        actor = store.system_actor()
        if actor["active"]:
            raise CampaignError(409, "The reserved integration user is active. An admin must resolve the account conflict.")
        actor_id = actor["id"]
    store.save_event(event_id, member_id, event_type, note, content_hash,
                     occurred_at, received_at, member, actor_id, plan,
                     external_contact_id=external_contact_id)
    return True
