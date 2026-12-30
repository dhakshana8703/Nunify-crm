"""Pure Section 4.4 account fit scoring rules with isolated platform scoring."""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import date

from crm_core.calendar_dates import offset_months, verified_event_date


DEFAULT_QUALIFIED_AT = 40
WEIGHT_BOUNDS = (0, 500)
QUALIFIED_THRESHOLD_BOUNDS = (0, 500)

DEFAULT_SCORING_WEIGHTS: dict[str, int] = {
    "platform_cvent_confirmed": 30,
    "platform_paid_detected": 15,
    "runs_conference": 20,
    "next_event_planning": 20,
    "next_event_followup": 5,
    "events_per_year_5_plus": 10,
    "members_10000_plus": 15,
    "members_1000_to_9999": 8,
    "agency_multiplier": 10,
    "multi_source": 10,
}

WEIGHT_LABELS: tuple[tuple[str, str], ...] = (
    ("platform_cvent_confirmed", "Platform = Cvent confirmed"),
    ("platform_paid_detected", "Platform = other paid platform detected"),
    ("runs_conference", "Runs an annual conference or expo"),
    ("next_event_planning", "Next event 4-9 months out"),
    ("next_event_followup", "Next event 1-3 months out"),
    ("events_per_year_5_plus", "Events per year 5+"),
    ("members_10000_plus", "Association members 10,000+"),
    ("members_1000_to_9999", "Association members 1,000-9,999"),
    ("agency_multiplier", "Agency (multiplier account)"),
    ("multi_source", "In 2+ sources"),
)

PLATFORM_SIGNAL_PREFIX = "Registration platform - "


@dataclass(frozen=True)
class FitEvidence:
    """Provider-neutral inputs consumed by the Account fit scoring engine."""

    platform: str = "unknown"
    platform_confidence: str = "unknown"
    platform_detail: str | None = None
    platform_url: str | None = None
    runs_conference: bool = False
    conference_declined: bool = False
    conference_label: str | None = None
    conference_url: str | None = None
    next_event_date: str | None = None
    events_per_year: int | None = None
    organization_type: str = "Unknown"
    members: int | None = None
    members_url: str | None = None
    has_directory_evidence: bool = False
    has_crawl_member_signal: bool = False
    source_count: int = 0
    suppressed: bool = False


def merged_scoring_weights(raw_weights=None) -> dict[str, int]:
    """Return a full copy of scoring weights using Section 4.4 defaults for omitted keys."""
    weights = dict(DEFAULT_SCORING_WEIGHTS)
    if isinstance(raw_weights, dict):
        for key in DEFAULT_SCORING_WEIGHTS:
            val = raw_weights.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                weights[key] = val
    return weights


def validate_scoring_weights(raw_weights, qualified_at) -> tuple[dict[str, int], int]:
    """Validate Admin-edited scoring weights and threshold before persisting."""
    if not isinstance(raw_weights, dict):
        raise ValueError("Provide valid whole numbers for all scoring weights.")
    validated: dict[str, int] = {}
    low, high = WEIGHT_BOUNDS
    for key, label in WEIGHT_LABELS:
        if key not in raw_weights:
            raise ValueError(f"Required scoring weight is missing: {label}.")
        raw_val = raw_weights[key]
        if isinstance(raw_val, bool):
            raise ValueError(f"Scoring weight must be a whole number: {label}.")
        try:
            parsed = int(raw_val)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Scoring weight must be a whole number: {label}.") from exc
        if str(raw_val).strip() != str(parsed) and not isinstance(raw_val, int):
            raise ValueError(f"Scoring weight must be a whole number: {label}.")
        if not low <= parsed <= high:
            raise ValueError(f"Scoring weight for {label} must be between {low} and {high}.")
        validated[key] = parsed

    if isinstance(qualified_at, bool):
        raise ValueError("Qualified threshold must be a whole number.")
    try:
        threshold = int(qualified_at)
    except (TypeError, ValueError) as exc:
        raise ValueError("Qualified threshold must be a whole number.") from exc
    if not isinstance(qualified_at, int) and str(qualified_at).strip() != str(threshold):
        raise ValueError("Qualified threshold must be a whole number.")
    t_low, t_high = QUALIFIED_THRESHOLD_BOUNDS
    if not t_low <= threshold <= t_high:
        raise ValueError(f"Qualified threshold must be between {t_low} and {t_high}.")
    return validated, threshold


def _platform_display_name(platform: str, platform_detail: str | None) -> str:
    detail = (platform_detail or "").strip()
    if platform == "cvent":
        return "Cvent"
    if platform == "other_detected":
        return detail or "Other paid platform"
    if platform == "none":
        return "None"
    return "Unknown"


def is_unrecognized_platform(
    platform: str | None,
    platform_detail: str | None,
    platform_domains: dict[str, str] | None = None,
) -> bool:
    """Return True when platform is other_detected and its vendor is not in platform_domains."""
    kind = (platform or "unknown").strip().casefold()
    if kind != "other_detected":
        return False
    detail = (platform_detail or "").strip()
    if not detail:
        return True
    parts = [part.strip().casefold() for part in detail.split(",") if part.strip()]
    if not parts:
        return True
    if platform_domains is None:
        # When callers omit the configured allowlist, treat bare domain names as unrecognized.
        return any(bool(re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", part)) for part in parts)
    known_labels = {
        str(label).strip().casefold()
        for label in platform_domains.values()
        if str(label).strip()
    }
    return any(part not in known_labels for part in parts)


def score_platform_signal(
    platform: str,
    platform_confidence: str,
    platform_detail: str | None,
    weights: dict[str, int],
    *,
    evidence_url: str | None = None,
    platform_domains: dict[str, str] | None = None,
) -> dict:
    """Isolated platform evaluator keeping platform identity separate from confidence.

    Future per-platform rules (such as separate weights for Swoogo or Bizzabo)
    can be evolved in this single function without modifying the rest of the scoring core.
    """
    kind = (platform or "unknown").strip().casefold()
    confidence = (platform_confidence or "unknown").strip().casefold()
    display = _platform_display_name(kind, platform_detail)
    max_points = max(weights["platform_cvent_confirmed"], weights["platform_paid_detected"])

    if kind == "cvent" and confidence == "confirmed":
        return {
            "factor": "platform",
            "factor_name": "Registration platform",
            "label": f"{PLATFORM_SIGNAL_PREFIX}{display}",
            "input_value": f"{display} ({confidence})",
            "points": weights["platform_cvent_confirmed"],
            "max_points": max_points,
            "reason": "Platform is Cvent confirmed.",
            "url": evidence_url,
        }

    if kind == "other_detected" and is_unrecognized_platform(kind, platform_detail, platform_domains):
        return {
            "factor": "platform",
            "factor_name": "Registration platform",
            "label": f"{PLATFORM_SIGNAL_PREFIX}{display}",
            "input_value": f"{display} (unrecognized)",
            "points": 0,
            "max_points": max_points,
            "reason": f"Unrecognized registration vendor ({display}) - 0 points until verified.",
            "url": evidence_url,
        }

    if kind in {"other_detected", "cvent"} and confidence in {"confirmed", "detected"}:
        return {
            "factor": "platform",
            "factor_name": "Registration platform",
            "label": f"{PLATFORM_SIGNAL_PREFIX}{display}",
            "input_value": f"{display} ({confidence})",
            "points": weights["platform_paid_detected"],
            "max_points": max_points,
            "reason": f"Paid registration platform detected ({display}).",
            "url": evidence_url,
        }

    reason = (
        "Platform explicitly recorded as none."
        if kind == "none"
        else "No paid registration platform detected (missing data is not negative)."
    )
    return {
        "factor": "platform",
        "factor_name": "Registration platform",
        "label": "Registration platform",
        "input_value": display,
        "points": 0,
        "max_points": max_points,
        "reason": reason,
        "url": None,
    }


def matches_conference_terms(titles: list[tuple[str, str | None]], terms: list[str] | tuple[str, ...]) -> tuple[str, str | None] | None:
    """Return the first event title or heading matching any configured conference term."""
    clean_terms = [t for t in (terms or ()) if isinstance(t, str) and t.strip()]
    if not clean_terms:
        return None
    for title, url in titles:
        if not isinstance(title, str) or not title.strip():
            continue
        if any(re.search(r"\b" + re.escape(term) + r"\b", title, re.I) for term in clean_terms):
            return title.strip(), url
    return None


def evaluate_account_fit(
    evidence: FitEvidence,
    *,
    observed_on: date,
    config: dict,
    planning: tuple[int, int] = (4, 9),
) -> dict:
    """Evaluate Section 4.4 fit scoring deterministically from persisted evidence."""
    weights = merged_scoring_weights((config or {}).get("scoring_weights"))
    qualified_at = int((config or {}).get("qualified_at", DEFAULT_QUALIFIED_AT))
    rules_version = int((config or {}).get("rules_version", 1))

    breakdown: list[dict] = []

    # 1. Registration platform (provider-isolated)
    breakdown.append(
        score_platform_signal(
            evidence.platform,
            evidence.platform_confidence,
            evidence.platform_detail,
            weights,
            evidence_url=evidence.platform_url,
            platform_domains=(config or {}).get("platform_domains"),
        )
    )

    # 2. Runs an annual conference or expo
    w_conf = weights["runs_conference"]
    if evidence.runs_conference:
        conf_label = f"Event - {evidence.conference_label}" if evidence.conference_label else "Runs an annual conference or expo"
        breakdown.append({
            "factor": "runs_conference",
            "factor_name": "Conference / expo",
            "label": conf_label,
            "input_value": evidence.conference_label or "Yes",
            "points": w_conf,
            "max_points": w_conf,
            "reason": "Evidence indicates an annual conference or expo.",
            "url": evidence.conference_url,
        })
    else:
        breakdown.append({
            "factor": "runs_conference",
            "factor_name": "Conference / expo",
            "label": "Conference or expo",
            "input_value": "No" if evidence.conference_declined else "Unknown",
            "points": 0,
            "max_points": w_conf,
            "reason": (
                "Website explicitly indicates no annual conference."
                if evidence.conference_declined
                else "No conference or expo evidence recorded."
            ),
            "url": evidence.conference_url if evidence.conference_declined else None,
        })

    # 3. Next event timing (4-9 months planning window or 1-3 months follow-up window)
    w_plan = weights["next_event_planning"]
    w_follow = weights["next_event_followup"]
    max_timing = max(w_plan, w_follow)
    next_day = verified_event_date(evidence.next_event_date)
    if next_day is not None and next_day >= observed_on:
        plan_start = offset_months(observed_on, planning[0])
        plan_end = offset_months(observed_on, planning[1])
        followup_start = offset_months(observed_on, 1)
        if plan_start <= next_day <= plan_end:
            breakdown.append({
                "factor": "next_event_window",
                "factor_name": "Next event timing",
                "label": "Next event in the planning window (4-9 months)",
                "input_value": next_day.isoformat(),
                "points": w_plan,
                "max_points": max_timing,
                "reason": "Next event falls within the 4-9 month planning window.",
                "url": None,
            })
        elif followup_start <= next_day < plan_start:
            breakdown.append({
                "factor": "next_event_window",
                "factor_name": "Next event timing",
                "label": "Next event 1-3 months out (schedule follow-up)",
                "input_value": next_day.isoformat(),
                "points": w_follow,
                "max_points": max_timing,
                "reason": "Event is 1-3 months out (too late for this cycle; schedule follow-up).",
                "url": None,
            })
        else:
            timing_reason = (
                "Next event is less than 1 month away."
                if next_day < followup_start
                else "Next event is more than 9 months out."
            )
            breakdown.append({
                "factor": "next_event_window",
                "factor_name": "Next event timing",
                "label": "Next event timing",
                "input_value": next_day.isoformat(),
                "points": 0,
                "max_points": max_timing,
                "reason": timing_reason,
                "url": None,
            })
    else:
        breakdown.append({
            "factor": "next_event_window",
            "factor_name": "Next event timing",
            "label": "Next event timing",
            "input_value": "Unavailable",
            "points": 0,
            "max_points": max_timing,
            "reason": "No upcoming event date recorded.",
            "url": None,
        })

    # 4. Events per year 5+
    w_freq = weights["events_per_year_5_plus"]
    freq = evidence.events_per_year
    if isinstance(freq, int) and not isinstance(freq, bool) and freq >= 5:
        breakdown.append({
            "factor": "events_per_year",
            "factor_name": "Annual event volume",
            "label": "5+ events per year",
            "input_value": str(freq),
            "points": w_freq,
            "max_points": w_freq,
            "reason": f"{freq} events recorded in the past 12 months (meets 5+ threshold).",
            "url": None,
        })
    else:
        breakdown.append({
            "factor": "events_per_year",
            "factor_name": "Annual event volume",
            "label": "Annual event volume",
            "input_value": str(freq) if isinstance(freq, int) and not isinstance(freq, bool) else "Unknown",
            "points": 0,
            "max_points": w_freq,
            "reason": (
                f"{freq} events recorded in the past 12 months (below 5+ threshold)."
                if isinstance(freq, int) and not isinstance(freq, bool)
                else "Trailing 12-month event count is unknown."
            ),
            "url": None,
        })

    # 5. Association members (10,000+ / 1,000-9,999)
    w_mem_high = weights["members_10000_plus"]
    w_mem_mid = weights["members_1000_to_9999"]
    max_mem = max(w_mem_high, w_mem_mid)
    org_type = (evidence.organization_type or "Unknown").strip().casefold()
    assoc_eligible = org_type == "association" or (
        org_type in {"unknown", ""} and (evidence.has_directory_evidence or evidence.has_crawl_member_signal)
    )
    members = evidence.members if isinstance(evidence.members, int) and not isinstance(evidence.members, bool) else None
    if assoc_eligible and members is not None and members >= 10_000:
        breakdown.append({
            "factor": "association_members",
            "factor_name": "Association members",
            "label": "Association members (10,000+)",
            "input_value": f"{members:,}",
            "points": w_mem_high,
            "max_points": max_mem,
            "reason": f"{members:,} members meets the 10,000+ tier.",
            "url": evidence.members_url,
        })
    elif assoc_eligible and members is not None and 1_000 <= members <= 9_999:
        breakdown.append({
            "factor": "association_members",
            "factor_name": "Association members",
            "label": "Association members (1,000-9,999)",
            "input_value": f"{members:,}",
            "points": w_mem_mid,
            "max_points": max_mem,
            "reason": f"{members:,} members meets the 1,000-9,999 tier.",
            "url": evidence.members_url,
        })
    else:
        if not assoc_eligible:
            mem_reason = f"Not evaluated for non-Association account type ({evidence.organization_type})."
            mem_input = f"N/A ({evidence.organization_type})"
        elif members is not None:
            mem_reason = f"{members:,} members is below 1,000."
            mem_input = f"{members:,}"
        else:
            mem_reason = "Member count is unknown."
            mem_input = "Unknown"
        breakdown.append({
            "factor": "association_members",
            "factor_name": "Association members",
            "label": "Association members",
            "input_value": mem_input,
            "points": 0,
            "max_points": max_mem,
            "reason": mem_reason,
            "url": None,
        })

    # 6. Agency multiplier account
    w_agency = weights["agency_multiplier"]
    if org_type == "agency":
        breakdown.append({
            "factor": "agency",
            "factor_name": "Agency multiplier",
            "label": "Agency (multiplier account)",
            "input_value": evidence.organization_type,
            "points": w_agency,
            "max_points": w_agency,
            "reason": "Agency organizations act as multi-client multipliers.",
            "url": None,
        })
    else:
        breakdown.append({
            "factor": "agency",
            "factor_name": "Agency multiplier",
            "label": "Agency multiplier",
            "input_value": evidence.organization_type or "Unknown",
            "points": 0,
            "max_points": w_agency,
            "reason": "Organization type is not Agency.",
            "url": None,
        })

    # 7. Cross-source confirmation (2+ sources)
    w_multi = weights["multi_source"]
    src_count = max(0, int(evidence.source_count or 0))
    if src_count >= 2:
        breakdown.append({
            "factor": "multi_source",
            "factor_name": "Cross-source presence",
            "label": "Appears in 2+ sources",
            "input_value": f"{src_count} sources",
            "points": w_multi,
            "max_points": w_multi,
            "reason": f"Corroborated across {src_count} distinct sources.",
            "url": None,
        })
    else:
        breakdown.append({
            "factor": "multi_source",
            "factor_name": "Cross-source presence",
            "label": "Cross-source presence",
            "input_value": f"{src_count} source" if src_count == 1 else "0 sources",
            "points": 0,
            "max_points": w_multi,
            "reason": "Present in fewer than 2 sources.",
            "url": None,
        })

    signals = [deepcopy(item) for item in breakdown if item["points"] > 0]
    total = sum(item["points"] for item in breakdown)
    return {
        "score": total,
        "excluded": bool(evidence.suppressed),
        "qualified_at": qualified_at,
        "rules_version": rules_version,
        "signals": signals,
        "breakdown": breakdown,
    }
