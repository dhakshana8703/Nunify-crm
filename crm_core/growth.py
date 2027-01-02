"""Qualification, outreach rules and credit-controlled enrichment use cases."""

import calendar
import inspect
import re
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import date, datetime, timedelta, timezone
from typing import Protocol
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from crm_core.access import STAFF
from crm_core.credit_history import credit_amount_text
from crm_core.credit_ledger import parse_credits
from crm_core.fit_scoring import (
    DEFAULT_QUALIFIED_AT, DEFAULT_SCORING_WEIGHTS, WEIGHT_LABELS, evaluate_account_fit, merged_scoring_weights,
    validate_scoring_weights,
)
from crm_core.suppression import normalize_domain_rule
from crm_core.suppression_metadata import REASON_CODES
from crm_core.website_crawl import FRESHNESS_DAYS, is_crawl_fresh, merged_crawl_config
from organization_identity import is_platform_domain, root_domain

QUALIFICATION_SCOPES = {
    "all": "All saved-source accounts", "cvent": "Cvent",
    "directory": "Directory of Associations", "both": "Both sources",
}
QUALIFICATION_BATCH_SIZE = 50
CRAWL_BATCH_SIZE = 25
CRAWL_LEASE_DURATION = timedelta(minutes=5)
CRAWL_HEARTBEAT_INTERVAL = timedelta(minutes=1)
WEBSITE_CRAWL_KIND = "website_crawl"
ACCOUNT_STAGES = (
    "discovered", "qualified", "disqualified", "enriched", "assigned",
    "working", "engaged", "positive", "handed_off", "won", "lost", "nurture",
)
FIT_STAGES = {"discovered", "qualified", "disqualified"}
DEFAULT_RULES = {
    "conference_terms": ["conference", "annual meeting", "summit", "convention", "expo", "symposium"],
    "platform_domains": {"cvent.com": "Cvent", "cventevents.com": "Cvent", "swoogo.com": "Swoogo",
                         "eventbrite.com": "Eventbrite", "whova.com": "Whova"},
    "qualified_at": DEFAULT_QUALIFIED_AT,
    "auto_at": 60,
    "daily_auto_budget": 10,
    "auto_enabled": False,
    "scoring_enabled": False,
    "rules_version": 1,
    "scoring_weights": dict(DEFAULT_SCORING_WEIGHTS),
    "persona_titles": {"association": "Director of Meetings", "corporate": "Head of Events",
                       "agency": "Head of Production", "organizer": "Event Director",
                       "university": "Director of Conferences", "other": "Event Lead"},
    "persona_tiers": {
        "association": {
            "P1": ["Executive Director", "CEO", "Chief Executive Officer", "VP of Meetings and Events",
                   "Director of Meetings and Events", "Director of Meetings", "VP Education",
                   "VP of Education", "VP Conferences", "VP of Conferences"],
            "P2": ["Meetings Manager", "Conference Manager", "Registration Manager", "Membership Director"],
        },
        "corporate": {
            "P1": ["CMO", "Chief Marketing Officer", "VP Events", "VP of Events", "Head of Events",
                   "VP Marketing", "VP of Marketing", "Head of Field Marketing"],
            "P2": ["Event Manager", "Event Marketing Manager", "Marketing Ops"],
        },
        "agency": {
            "P1": ["Founder", "MD", "Managing Director", "Head of Production", "Client Services Director"],
            "P2": ["Senior Producer", "Event Technology Manager"],
        },
        "organizer": {
            "P1": ["CEO", "Chief Executive Officer", "Event Director", "Head of Operations"],
            "P2": ["Registration Manager", "Ops Manager", "Operations Manager", "Exhibitor Sales Manager"],
        },
        "university": {
            "P1": ["Director of Conferences", "Director of Events", "Continuing Education Director"],
            "P2": ["Event Coordinator"],
        },
        "other": {
            "P1": ["Event Lead", "Head of Events", "Event Director", "Director of Meetings and Events",
                   "Director of Conferences"],
            "P2": ["Meetings Manager", "Conference Manager", "Event Manager", "Event Coordinator"],
        },
    },
}


def merged_persona_tiers(raw=None):
    merged = {
        org: {"P1": list(tiers["P1"]), "P2": list(tiers["P2"])}
        for org, tiers in DEFAULT_RULES["persona_tiers"].items()
    }
    if isinstance(raw, dict):
        for org in merged:
            entry = raw.get(org)
            if not isinstance(entry, dict):
                continue
            for tier in ("P1", "P2"):
                items = entry.get(tier)
                if isinstance(items, (list, tuple)):
                    cleaned = list(dict.fromkeys(str(item).strip() for item in items if str(item).strip()))
                    merged[org][tier] = cleaned
    return merged


def _persona_type(org_type):
    key = (org_type or "").strip().casefold()
    return "corporate" if key in {"", "unknown"} else key


def ordered_persona_titles(config, org_type):
    tiers = merged_persona_tiers((config or {}).get("persona_tiers"))
    key = _persona_type(org_type)
    entry = tiers[key] if key in tiers else tiers["other"]
    p1 = tuple(entry["P1"])
    p2 = tuple(entry["P2"])
    combined = tuple(dict.fromkeys((*p1, *p2)))[:99]
    return combined, p1, p2


def classify_candidate_persona(title, config, org_type):
    text = (title or "").strip().casefold()
    if not text:
        return "P2"
    _combined, p1, p2 = ordered_persona_titles(config, org_type)
    if any(term.casefold() in text for term in p1 if term.strip()):
        return "P1"
    if any(term.casefold() in text for term in p2 if term.strip()):
        return "P2"
    return "P2"


def merged_qualification_rules(raw=None):
    merged = {**DEFAULT_RULES}
    if isinstance(raw, dict):
        merged.update({k: v for k, v in raw.items() if k in DEFAULT_RULES})
    merged["scoring_weights"] = merged_scoring_weights(merged.get("scoring_weights"))
    merged["persona_tiers"] = merged_persona_tiers(merged.get("persona_tiers"))
    q_at = merged.get("qualified_at")
    merged["qualified_at"] = q_at if isinstance(q_at, int) and not isinstance(q_at, bool) else DEFAULT_QUALIFIED_AT
    ver = merged.get("rules_version")
    merged["rules_version"] = ver if isinstance(ver, int) and not isinstance(ver, bool) and ver >= 1 else 1
    merged["scoring_enabled"] = bool(merged.get("scoring_enabled", False))
    return merged
APOLLO_EMPTY_SEARCH = "Apollo returned no matching contacts."
CONTACT_DISCOVERY_OPTIONS = (
    ("", "All"),
    ("contacts_found", "Contacts found"),
    ("no_contacts_found", "No contacts found"),
    ("pending", "Search pending"),
    ("failed", "Search failed"),
    ("not_searched", "Not searched"),
)
CONTACT_DISCOVERY_LABELS = dict(CONTACT_DISCOVERY_OPTIONS[1:])


def contact_discovery_status(latest_job) -> tuple[str, str]:
    """Classify an account's latest people_search job into one UI discovery state."""
    if latest_job is None:
        return "not_searched", CONTACT_DISCOVERY_LABELS["not_searched"]
    state = latest_job["state"]
    if state in {"queued", "processing"}:
        return "pending", CONTACT_DISCOVERY_LABELS["pending"]
    if state in {"failed", "blocked"}:
        return "failed", CONTACT_DISCOVERY_LABELS["failed"]
    if state == "done":
        error = latest_job["error"] or ""
        if error == APOLLO_EMPTY_SEARCH:
            return "no_contacts_found", CONTACT_DISCOVERY_LABELS["no_contacts_found"]
        if error:
            return "failed", CONTACT_DISCOVERY_LABELS["failed"]
        return "contacts_found", CONTACT_DISCOVERY_LABELS["contacts_found"]
    return "not_searched", CONTACT_DISCOVERY_LABELS["not_searched"]
APOLLO_PERSONA_TITLES = {
    "association": ("Executive Director", "Chief Executive Officer", "CEO", "VP of Meetings and Events",
                    "Director of Meetings and Events", "Director of Meetings", "VP of Education", "VP of Conferences"),
    "corporate": ("Chief Marketing Officer", "CMO", "VP of Events", "Head of Events", "VP of Marketing",
                  "Head of Field Marketing"),
    "agency": ("Founder", "Managing Director", "Head of Production", "Client Services Director"),
    "organizer": ("Chief Executive Officer", "CEO", "Event Director", "Head of Operations"),
    "university": ("Director of Conferences", "Director of Events", "Continuing Education Director"),
    "other": ("Event Lead", "Head of Events", "Event Director", "Director of Meetings and Events", "Director of Conferences"),
}
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


class GrowthInvalid(ValueError):
    pass


class GrowthConflict(ValueError):
    pass


class GrowthRestricted(ValueError):
    pass


class GrowthMissing(ValueError):
    pass


class EnrichmentProvider(Protocol):
    def __call__(self, job: dict, *, idempotency_key: str) -> dict: ...


class GrowthStore(Protocol):
    def atomic(self): ...
    def rules(self): ...
    def save_rules(self, config): ...
    def evidence(self, account_id): ...
    def fit_evidence(self, account_id, *, day=None, config=None): ...
    def save_qualification(self, account_id, score, signals, observed, *, breakdown=None, rules_version=1,
                           refresh_facts=True): ...
    def work_state(self, account_id): ...
    def existing_disqualification_reason(self, account_id): ...
    def apply_stage(self, account_id, stage, expected_revision, *, disqualification_reason=None): ...
    def set_qualification_override(self, account_id, override): ...
    def save_qualification_override(self, account_id, override, observed, *, rules_version=1): ...
    def qualification(self, account_id): ...
    def recalculate_all_scored(self, config, observed, *, planning=(4, 9)): ...
    def nightly_recalculation_state(self): ...
    def save_nightly_recalculation_state(self, state): ...
    def nightly_recalculation_targets(self, cursor, limit): ...
    def active_qualification_job(self, *, job_kind="qualification"): ...
    def any_active_qualification_job(self): ...
    def active_crawl_job(self): ...
    def claim_crawl_job(self, token, observed_at, lease_until): ...
    def renew_crawl_job(self, job_id, token, observed_at, lease_until): ...
    def owns_crawl_job(self, job_id, token, *, observed_at=None): ...
    def fail_crawl_job(self, job_id, token, message, *, finished_at=None): ...
    def create_qualification_job(self, user_id, scope, config, observed, day, planning,
                                 *, job_kind="qualification", force_recrawl=False, target_account_id=None): ...
    def qualification_candidates(self): ...
    def save_qualification_targets(self, job_id, account_ids): ...
    def qualification_status(self, job_id): ...
    def requeue_qualification_job(self, job_id): ...
    def qualification_targets(self, job, limit): ...
    def crawl_job_targets(self, job, limit): ...
    def finish_qualification_batch(self, job, **progress): ...
    def fail_qualification_batch(self, job, message): ...
    def record_job_account_outcome(self, job_id, account_id, outcome, observed_at): ...
    def save_account_crawl_outcome(self, account_id, outcome, observed_at): ...
    def recompute_crawl_job_progress(self, job_id, *, cursor, finished_at, lease_token=None): ...
    def reset_failed_crawl_targets(self, job_id): ...
    def account(self, account_id, day): ...
    def account_relation(self, account, actor, observed): ...
    def restriction_for(self, account_id, person_id=None, *, candidate_email=None): ...
    def person(self, account_id, person_id): ...
    def candidate_ids(self, account_id, person_id=None): ...
    def bind_candidate_id(self, account_id, person_id, provider_id): ...
    def name_was_edited(self, person_id): ...
    def has_credit_job(self, account_id, action, person_id): ...
    def empty_search_job_id(self, account_id): ...
    def daily_quota(self, user_id): ...
    def replace_daily_quota(self, user_id, quota): ...
    def credit_usage(self, user_id, day, *, reserved_job_id=None): ...
    def auto_usage(self, day): ...
    def reserve_credit_job(self, job): ...
    def claimable_credit_jobs(self, observed, *, job_id=None): ...
    def hold_credit_job(self, job_id, reason, *, release=False): ...
    def claim_credit_job(self, job, token, expires_at, *, may_spend=False): ...
    def owns_credit_job(self, job_id, token): ...
    def charge_credit(self, job, observed, credits=1, *, confirmed=False): ...
    def save_unlocked_email(self, person_id, email, *, verified=True, name=None): ...
    def save_enriched_contact(self, account_id, name, title, *, apollo_person_id=None, persona="P1"): ...
    def complete_credit_job(self, job_id, note=None): ...
    def fail_credit_job(self, job_id, token, reason): ...
    def credit_job(self, job_id): ...
    def retry_credit_job(self, job_id): ...
    def account_exists(self, account_id): ...
    def save_rule(self, kind, value, reason, actor_id, observed, *, source, reason_note): ...
    def remove_rule(self, rule_id, observed): ...
    def refresh_suppressed_accounts(self): ...
    def source_funnel(self): ...
    def audit(self, actor_id, account_id, action, details, observed): ...


def local_day(user, observed):
    return observed.astimezone(ZoneInfo(user["timezone"])).date()


def daily_quota_status(store: GrowthStore, user, observed):
    day = local_day(user, observed)
    remaining = max(0, store.daily_quota(user["id"]) - store.credit_usage(user["id"], day.isoformat()))
    reset_day = day + timedelta(days=1)
    return {"remaining": remaining, "reset": f"{reset_day} 00:00 ({user['timezone']})"}


def utc_day(observed):
    return observed.astimezone(timezone.utc).date().isoformat()


def _offset_months(day, count):
    year, month = divmod(day.year * 12 + day.month - 1 + count, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def scoring_is_enabled(config) -> bool:
    """Return the single authoritative workspace scoring ON/OFF setting."""
    return bool((config or {}).get("scoring_enabled", False))


def fit_satisfies(qualification, config, *, suppressed=False):
    if suppressed:
        return False
    if not scoring_is_enabled(config):
        if qualification and qualification["override"] is not None:
            return bool(qualification["override"])
        return True
    if not qualification:
        return False
    if qualification["override"] is not None:
        return bool(qualification["override"])
    return qualification["score"] is not None and qualification["score"] >= config["qualified_at"]


def require_admin(user):
    if user["role"] != "admin":
        raise GrowthRestricted()


def account_credit_access(store: GrowthStore, user, qualification, config, *, observed, suppressed=False):
    quota = daily_quota_status(store, user, observed) if user["role"] == "sdr" else None
    return {
        "can_approve": user["role"] in STAFF,
        "can_enrich": fit_satisfies(qualification, config, suppressed=suppressed),
        "scoring_enabled": scoring_is_enabled(config),
        "auto_at": config["auto_at"],
        "remaining": quota["remaining"] if quota else None,
        "reset": quota["reset"] if quota else None,
    }


def _stage(store, account_id, fit, *, qualification=None, disqualification_reason=None):
    state = store.work_state(account_id)
    stage = _next_fit_stage(state, fit)
    override = qualification["override"] if qualification is not None else None
    reason = None
    if not fit:
        if disqualification_reason is not None:
            reason = disqualification_reason
        elif override == 0:
            reason = store.existing_disqualification_reason(account_id) or "manager_override"
        else:
            reason = "low_fit"
    if stage is not None:
        store.apply_stage(
            account_id, stage, state["revision"] if state is not None else None,
            disqualification_reason=reason if stage == "disqualified" else None,
        )
    elif (
        state is not None
        and state["owner_id"] is None
        and state["stage"] == "disqualified"
        and not fit
        and reason is not None
    ):
        existing = store.existing_disqualification_reason(account_id)
        if reason == "suppressed" and existing != "suppressed":
            store.apply_stage(account_id, "disqualified", state["revision"], disqualification_reason="suppressed")
        elif override is None and reason != existing and existing in {None, "low_fit", "suppressed", "manager_override"}:
            store.apply_stage(account_id, "disqualified", state["revision"], disqualification_reason=reason)


def _next_fit_stage(work, fit):
    target = "qualified" if fit else "disqualified"
    if work is None:
        return target
    if work["owner_id"] is None and work["stage"] in FIT_STAGES and work["stage"] != target:
        return target
    return None


def qualification_target(candidate, scope, config):
    if scope in {"cvent", "both"} and not candidate["has_cvent"]:
        return False
    if scope in {"directory", "both"} and not candidate["has_directory"]:
        return False
    return candidate["score"] is None or _next_fit_stage(candidate, fit_satisfies(candidate, config)) is not None


def score_qualification(store: GrowthStore, account, *, observed, day=None, config,
                        planning=(4, 9), update_stage=True, refresh_facts=True, force=False):
    account_id = account["id"] if isinstance(account, dict) or hasattr(account, "__getitem__") else account
    cfg = merged_qualification_rules(config)
    if not scoring_is_enabled(cfg) and not force:
        return None
    eval_day = day or observed.date()
    evidence = store.fit_evidence(account_id, day=eval_day, config=cfg)
    result = evaluate_account_fit(evidence, observed_on=eval_day, config=cfg, planning=planning)
    store.save_qualification(
        account_id,
        result["score"],
        result["signals"],
        observed,
        breakdown=result["breakdown"],
        rules_version=result["rules_version"],
        refresh_facts=refresh_facts,
    )
    if result["excluded"]:
        qual = store.qualification(account_id)
        if qual is not None and qual["override"] is not None:
            store.set_qualification_override(account_id, None)
    if update_stage:
        qual = store.qualification(account_id)
        fit = False if result["excluded"] else fit_satisfies(qual, cfg)
        _stage(
            store, account_id, fit, qualification=qual,
            disqualification_reason="suppressed" if result["excluded"] else None,
        )
    return result["score"]


def set_qualification_override(store: GrowthStore, account, user, decision, *, observed, planning=(4, 9)):
    if user["role"] not in STAFF:
        raise GrowthRestricted()
    decisions = {"qualified": 1, "disqualified": 0, "auto": None}
    if decision not in decisions:
        raise GrowthInvalid("Choose Qualified, Disqualified, or Automatic.")
    account_id = account["id"]
    # Caller holds store.atomic() (BEGIN IMMEDIATE / PG advisory lock) so check + write stay serialized.
    restriction = store.restriction_for(account_id)
    if restriction:
        raise GrowthConflict(f"Qualification override is blocked by suppression ({restriction}).")
    cfg = merged_qualification_rules(store.rules())
    scoring_on = scoring_is_enabled(cfg)
    previous = store.qualification(account_id)
    prev_override = previous["override"] if previous is not None else None
    new_override = decisions[decision]
    if previous is None:
        if scoring_on:
            score_qualification(store, account, observed=observed, day=local_day(user, observed),
                                config=cfg, planning=planning, update_stage=False, refresh_facts=False, force=True)
            store.set_qualification_override(account_id, new_override)
        else:
            store.save_qualification_override(account_id, new_override, observed, rules_version=cfg["rules_version"])
    else:
        store.set_qualification_override(account_id, new_override)
    qual = store.qualification(account_id)
    state = store.work_state(account_id)
    if not scoring_on and decision == "auto":
        if state is not None and state["owner_id"] is None and state["stage"] in FIT_STAGES and state["stage"] != "discovered":
            store.apply_stage(account_id, "discovered", state["revision"])
    else:
        fit = fit_satisfies(qual, cfg)
        if decision == "disqualified" and state is not None and state["owner_id"] is None and state["stage"] in FIT_STAGES:
            store.apply_stage(account_id, "disqualified", state["revision"], disqualification_reason="manager_override")
        elif decision == "auto" and state is not None and state["owner_id"] is None and state["stage"] == "disqualified":
            if not fit:
                store.apply_stage(account_id, "disqualified", state["revision"], disqualification_reason="low_fit")
            else:
                _stage(store, account_id, fit, qualification=qual)
        else:
            _stage(store, account_id, fit, qualification=qual,
                   disqualification_reason="manager_override" if decision == "disqualified" else None)
    store.audit(user["id"], account_id, "qualification_overridden", {
        "previous_override": prev_override, "override": new_override, "decision": decision,
    }, observed)
    return decision


def run_nightly_fit_recalculation(store: GrowthStore, *, clock, limit=QUALIFICATION_BATCH_SIZE,
                                  planning=(4, 9), timezone_name="Asia/Kolkata"):
    observed = clock()
    crm_day = observed.astimezone(ZoneInfo(timezone_name)).date()
    day_str = crm_day.isoformat()
    state = store.nightly_recalculation_state()
    if state.get("done_day") == day_str:
        return None
    cursor = int(state.get("cursor") or 0) if state.get("day") == day_str else 0
    processed = 0
    with store.atomic():
        cfg = merged_qualification_rules(store.rules())
        if not scoring_is_enabled(cfg):
            return None
        targets = list(store.nightly_recalculation_targets(cursor, limit))
        for account_id in targets:
            score_qualification(
                store, {"id": account_id}, observed=observed, day=crm_day, config=cfg,
                planning=planning, update_stage=True, refresh_facts=False,
            )
            processed += 1
        if len(targets) < limit:
            store.save_nightly_recalculation_state({
                "day": day_str,
                "cursor": 0,
                "done_day": day_str,
                "last_completed_at": observed.astimezone(timezone.utc).isoformat(timespec="microseconds"),
            })
        else:
            store.save_nightly_recalculation_state({
                "day": day_str,
                "cursor": targets[-1],
                "done_day": state.get("done_day"),
            })
    return processed


def queue_qualification_job(store: GrowthStore, user, scope, observed, planning):
    if scope not in QUALIFICATION_SCOPES:
        raise GrowthInvalid("Choose a valid qualification source.")
    config = merged_qualification_rules(store.rules())
    if not scoring_is_enabled(config):
        raise GrowthConflict(
            "Bulk qualification is paused while workspace scoring is OFF. "
            "Turn scoring ON in Qualification settings to score accounts."
        )
    if store.any_active_qualification_job():
        return None
    job_id = store.create_qualification_job(user["id"], scope, config, observed, local_day(user, observed), planning)
    account_ids = [candidate["account_id"] for candidate in store.qualification_candidates()
                   if qualification_target(candidate, scope, config)]
    store.save_qualification_targets(job_id, account_ids)
    count = len(account_ids)
    store.audit(user["id"], None, "qualification_job_queued", {"job_id": job_id, "scope": scope, "accounts": count}, observed)
    return job_id


def retry_qualification_job(store: GrowthStore, user, job_id, observed):
    job = store.qualification_status(job_id)
    if not job or job["state"] != "failed":
        raise GrowthConflict("Only a failed qualification job can be retried.")
    if not scoring_is_enabled(store.rules()):
        raise GrowthConflict(
            "Bulk qualification is paused while workspace scoring is OFF. "
            "Turn scoring ON in Qualification settings before retrying."
        )
    if store.any_active_qualification_job():
        raise GrowthConflict("Wait for the active qualification job to finish before retrying.")
    store.requeue_qualification_job(job_id)
    store.audit(user["id"], None, "qualification_job_retried", {"job_id": job_id}, observed)


def crawl_target_eligible(candidate, scope, observed_at, *, force_recrawl=False, freshness_days=FRESHNESS_DAYS):
    if scope in {"cvent", "both"} and not candidate["has_cvent"]:
        return False
    if scope in {"directory", "both"} and not candidate["has_directory"]:
        return False
    domain = (candidate["domain"] or "").strip() if "domain" in candidate.keys() else ""
    if not domain or is_platform_domain(domain):
        return False
    crawled_at = candidate["website_crawled_at"] if "website_crawled_at" in candidate.keys() else None
    if is_crawl_fresh(crawled_at, observed_at, freshness_days=freshness_days, force=force_recrawl):
        return False
    return True


def queue_website_crawl_job(
    store: GrowthStore,
    user,
    scope,
    observed,
    *,
    planning=(4, 9),
    force_recrawl=False,
    freshness_days=FRESHNESS_DAYS,
):
    if user["role"] not in STAFF:
        raise GrowthRestricted()
    if scope not in QUALIFICATION_SCOPES:
        raise GrowthInvalid("Choose a valid crawl source.")
    if store.any_active_qualification_job():
        return None
    config = merged_crawl_config(store.rules())
    job_id = store.create_qualification_job(
        user["id"],
        scope,
        config,
        observed,
        local_day(user, observed),
        planning,
        job_kind=WEBSITE_CRAWL_KIND,
        force_recrawl=force_recrawl,
    )
    account_ids = sorted({
        candidate["account_id"]
        for candidate in store.qualification_candidates()
        if crawl_target_eligible(candidate, scope, observed, force_recrawl=force_recrawl, freshness_days=freshness_days)
        and not store.restriction_for(candidate["account_id"])
    })
    store.save_qualification_targets(job_id, account_ids)
    store.audit(
        user["id"],
        None,
        "website_crawl_job_queued",
        {"job_id": job_id, "scope": scope, "accounts": len(account_ids), "force_recrawl": bool(force_recrawl)},
        observed,
    )
    return job_id


def retry_website_crawl_job(store: GrowthStore, user, job_id, observed):
    if user["role"] not in STAFF:
        raise GrowthRestricted()
    job = store.qualification_status(job_id)
    if not job or job.get("job_kind") != WEBSITE_CRAWL_KIND:
        raise GrowthMissing()
    if job["state"] != "failed" and not (job["state"] == "done" and (job.get("failed_accounts") or 0) > 0):
        raise GrowthConflict("Only a failed crawl job or job with failed websites can be retried.")
    if store.any_active_qualification_job():
        raise GrowthConflict("Wait for the active job to finish before retrying.")
    store.reset_failed_crawl_targets(job_id)
    store.audit(user["id"], None, "website_crawl_job_retried", {"job_id": job_id}, observed)


def _crawler_accepts_stop_event(crawler_batch_fn) -> bool:
    try:
        params = inspect.signature(crawler_batch_fn).parameters
    except (TypeError, ValueError):
        return False
    return "stop_event" in params


def _resolve_heartbeat_interval(lease_duration: timedelta, heartbeat_interval: timedelta | None) -> timedelta:
    if lease_duration.total_seconds() <= 0:
        raise ValueError("Crawl lease duration must be positive.")
    interval = heartbeat_interval if heartbeat_interval is not None else min(CRAWL_HEARTBEAT_INTERVAL, lease_duration / 3)
    if interval.total_seconds() <= 0 or interval >= lease_duration:
        raise ValueError("Crawl heartbeat interval must be positive and shorter than the lease duration.")
    return interval


def run_website_crawl_batch(
    store: GrowthStore,
    crawler_batch_fn,
    *,
    clock,
    limit: int = CRAWL_BATCH_SIZE,
    max_workers: int = 4,
    allow_private_hosts: bool = False,
    lease_duration: timedelta = CRAWL_LEASE_DURATION,
    heartbeat_interval: timedelta | None = None,
):
    """Execute one crawl batch with main-thread lease renewal and no DB locks across HTTP fetches."""
    interval = _resolve_heartbeat_interval(lease_duration, heartbeat_interval)
    interval_seconds = interval.total_seconds()
    job = None
    token = uuid4().hex
    targets = []
    fetch_targets = []
    with store.atomic():
        now_dt = clock()
        job = store.claim_crawl_job(token, now_dt, now_dt + lease_duration)
        if job is None:
            return None
        targets = store.crawl_job_targets(job, limit)
        if not targets:
            store.recompute_crawl_job_progress(job["id"], cursor=job["last_account_id"], finished_at=now_dt, lease_token=token)
            return job["id"]
        for target in targets:
            account_id = target["account_id"]
            restriction = store.restriction_for(account_id)
            if restriction:
                store.record_job_account_outcome(
                    job["id"],
                    account_id,
                    {
                        "status": "skipped",
                        "pages_fetched": 0,
                        "error_code": "suppressed",
                        "error": f"Suppressed ({restriction}).",
                        "retryable": False,
                    },
                    now_dt,
                )
            else:
                fetch_targets.append({
                    "account_id": account_id,
                    "website_url": target["domain"] or target["root_domain"] or "",
                })

    outcomes = []
    lost_lease = False
    if fetch_targets:
        crawl_cfg = merged_crawl_config(job.get("config"))
        stop_event = threading.Event()
        crawl_kwargs = {
            "observed_at": clock(),
            "config": crawl_cfg,
            "max_workers": max_workers,
            "allow_private_hosts": allow_private_hosts,
        }
        if _crawler_accepts_stop_event(crawler_batch_fn):
            crawl_kwargs["stop_event"] = stop_event
        crawl_error = None
        # Keep the DB connection strictly on the main thread while renewing the lease during HTTP fetches.
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(crawler_batch_fn, fetch_targets, **crawl_kwargs)
            while True:
                try:
                    outcomes = future.result(timeout=interval_seconds)
                    break
                except FutureTimeoutError:
                    if not lost_lease:
                        renew_at = clock()
                        with store.atomic():
                            renewed = store.renew_crawl_job(job["id"], token, renew_at, renew_at + lease_duration)
                        if not renewed:
                            lost_lease = True
                            stop_event.set()
                    continue
                except Exception as error:
                    crawl_error = error
                    break
        if crawl_error is not None:
            if not lost_lease:
                fail_at = clock()
                message = f"Website crawl failed ({type(crawl_error).__name__}). Retry to resume the unfinished batch."
                with store.atomic():
                    if store.owns_crawl_job(job["id"], token, observed_at=fail_at):
                        store.fail_crawl_job(job["id"], token, message, finished_at=fail_at)
            return job["id"]

    if lost_lease:
        return job["id"]

    # Refresh ownership once before persisting outcomes so an expired lease cannot write results.
    persist_start = clock()
    with store.atomic():
        if not store.renew_crawl_job(job["id"], token, persist_start, persist_start + lease_duration):
            return job["id"]

    for outcome in outcomes:
        account_id = outcome["account_id"]
        saved_at = clock()
        try:
            with store.atomic():
                if not store.owns_crawl_job(job["id"], token, observed_at=saved_at):
                    lost_lease = True
                    break
                store.save_account_crawl_outcome(account_id, outcome, saved_at)
                store.record_job_account_outcome(job["id"], account_id, outcome, saved_at)
                if job.get("target_account_id") == account_id:
                    store.audit(
                        job["requested_by"],
                        account_id,
                        "website_crawl",
                        {
                            "job_id": job["id"],
                            "status": outcome["status"],
                            "pages_fetched": outcome.get("pages_fetched") or 0,
                            "signals": len(outcome.get("signals") or ()),
                            "force_recrawl": bool(job.get("force_recrawl")),
                            "error": outcome.get("error") or "",
                        },
                        saved_at,
                    )
        except Exception as exc:
            with store.atomic():
                if not store.owns_crawl_job(job["id"], token, observed_at=saved_at):
                    lost_lease = True
                    break
                store.record_job_account_outcome(
                    job["id"],
                    account_id,
                    {
                        "status": "failed",
                        "pages_fetched": outcome.get("pages_fetched") or 0,
                        "error_code": "persist_error",
                        "error": f"Could not save crawl result ({type(exc).__name__}).",
                        "retryable": True,
                    },
                    saved_at,
                )

    if not lost_lease:
        cursor = targets[-1]["account_id"]
        finished_at = clock()
        with store.atomic():
            if store.owns_crawl_job(job["id"], token, observed_at=finished_at):
                store.recompute_crawl_job_progress(job["id"], cursor=cursor, finished_at=finished_at, lease_token=token)
    return job["id"]


def queue_single_account_crawl(
    store: GrowthStore,
    user,
    account,
    observed,
    *,
    planning=(4, 9),
    force_recrawl=False,
    freshness_days=FRESHNESS_DAYS,
):
    if user["role"] not in STAFF:
        raise GrowthRestricted()
    account_dict = dict(account)
    account_id = account_dict["id"]
    restriction = store.restriction_for(account_id)
    if restriction:
        raise GrowthConflict(f"Website crawl is blocked by suppression ({restriction}).")
    domain = (account_dict.get("domain") or "").strip()
    if not domain:
        raise GrowthInvalid("This account does not have a website URL or domain.")
    if is_crawl_fresh(account_dict.get("website_crawled_at"), observed, freshness_days=freshness_days, force=force_recrawl):
        return {
            "status": "skipped_fresh",
            "message": "This website was already crawled within the last 90 days. Check Force re-crawl to run again.",
        }
    if store.any_active_qualification_job():
        return {
            "status": "busy",
            "message": "A qualification or crawl job is already active. Try again after it finishes.",
        }
    crawl_cfg = merged_crawl_config(store.rules())
    job_id = store.create_qualification_job(
        user["id"],
        "all",
        crawl_cfg,
        observed,
        local_day(user, observed),
        planning,
        job_kind=WEBSITE_CRAWL_KIND,
        force_recrawl=force_recrawl,
        target_account_id=account_id,
    )
    store.save_qualification_targets(job_id, [account_id])
    store.audit(
        user["id"],
        account_id,
        "website_crawl_queued",
        {"job_id": job_id, "force_recrawl": bool(force_recrawl)},
        observed,
    )
    return {"status": "queued", "job_id": job_id}


def run_qualification_batch(store: GrowthStore, scorer, *, clock, limit):
    job = None
    try:
        with store.atomic():
            job = store.active_qualification_job()
            if job is None:
                return None
            live_config = merged_qualification_rules(store.rules())
            if not scoring_is_enabled(live_config):
                store.fail_qualification_batch(
                    job,
                    "Paused because workspace scoring was turned OFF. Turn scoring ON and retry to resume.",
                )
                return job["id"]
            targets = store.qualification_targets(job, limit)
            config = dict(job["config"], scoring_enabled=True)
            observed = datetime.fromisoformat(job["observed_at"])
            day = date.fromisoformat(job["observed_day"])
            planning = (job["planning_start"], job["planning_end"])
            scored = qualified = suppressed = 0
            for account_id in targets:
                if store.restriction_for(account_id):
                    suppressed += 1
                    qual = store.qualification(account_id)
                    if qual is not None and qual["override"] is not None:
                        store.set_qualification_override(account_id, None)
                        qual = store.qualification(account_id)
                    work = store.work_state(account_id)
                    if qual is not None or (
                        work is not None and work["owner_id"] is None and work["stage"] in FIT_STAGES
                        and work["stage"] != "discovered"
                    ):
                        _stage(store, account_id, False, qualification=qual, disqualification_reason="suppressed")
                    continue
                existing = store.qualification(account_id)
                if existing is None or existing["score"] is None:
                    scorer(store.account(account_id, job["observed_day"]), observed=observed, day=day, config=config,
                           planning=planning, update_stage=False)
                    scored += 1
                fit = fit_satisfies(store.qualification(account_id), config)
                _stage(store, account_id, fit, qualification=store.qualification(account_id))
                qualified += int(fit)
            processed = job["processed"] + len(targets)
            done = processed == job["total"]
            cursor = targets[-1] if targets else job["last_account_id"]
            store.finish_qualification_batch(job, status="done" if done else "running", processed=processed,
                                             cursor=cursor, scored=scored, qualified=qualified,
                                             suppressed=suppressed, finished_at=clock() if done else None)
    except Exception as error:
        if job is None:
            raise
        with store.atomic():
            store.fail_qualification_batch(job, f"Qualification failed ({type(error).__name__}). Retry to resume the unfinished batch.")
    return job["id"]


def _check_enrichment_restriction(store: GrowthStore, account_id, person_id):
    reason = store.restriction_for(account_id, person_id)
    if reason:
        action = "Email unlock" if person_id else "Enrichment"
        raise GrowthConflict(f"{action} is blocked by suppression ({reason}).")


def repeatable_search_id(job):
    if job and job["state"] == "done" and job["error"] == APOLLO_EMPTY_SEARCH and not job["charged"]:
        return job["id"]
    return None


def candidate_apollo_id(row):
    native, imported = row["apollo_person_id"], row["imported_id"]
    if row["deleted_at"] or row["shared_id"] or not (native or imported):
        return None
    domain = root_domain(row["account_domain"])
    if not domain or is_platform_domain(domain):
        return None
    if imported and ((native and native != imported) or root_domain(row["imported_domain"]) != domain):
        return None
    return native or imported


def unlock_unavailable(person, provider_id, job, access, apollo, actor_id):
    """Explain the next individual action using the same eligibility and identity as dispatch."""
    if person["blocked"]:
        return person["blocked"]
    if not access["can_enrich"]:
        if not access.get("scoring_enabled", True):
            return "Email unlock is blocked by a manual disqualification override."
        return "Email unlock requires a qualified account."
    if not provider_id and (apollo is not None or person["origin"] != "apollo_offline"):
        return "No verified Apollo match for this contact and company."
    resume = job and job["state"] == "queued" and job["actor_id"] == actor_id and not job["reconciliation_required"]
    if job and not resume:
        if job["reconciliation_required"]:
            return "This unlock needs credit reconciliation."
        if job["state"] == "done":
            return job["error"] or "This unlock was already processed."
        if job["state"] == "blocked":
            return job["error"] or "This unlock is blocked."
        return f"Email unlock - {job['state']}."
    if apollo is not None and not apollo["ready"]:
        return "Apollo needs to be configured for this CRM."
    if apollo is not None and not apollo["paid"]:
        return "Paid Apollo email unlock is disabled."
    if not resume and access["remaining"] is not None and access["remaining"] < 1:
        return f"{credit_amount_text(access['remaining'])} credits remaining. Resets at {access['reset']}."
    return None


def queue_enrichment(store: GrowthStore, account, person_id, user, *, observed, auto=False, manual_request=False,
                     previous_search_id=None):
    account_id = account["id"]
    _check_enrichment_restriction(store, account_id, person_id)
    config = store.rules()
    qualification = store.qualification(account_id)
    if (manual_request and user["role"] == "sdr" and not person_id
            and scoring_is_enabled(config)
            and qualification and qualification["score"] is not None
            and qualification["score"] < config["auto_at"]):
        raise GrowthRestricted("A manager must approve enrichment for this score.")
    if not fit_satisfies(qualification, config):
        raise GrowthConflict(
            "Account is disqualified by a manual override."
            if not scoring_is_enabled(config)
            else "Qualify the account before using enrichment credits."
        )
    provider_id = None
    if person_id:
        person = store.person(account_id, person_id)
        if not person:
            raise GrowthConflict("Choose a contact returned by the enrichment provider.")
        if person["unlocked"]:
            return False
        provider_id = store.candidate_ids(account_id, person_id).get(person_id)
        if person["origin"] != "apollo_offline" and not provider_id:
            raise GrowthConflict("No verified Apollo match for this contact and company.")
    action = "email_unlock" if person_id else "people_search"
    if previous_search_id is not None:
        if person_id or store.empty_search_job_id(account_id) != previous_search_id:
            return False
    elif store.has_credit_job(account_id, action, person_id):
        return False
    day, budget_day = local_day(user, observed).isoformat(), utc_day(observed)
    if user["role"] == "sdr":
        quota = daily_quota_status(store, user, observed)
        if quota["remaining"] < 1:
            remaining = credit_amount_text(quota["remaining"])
            raise GrowthConflict(f"Daily credit quota reached. {remaining} credits remaining. "
                                 f"This request needs 1 available credit to reserve. "
                                 f"Your quota resets at local midnight on {quota['reset']}.")
    if auto and store.auto_usage(budget_day) >= config["daily_auto_budget"]:
        raise GrowthConflict("Daily automatic enrichment budget reached.")
    if provider_id and not person["apollo_person_id"]:
        store.bind_candidate_id(account_id, person_id, provider_id)
    store.reserve_credit_job(dict(account_id=account_id, person_id=person_id, actor_id=user["id"], action=action,
                                  on_day=day, budget_day=budget_day, request_key=uuid4().hex, auto=auto,
                                  observed=observed))
    return True


def request_enrichment(store: GrowthStore, account, person_id, user, *, observed, previous_search_id=None):
    return queue_enrichment(store, account, person_id, user, observed=observed, manual_request=True,
                            previous_search_id=previous_search_id)


def retry_enrichment(store: GrowthStore, user, job_id, observed):
    job = store.credit_job(job_id)
    if not job or job["state"] != "failed":
        raise GrowthConflict("Only a failed job can be retried.")
    if job["reconciliation_required"]:
        raise GrowthConflict("Apollo credit usage requires reconciliation before this job can be retried.")
    _check_enrichment_restriction(store, job["account_id"], job["person_id"])
    store.retry_credit_job(job_id)
    store.audit(user["id"], job["account_id"], "credit_retry", {"job_id": job_id}, observed)


def queue_eligible_auto_searches(store: GrowthStore, *, observed, limit=None):
    """Queue free Apollo people_search jobs for score >= auto_at accounts within daily_auto_budget."""
    config = merged_qualification_rules(store.rules())
    if not scoring_is_enabled(config) or not config.get("auto_enabled"):
        return []
    budget_day = utc_day(observed)
    remaining = max(0, int(config["daily_auto_budget"]) - store.auto_usage(budget_day))
    if limit is not None:
        remaining = min(remaining, max(0, int(limit)))
    if remaining <= 0:
        return []
    actor = store.default_auto_actor()
    if actor is None:
        return []
    queued = []
    for candidate in store.auto_enrichment_candidates(config):
        if len(queued) >= remaining:
            break
        account_id = candidate["account_id"]
        domain = (candidate.get("root_domain") or candidate.get("domain") or "").strip()
        if not root_domain(domain) or is_platform_domain(domain):
            continue
        if store.restriction_for(account_id):
            continue
        if store.has_credit_job(account_id, "people_search", None):
            continue
        account = store.account(account_id, observed.date().isoformat())
        if account is None:
            continue
        if queue_enrichment(store, account, None, actor, observed=observed, auto=True):
            store.audit(
                actor["id"],
                account_id,
                "enrichment_auto_queued",
                {"score": candidate["score"], "action": "people_search", "auto_at": config["auto_at"]},
                observed,
            )
            queued.append(account_id)
    return queued


def approve_enrichment_batch(store: GrowthStore, user, account_ids, *, observed):
    """Approve one or more mid-score/override accounts for a free Apollo contact search."""
    if user["role"] not in STAFF:
        raise GrowthRestricted()
    unique_ids = []
    for raw in account_ids:
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            continue
        if parsed > 0 and parsed not in unique_ids:
            unique_ids.append(parsed)
    if not unique_ids:
        raise GrowthInvalid("Select at least one account to approve for contact search.")
    config = merged_qualification_rules(store.rules())
    approved = []
    skipped = []
    day = local_day(user, observed).isoformat()
    for account_id in unique_ids:
        account = store.account(account_id, day)
        if account is None:
            skipped.append((account_id, "Account not found."))
            continue
        if store.restriction_for(account_id):
            skipped.append((account_id, "Blocked by suppression."))
            continue
        domain = (account.get("root_domain") or account.get("domain") or "").strip()
        if not root_domain(domain) or is_platform_domain(domain):
            skipped.append((account_id, "Needs a verified company domain."))
            continue
        qualification = store.qualification(account_id)
        if not fit_satisfies(qualification, config):
            skipped.append((
                account_id,
                "Account is disqualified by a manual override."
                if not scoring_is_enabled(config)
                else "Account is not qualified.",
            ))
            continue
        if store.has_credit_job(account_id, "people_search", None):
            skipped.append((account_id, "Search already queued or completed."))
            continue
        if queue_enrichment(store, account, None, user, observed=observed, auto=False, manual_request=False):
            store.audit(
                user["id"],
                account_id,
                "enrichment_approved",
                {"score": qualification["score"] if qualification is not None else None,
                 "action": "people_search",
                 "override": qualification["override"] if qualification is not None else None},
                observed,
            )
            approved.append(account_id)
        else:
            skipped.append((account_id, "Search already queued or completed."))
    return {"approved": approved, "skipped": skipped}


def select_credit_job(store: GrowthStore, observed, *, live=False, job_id=None):
    config = store.rules()
    for row in store.claimable_credit_jobs(observed, job_id=job_id):
        job = dict(row)
        # Let the worker's account and contact checks retire archived jobs without reserving another credit.
        if job["target_archived"]:
            return job
        if not live and job["person_id"] and (job["apollo_person_id"] or job["person_origin"] != "apollo_offline"):
            continue
        actor_day = local_day(job, observed).isoformat()
        is_free_auto_search = bool(job["auto"]) and job["action"] == "people_search" and job["person_id"] is None
        if job["role"] == "sdr" and not is_free_auto_search:
            # A job from yesterday has no reservation in today's budget.
            reserved_job_id = job["id"] if actor_day == job["on_day"] else None
            used = store.credit_usage(job["actor_id"], actor_day, reserved_job_id=reserved_job_id)
            if used + 1 > job["daily_unlock_quota"]:
                continue
            job["on_day"] = actor_day
        if job["attempts"] == 0:
            budget_day = utc_day(observed)
            if (job["auto"] and budget_day != job["budget_day"]
                    and store.auto_usage(budget_day) >= config["daily_auto_budget"]):
                continue
            job.update(on_day=actor_day, budget_day=budget_day)
        return job
    return None


def enrich_next(store: GrowthStore, provider: EnrichmentProvider, *, clock, job_id=None):
    live = getattr(provider, "requires_confirmation", False) is True
    with store.atomic():
        observed = clock()
        job = select_credit_job(store, observed, live=live, job_id=job_id)
        if not job:
            return None
        job_id, account_id, person_id = job["id"], job["account_id"], job["person_id"]
        account = store.account(account_id, observed.date().isoformat())
        actor = {"id": job["actor_id"], "role": job["role"]}
        lost_access = account is None or not job["active"] or job["role"] == "ae" or (
            job["role"] == "sdr" and store.account_relation(account, actor, observed) not in {"Owned", "Coverage"}
        )
        if lost_access:
            store.hold_credit_job(job_id, "The requester is no longer authorized to enrich this account.")
            return job_id
        restriction = store.restriction_for(account_id, person_id)
        if restriction:
            store.hold_credit_job(job_id, f"Suppression blocked provider delivery ({restriction}).")
            return job_id
        config = merged_qualification_rules(store.rules())
        if job["auto"] and not scoring_is_enabled(config):
            store.hold_credit_job(
                job_id,
                "Automatic score-triggered enrichment is paused while workspace scoring is OFF.",
            )
            return job_id
        qualification = store.qualification(account_id)
        if not fit_satisfies(qualification, config, suppressed=False):
            store.hold_credit_job(
                job_id,
                "Account is disqualified by a manual override."
                if not scoring_is_enabled(config)
                else "Account is no longer qualified for enrichment.",
            )
            return job_id
        titles = config["persona_titles"]
        organization_type = _persona_type(job["organization_type"])
        persona = organization_type if organization_type in titles else "other"
        job["title"] = titles[persona]
        if live and not person_id:
            read_personas = getattr(store, "active_personas", None)
            personas = read_personas() if callable(read_personas) else ()
            if personas:
                from crm_core.personas import persona_search_filters

                payload = persona_search_filters(personas, job["organization_type"])
                if payload["person_titles"]:
                    job["titles"] = tuple(payload["person_titles"])
                if payload["person_seniorities"]:
                    job["seniorities"] = tuple(payload["person_seniorities"])
                if payload["person_departments"]:
                    job["departments"] = tuple(payload["person_departments"])
                if payload["persona_ids"]:
                    job["persona_ids"] = list(payload["persona_ids"])
            else:
                combined_titles, _p1_titles, _p2_titles = ordered_persona_titles(config, persona)
                if combined_titles:
                    job["titles"] = combined_titles
                elif persona in APOLLO_PERSONA_TITLES and job["title"] == DEFAULT_RULES["persona_titles"][persona]:
                    job["titles"] = APOLLO_PERSONA_TITLES[persona]
        job["domain"] = account["root_domain"] or account["domain"]
        if live and (not root_domain(job["domain"]) or is_platform_domain(job["domain"])):
            store.hold_credit_job(job_id, "Apollo requires a verified organization domain.")
            return job_id
        if person_id:
            person = store.person(account_id, person_id)
            if person is None or person["unlocked"]:
                store.hold_credit_job(job_id, "The contact is no longer available for an email unlock.")
                return job_id
            if live:
                job["apollo_person_id"] = store.candidate_ids(account_id, person_id).get(person_id)
                if not job["apollo_person_id"]:
                    store.hold_credit_job(job_id, "Email unlock requires a saved Apollo person ID for this company.")
                    return job_id
        token = uuid4().hex
        store.claim_credit_job(job, token, observed + timedelta(minutes=2), may_spend=live and bool(person_id))

    try:
        result = provider(job, idempotency_key=job["request_key"])
        if live:
            credits = parse_credits(result.get("credits"))
            if credits < 0 or (not person_id and credits):
                raise GrowthInvalid("The Apollo credit confirmation is invalid.")
            with store.atomic():
                if not store.owns_credit_job(job_id, token):
                    return job_id
                if credits:
                    store.charge_credit(job, clock(), credits, confirmed=True)
        with store.atomic():
            if not store.owns_credit_job(job_id, token):
                return job_id
            if not live and job["action"] == "email_unlock":
                store.charge_credit(job, clock())
            restriction = store.restriction_for(account_id, person_id, candidate_email=result.get("email"))
            if restriction:
                store.hold_credit_job(job_id, f"Suppression blocked publishing the enrichment result ({restriction}).",
                                      release=True)
                return job_id
            if person_id:
                if live and store.candidate_ids(account_id, person_id).get(person_id) != job["apollo_person_id"]:
                    store.hold_credit_job(job_id, "The contact's Apollo identity changed during unlock.", release=True)
                    return job_id
                note = _save_unlock(store, account_id, person_id, result, live=live)
            else:
                note = _save_search(store, account_id, result, live=live, config=config, org_type=organization_type)
            store.complete_credit_job(job_id, note)
    except Exception as error:
        with store.atomic():
            if not live:
                message = "Provider result pending reconciliation"
            else:
                message = "Apollo credit usage or result needs reconciliation" if person_id else "Apollo search failed"
            store.fail_credit_job(job_id, token, f"{message} ({type(error).__name__}).")
    return job_id


def _record_organization_industry(store, account_id, result):
    if not isinstance(result, dict):
        return
    industry = result.get("organization_industry")
    if isinstance(industry, str) and industry.strip() and hasattr(store, "save_apollo_industry"):
        store.save_apollo_industry(account_id, industry.strip())


def _save_unlock(store, account_id, person_id, result, *, live):
    _record_organization_industry(store, account_id, result)
    verified = not live or result.get("email_verified") is True
    if live and (not verified or not result.get("email")):
        return "Apollo returned no verified company email."
    name = None
    supplied = result.get("name")
    if live and isinstance(supplied, str) and len(supplied.split()) > 1 and "*" not in supplied:
        person = store.person(account_id, person_id)
        incomplete = "*" in person["name"] or len(person["name"].split()) < 2
        if incomplete and person["origin"] in {"apollo", "apollo_cvent"} and not store.name_was_edited(person_id):
            name = supplied
    store.save_unlocked_email(person_id, result["email"], verified=verified, name=name)


def _save_search(store, account_id, result, *, live, config=None, org_type="other"):
    # A page from Apollo, or a single candidate from an existing provider adapter.
    _record_organization_industry(store, account_id, result)
    candidates = result.get("candidates")
    if candidates is None:
        candidates = [result] if not live or result.get("apollo_person_id") else []
    if not candidates:
        return APOLLO_EMPTY_SEARCH
    matched = False
    for candidate in candidates:
        provider_id = candidate.get("apollo_person_id") if live else None
        if live and not provider_id:
            continue
        name, title = candidate["name"], candidate["title"]
        if not isinstance(name, str) or not name.strip() or not isinstance(title, str):
            raise GrowthInvalid("The enrichment provider returned an invalid contact.")
        persona = classify_candidate_persona(title, config, org_type) if config is not None else "P1"
        if store.save_enriched_contact(account_id, name, title, apollo_person_id=provider_id, persona=persona):
            matched = True
    if not matched:
        return "Apollo returned candidates, but none could be safely linked to this account."
    work = store.work_state(account_id)
    if work is None or work["stage"] in {"discovered", "qualified"}:
        store.apply_stage(account_id, "enriched", work["revision"] if work is not None else None)


def change_daily_quota(store: GrowthStore, admin, user_id, quota, observed):
    require_admin(admin)
    if quota is None or not 0 <= quota <= 100_000:
        raise GrowthInvalid("Enter a whole number from 0 to 100000.")
    previous = store.replace_daily_quota(user_id, quota)
    if previous is None:
        raise GrowthMissing()
    store.audit(admin["id"], None, "sdr_quota_updated", {"user_id": user_id, "previous": previous, "quota": quota}, observed)


def change_qualification_rules(
    store: GrowthStore,
    user,
    terms_text,
    domains_text,
    budget_text,
    enabled,
    observed,
    *,
    weights_input=None,
    qualified_at_input=None,
    persona_tiers_input=None,
    planning=(4, 9),
):
    require_admin(user)
    terms = [term.strip() for term in terms_text.split(",") if term.strip()]
    if not terms or len(terms) > 100 or any(len(term) > 70 for term in terms):
        raise GrowthInvalid("Enter the conference terms, separated by commas.")
    try:
        domains = {}
        for line in domains_text.splitlines():
            if line.strip():
                domain, value = (part.strip() for part in line.split("=", 1))
                if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", domain) or not value:
                    raise ValueError
                domains[domain] = value
        budget = int(budget_text)
        if not 0 <= budget <= 100_000:
            raise ValueError
    except ValueError:
        raise GrowthInvalid("Enter valid platform domains and a nonnegative budget.") from None
    previous = merged_qualification_rules(store.rules())
    if weights_input is not None or qualified_at_input is not None:
        raw_weights = weights_input if weights_input is not None else previous["scoring_weights"]
        raw_qualified_at = qualified_at_input if qualified_at_input is not None else previous["qualified_at"]
        try:
            scoring_weights, qualified_at = validate_scoring_weights(raw_weights, raw_qualified_at)
        except ValueError as error:
            raise GrowthInvalid(str(error)) from None
    else:
        scoring_weights = dict(previous["scoring_weights"])
        qualified_at = int(previous["qualified_at"])

    scoring_changed = (
        scoring_weights != previous["scoring_weights"]
        or qualified_at != previous["qualified_at"]
        or terms != previous["conference_terms"]
        or domains != previous["platform_domains"]
    )
    rules_version = int(previous.get("rules_version", 1)) + (1 if scoring_changed else 0)
    updated = dict(
        conference_terms=terms,
        platform_domains=domains,
        scoring_weights=scoring_weights,
        qualified_at=qualified_at,
        daily_auto_budget=budget,
        auto_enabled=enabled,
    )
    if isinstance(persona_tiers_input, dict) and persona_tiers_input:
        persona_tiers = merged_persona_tiers(previous.get("persona_tiers"))
        for org in persona_tiers:
            if org not in persona_tiers_input:
                continue
            for tier in ("P1", "P2"):
                raw_text = persona_tiers_input[org].get(tier)
                if raw_text is None:
                    continue
                entries = [item.strip() for item in str(raw_text).split(",") if item.strip()]
                if len(entries) > 50 or any(len(item) > 80 for item in entries):
                    raise GrowthInvalid(f"Enter valid {org.title()} {tier} titles (max 50 entries, 80 chars each).")
                persona_tiers[org][tier] = list(dict.fromkeys(entries))
        updated["persona_tiers"] = persona_tiers
    before = {key: previous[key] for key in updated}
    config = dict(previous, **updated, rules_version=rules_version)
    store.save_rules(config)
    store.audit(user["id"], None, "qualification_settings", {"budget": budget, "enabled": enabled,
                                                               "before": before, "after": updated}, observed)
    if scoring_changed and scoring_is_enabled(config):
        store.recalculate_all_scored(config, observed, planning=planning)


def toggle_scoring(store: GrowthStore, user, enabled, observed):
    """Toggle workspace-wide fit scoring ON or OFF without mutating existing scores or overrides."""
    require_admin(user)
    previous = merged_qualification_rules(store.rules())
    next_state = bool(enabled)
    config = dict(previous, scoring_enabled=next_state)
    store.save_rules(config)
    store.audit(
        user["id"],
        None,
        "qualification_settings",
        {
            "budget": config["daily_auto_budget"],
            "enabled": config["auto_enabled"],
            "before": {"scoring_enabled": previous["scoring_enabled"]},
            "after": {"scoring_enabled": next_state},
        },
        observed,
    )
    return next_state


def add_suppression_rules(store: GrowthStore, user, entries, *, source, clock):
    refresh_accounts = False
    for input_kind, input_value, input_reason, input_note in entries:
        kind = (input_kind or "").strip().lower()
        value = (input_value or "").strip()
        value = normalize_domain_rule(value) if kind == "domain" else value.lower().rstrip(".")
        reason = (input_reason or "").strip().lower()
        note = (input_note or "").strip()
        valid = kind == "domain" and bool(value)
        valid |= kind == "email" and bool(EMAIL.fullmatch(value))
        valid |= kind == "account" and value.isdecimal() and len(value) < 18 and store.account_exists(int(value))
        if not valid or len(value) > 254:
            raise GrowthInvalid("Provide a valid domain, email address, or account ID.")
        if reason not in REASON_CODES:
            raise GrowthInvalid("Choose a suppression reason from the list or use a listed reason code in the CSV.")
        if len(note) > 180:
            raise GrowthInvalid("Use no more than 180 characters for a suppression note.")
        account_id = int(value) if kind == "account" else None
        if account_id is not None:
            value = str(account_id)
        observed = clock()
        rule_id = store.save_rule(kind, value, reason, user["id"], observed, source=source, reason_note=note)
        if rule_id is not None:
            refresh_accounts |= kind in {"domain", "account"}
    if refresh_accounts:
        store.refresh_suppressed_accounts()


def remove_suppression_rule(store: GrowthStore, user, rule_id, observed):
    rule = store.remove_rule(rule_id, observed)
    if rule is not None:
        if rule["kind"] in {"domain", "account"}:
            store.refresh_suppressed_accounts()
        store.audit(user["id"], None, "suppression_remove", {"rule_id": rule_id, **dict(rule)}, observed)


def audited_source_report(store: GrowthStore, user, observed):
    rows = store.source_funnel()
    store.audit(user["id"], None, "source_report_export", {"scope": "all", "rows": len(rows)}, observed)
    return rows
