"""Ordered deterministic organization-type classifier, config policy, and backfill planner."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Protocol

from crm_core.account_profile import ORGANIZATION_TYPES, organization_type_or_unknown
from organization_identity import matches_domain, normalized_words, organization_host, root_domain


TYPE_CONFIDENCE_LEVELS = ("high", "medium", "low", "unknown")
TYPE_REVIEW_STATUSES = ("none", "pending", "confirmed")

DEFAULT_CLASSIFICATION_CONFIG = {
    "agency_domains": [],
    "organizer_domains": [],
    "association_keywords": [
        "Association", "Society", "Institute", "Council", "Federation", "Chamber",
        "League", "Alliance", "Coalition", "Academy", "College of", "Union",
        "Guild", "Foundation", "Board of",
    ],
    "agency_keywords": [
        "Events", "Meetings", "Productions", "Experiential", "DMC",
        "Destination Management", "Incentives", "Agency", "Event Management", "Conferences",
    ],
    "organizer_keywords": [
        "Expo", "Exhibitions", "Trade Show", "Fairs", "Media Group",
    ],
    "industry_rules": {
        "nonprofit organization management": "Association",
        "non-profit organization management": "Association",
        "civic & social organization": "Association",
        "civic and social organization": "Association",
        "membership organization": "Association",
        "events services": "Agency",
    },
}

RULE_LABELS = {
    "manual": "Manual Admin edit",
    "domain_list:agency": "Known agency domain list",
    "domain_list:organizer": "Known organizer domain list",
    "tld:university": "University domain (.edu / .ac.*)",
    "tld:government": "Government domain (.gov / .mil)",
    "keyword:association": "Association name keyword",
    "keyword:agency": "Agency keyword",
    "keyword:organizer": "Organizer keyword",
    "org_tld:association": ".org domain fallback",
    "industry:tie_breaker": "Apollo organization industry",
    "fallback:corporate": "Default corporate fallback",
}


class ClassificationStore(Protocol):
    def actor(self, actor_id: int): ...
    def config(self) -> dict: ...
    def save_config(self, config: dict) -> None: ...
    def accounts(self) -> list[dict]: ...
    def signals(self, account_id=None) -> dict: ...
    def apply_classifications(self, updates: list[dict], actor_id: int, observed, summary: dict) -> None: ...
    def confirm_classification(self, account_id: int, actor_id: int, observed) -> dict | None: ...


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _clean_terms(values, *, limit=200):
    if isinstance(values, str):
        items = [part.strip() for part in values.replace("\n", ",").split(",")]
    elif isinstance(values, (list, tuple)):
        items = [_text(item) for item in values]
    else:
        raise ValueError("Provide a valid list of keywords.")
    cleaned = []
    seen = set()
    for item in items:
        if not item:
            continue
        key = normalized_words(item)
        if not key or len(item) > 80:
            raise ValueError("Keep each classification keyword under 80 alphanumeric characters.")
        if key not in seen:
            cleaned.append(item)
            seen.add(key)
    if len(cleaned) > limit:
        raise ValueError(f"Keep each classification keyword list under {limit} entries.")
    return cleaned


def _clean_domains(values, *, limit=500):
    if isinstance(values, str):
        items = [part.strip() for part in values.replace(",", "\n").splitlines()]
    elif isinstance(values, (list, tuple)):
        items = [_text(item) for item in values]
    else:
        raise ValueError("Provide a valid list of domains.")
    cleaned = []
    seen = set()
    for item in items:
        if not item:
            continue
        host = organization_host(item)
        if not host or not root_domain(host):
            raise ValueError(f"Invalid organization domain in classification list: {item}")
        if host not in seen:
            cleaned.append(host)
            seen.add(host)
    if len(cleaned) > limit:
        raise ValueError(f"Keep each classification domain list under {limit} entries.")
    return cleaned


def _clean_industry_rules(mapping):
    if mapping is None:
        return dict(DEFAULT_CLASSIFICATION_CONFIG["industry_rules"])
    if isinstance(mapping, str):
        parsed = {}
        for line in mapping.splitlines():
            if not line.strip():
                continue
            if "=" not in line:
                raise ValueError("Enter industry rules as industry=Type, one per line.")
            key, target = (part.strip() for part in line.split("=", 1))
            parsed[key] = target
        mapping = parsed
    if not isinstance(mapping, dict):
        raise ValueError("Provide valid Apollo industry rules.")
    cleaned = {}
    valid_targets = set(ORGANIZATION_TYPES) - {"Unknown"}
    for key, target in mapping.items():
        norm_key = _text(key).casefold()
        norm_target = organization_type_or_unknown(target)
        if not norm_key or len(norm_key) > 120 or norm_target not in valid_targets:
            raise ValueError(f"Invalid Apollo industry rule: {key!r} -> {target!r}")
        cleaned[norm_key] = norm_target
    if len(cleaned) > 200:
        raise ValueError("Keep Apollo industry rules under 200 entries.")
    return cleaned


def normalized_config(raw=None):
    """Merge persisted classification settings with defaults cleanly."""
    source = raw if isinstance(raw, dict) else {}
    return {
        "agency_domains": list(source.get("agency_domains", DEFAULT_CLASSIFICATION_CONFIG["agency_domains"])),
        "organizer_domains": list(source.get("organizer_domains", DEFAULT_CLASSIFICATION_CONFIG["organizer_domains"])),
        "association_keywords": list(source.get("association_keywords", DEFAULT_CLASSIFICATION_CONFIG["association_keywords"])),
        "agency_keywords": list(source.get("agency_keywords", DEFAULT_CLASSIFICATION_CONFIG["agency_keywords"])),
        "organizer_keywords": list(source.get("organizer_keywords", DEFAULT_CLASSIFICATION_CONFIG["organizer_keywords"])),
        "industry_rules": dict(source.get("industry_rules", DEFAULT_CLASSIFICATION_CONFIG["industry_rules"])),
    }


def validate_config(*, agency_domains="", organizer_domains="", association_keywords=None,
                    agency_keywords=None, organizer_keywords=None, industry_rules=None):
    """Validate Admin-submitted classification lists and preserve required defaults."""
    return {
        "agency_domains": _clean_domains(agency_domains),
        "organizer_domains": _clean_domains(organizer_domains),
        "association_keywords": _clean_terms(
            DEFAULT_CLASSIFICATION_CONFIG["association_keywords"] if association_keywords is None else association_keywords
        ),
        "agency_keywords": _clean_terms(
            DEFAULT_CLASSIFICATION_CONFIG["agency_keywords"] if agency_keywords is None else agency_keywords
        ),
        "organizer_keywords": _clean_terms(
            DEFAULT_CLASSIFICATION_CONFIG["organizer_keywords"] if organizer_keywords is None else organizer_keywords
        ),
        "industry_rules": _clean_industry_rules(industry_rules),
    }


def _match_keywords(texts, keywords):
    padded_texts = [f" {normalized_words(text)} " for text in texts if normalized_words(text)]
    if not padded_texts:
        return None
    for keyword in keywords:
        token = normalized_words(keyword)
        if token and any(f" {token} " in hay for hay in padded_texts):
            return keyword
    return None


def _tld_type(domain):
    root = root_domain(domain)
    if not root or "." not in root:
        return None
    suffix_labels = root.split(".", 1)[1].split(".")
    if "gov" in suffix_labels or "mil" in suffix_labels:
        return "Government", "tld:government"
    if suffix_labels[0] == "edu" or "edu" in suffix_labels or (len(suffix_labels) >= 2 and suffix_labels[-2] == "ac"):
        return "University", "tld:university"
    if "org" in suffix_labels:
        return "Association", "org_tld:association"
    return None


def _result(org_type, rule, confidence, reason, *, review=False, industry_used=""):
    return {
        "organization_type": org_type,
        "type_rule": rule,
        "type_confidence": confidence,
        "type_review_status": "pending" if (confidence == "low" or review) else "confirmed",
        "reason": reason,
        "apollo_industry": industry_used,
    }


def classify_account(account, signals=None, config=None):
    """Classify one account using the ordered 8-rule deterministic R1-07 rules."""
    cfg = normalized_config(config)
    sig = signals if isinstance(signals, dict) else {}
    existing_rule = _text(account.get("type_rule"))
    existing_type = organization_type_or_unknown(account.get("organization_type"))
    apollo_industry = _text(account.get("apollo_industry") or sig.get("apollo_industry"))
    industry_key = apollo_industry.casefold()
    industry_target = cfg["industry_rules"].get(industry_key, "")

    # Rule 1: Manual Admin override never overwritten.
    if existing_rule == "manual":
        return _result(existing_type, "manual", "high", "Manual Admin override preserved.", industry_used=apollo_industry)

    # Rule 2: Admin-editable agency and organizer domain lists.
    domain = _text(account.get("domain"))
    host = organization_host(domain)
    if host:
        for listed in cfg["agency_domains"]:
            if matches_domain(host, listed):
                return _result("Agency", "domain_list:agency", "high", f"Matched agency domain {listed}.",
                               industry_used=apollo_industry)
        for listed in cfg["organizer_domains"]:
            if matches_domain(host, listed):
                return _result("Organizer", "domain_list:organizer", "high", f"Matched organizer domain {listed}.",
                               industry_used=apollo_industry)

    # Rule 3: Education and government TLDs.
    tld_match = _tld_type(domain)
    if tld_match and tld_match[1] in {"tld:university", "tld:government"}:
        return _result(tld_match[0], tld_match[1], "high", f"Matched domain TLD rule for {domain}.",
                       industry_used=apollo_industry)

    # Rule 4: Association keywords on organization name.
    name = _text(account.get("name"))
    assoc_hit = _match_keywords((name,), cfg["association_keywords"])
    if assoc_hit:
        return _result("Association", "keyword:association", "high", f"Name matched association keyword '{assoc_hit}'.",
                       industry_used=apollo_industry)

    # Rules 5 & 6: Agency and organizer keywords on name or website titles.
    title_texts = tuple(dict.fromkeys([name, *[_text(title) for title in (sig.get("website_titles") or ()) if _text(title)]]))
    agency_hit = _match_keywords(title_texts, cfg["agency_keywords"])
    organizer_terms = list(cfg["organizer_keywords"])
    has_event_listings = bool(sig.get("has_event_listings"))
    if not has_event_listings:
        organizer_terms = [term for term in organizer_terms if normalized_words(term) != "media group"]
    organizer_hit = _match_keywords(title_texts, organizer_terms)

    if agency_hit and organizer_hit and industry_target in {"Agency", "Organizer"}:
        return _result(industry_target, "industry:tie_breaker", "medium",
                       f"Apollo industry '{apollo_industry}' broke tie between '{agency_hit}' and '{organizer_hit}'.",
                       industry_used=apollo_industry)
    if agency_hit:
        return _result("Agency", "keyword:agency", "medium", f"Matched agency keyword '{agency_hit}'.",
                       industry_used=apollo_industry)
    if organizer_hit:
        return _result("Organizer", "keyword:organizer", "medium", f"Matched organizer keyword '{organizer_hit}'.",
                       industry_used=apollo_industry)

    # Rule 7: .org domain fallback without keyword match (low confidence -> review).
    if tld_match and tld_match[1] == "org_tld:association":
        return _result("Association", "org_tld:association", "low",
                       f"Matched .org domain fallback for {domain} without keyword evidence.",
                       review=True, industry_used=apollo_industry)

    # Rule 8: Apollo industry tie-breaker or Corporate fallback.
    if industry_target:
        return _result(industry_target, "industry:tie_breaker", "medium",
                       f"Matched Apollo industry '{apollo_industry}'.", industry_used=apollo_industry)
    if apollo_industry:
        return _result("Corporate", "fallback:corporate", "low",
                       f"Defaulted to Corporate because Apollo industry '{apollo_industry}' did not match a rule.",
                       industry_used=apollo_industry)
    return _result("Corporate", "fallback:corporate", "low",
                   "Defaulted to Corporate with no keyword, TLD, or Apollo industry evidence.",
                   review=True, industry_used="")


def plan_classification_backfill(accounts, signals_by_id, config):
    """Compute a dry-run backfill plan and type summary without mutating rows."""
    cfg = normalized_config(config)
    counts = Counter()
    changes = []
    skipped_manual = 0
    preserved_source = 0
    pending_review = 0

    for account in accounts:
        account_id = account["id"]
        existing_rule = _text(account.get("type_rule"))
        existing_type = organization_type_or_unknown(account.get("organization_type"))
        existing_conf = _text(account.get("type_confidence")) or "unknown"
        existing_review = _text(account.get("type_review_status")) or "none"

        if existing_rule == "manual":
            skipped_manual += 1
            counts[existing_type] += 1
            continue
        if existing_rule.startswith("source:") and existing_type != "Unknown":
            preserved_source += 1
            counts[existing_type] += 1
            continue

        decision = classify_account(account, signals_by_id.get(account_id), cfg)
        if (existing_review == "confirmed" and decision["organization_type"] == existing_type
                and decision["type_rule"] == existing_rule):
            decision = dict(decision, type_review_status="confirmed")
        counts[decision["organization_type"]] += 1
        if decision["type_review_status"] == "pending":
            pending_review += 1
        if (existing_type != decision["organization_type"] or existing_rule != decision["type_rule"]
                or existing_conf != decision["type_confidence"] or existing_review != decision["type_review_status"]):
            changes.append({
                "account_id": account_id,
                "name": account.get("name", ""),
                "domain": account.get("domain", ""),
                "before_type": existing_type,
                "organization_type": decision["organization_type"],
                "type_rule": decision["type_rule"],
                "type_confidence": decision["type_confidence"],
                "type_review_status": decision["type_review_status"],
                "reason": decision["reason"],
            })

    summary = {
        "total": len(accounts),
        "updated": len(changes),
        "skipped_manual": skipped_manual,
        "preserved_source": preserved_source,
        "pending_review": pending_review,
        "counts": dict(sorted(counts.items())),
    }
    digest_payload = {"summary": summary, "changes": [(item["account_id"], item["organization_type"], item["type_rule"]) for item in changes]}
    fingerprint = hashlib.sha256(json.dumps(digest_payload, sort_keys=True).encode("utf-8")).hexdigest()
    return {"summary": summary, "changes": changes, "fingerprint": fingerprint}


def apply_classification_backfill(store: ClassificationStore, *, expected=None, actor_id, observed):
    """Apply a planned backfill safely under the caller's writer transaction."""
    actor = store.actor(actor_id)
    if not actor or not actor["active"] or actor["role"] != "admin":
        raise PermissionError("Classification operations require an active Admin.")
    plan = plan_classification_backfill(store.accounts(), store.signals(), store.config())
    if expected is not None and plan["fingerprint"] != expected:
        raise ValueError("Account data or classification rules changed since preview. Run preview again.")
    store.apply_classifications(plan["changes"], actor_id, observed, plan["summary"])
    return plan


def rule_label(type_rule):
    rule = _text(type_rule)
    if rule.startswith("source:"):
        return f"Explicit source value ({rule.removeprefix('source:')})"
    return RULE_LABELS.get(rule, "Unclassified")

