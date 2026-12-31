"""Deterministic validation for extracted event evidence."""

from datetime import date

from crm_core.calendar_dates import offset_months
from organization_identity import normalized_words, root_domain
from source_identity import parse_date_to_iso


MAX_EVENT_DURATION_DAYS = 14
GENERIC_ORGANIZERS = frozenset({"events", "registration", "cvent", "cvent events", "home", "event organizer"})


def _day(value):
    parsed = parse_date_to_iso(value)
    return date.fromisoformat(parsed) if parsed else None


def event_extraction_flags(details, website, today):
    """Return structured findings without editing the extracted evidence."""
    flags = []

    def flag(rule, field, value, suggestion):
        flags.append({"rule": rule, "field": field, "value": value, "suggestion": suggestion})

    start_value = details.get("start_date") or details.get("start_date_iso") or ""
    end_value = details.get("end_date") or ""
    start, end = _day(start_value), _day(end_value)
    if start and end and not 0 <= (end - start).days <= MAX_EVENT_DURATION_DAYS:
        flag("event_duration", "end_date", end_value, "Verify the start and end dates against the source page.")
    limit = offset_months(today, 36)
    if start and start > limit:
        flag("event_future_date", "start_date", start_value, "Verify the event year against the source page.")
    elif end and end > limit:
        flag("event_future_date", "end_date", end_value, "Verify the event year against the source page.")

    organizer = (details.get("organizer_company") or "").strip()
    email_locals = {
        email.partition("@")[0].casefold()
        for field in ("organizer_email", "creator_email", "contact_email")
        if "@" in (email := details.get(field) or "")
    }
    words = normalized_words(organizer)
    if not organizer:
        flag("missing_organizer", "organizer_company", "", "Enter the verified organizer name.")
    elif "@" in organizer or (len(organizer.split()) == 1 and len(organizer) > 15) or organizer.casefold() in email_locals:
        flag("organizer_slug", "organizer_company", organizer, "Use the organization name shown on its website.")
    if words in GENERIC_ORGANIZERS:
        flag("generic_organizer", "organizer_company", organizer, "Identify the organization that runs the event.")

    root = root_domain(website)
    if not root:
        flag("missing_website", "website", website, "Enter the organization's verified website.")
    elif words:
        name_tokens = words.split()
        host_tokens = normalized_words(root.split(".")[0]).split()
        name_keys = {*name_tokens, "".join(name_tokens), "".join(token[0] for token in name_tokens)}
        host_keys = {*host_tokens, "".join(host_tokens)}
        if name_keys.isdisjoint(host_keys):
            flag("organizer_domain_mismatch", "website", website, "Verify the organizer name and website belong together.")
    return flags
