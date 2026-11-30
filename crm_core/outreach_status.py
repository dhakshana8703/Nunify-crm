"""Outreach states shared by CRM contact workflows."""


OUTREACH_STATUSES = (
    "not_contacted", "in_sequence", "replied", "connected", "positive", "not_interested", "wrong_person",
    "bounced", "opted_out", "handed_off",
)
BLOCKED_OUTREACH_STATUSES = frozenset({"bounced", "opted_out"})


def normalize_legacy_outreach_status(value):
    status = value.strip().casefold() if isinstance(value, str) else ""
    return status if status in OUTREACH_STATUSES else "not_contacted"


def observed_outreach_status(person):
    values = dict(person)
    legacy = values.get("status")
    if legacy == "opted_out":
        return legacy
    return normalize_legacy_outreach_status(values.get("outreach_status", legacy))


def event_outreach_status(current, outcome, *, restricted):
    if outcome in BLOCKED_OUTREACH_STATUSES:
        return None if current == "opted_out" and outcome == "bounced" else outcome
    if restricted or current in BLOCKED_OUTREACH_STATUSES or current in {"positive", "handed_off"}:
        return None
    return outcome
