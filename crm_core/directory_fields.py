"""Framework-free Directory of Associations field normalization and listing identity checks."""

from __future__ import annotations

import re

from crm_core.account_facts import COUNTRY_ALIASES, VALID_REGIONS, _iso_countries, _key, parse_member_lower_bound
from organization_identity import normalized_words
from source_identity import directory_listing_key


DEFAULT_DIRECTORY_POLICY = {
    "types": ["International", "National", "State"],
    "min_members": 1000,
    "include": [
        "professional", "trade", "medical", "medicine", "healthcare",
        "industry", "industrial", "business", "technology",
        "finance", "financial", "legal", "engineering", "education",
    ],
    "exclude": [
        "club", "clubs", "alumni", "fraternity", "sorority",
        "ymca", "ywca", "local", "hobby", "religion", "religious",
        "support group", "support groups",
    ],
}


_US_STATES = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY", "DC", "PR", "VI", "GU", "AS", "MP",
})
_CA_PROVINCES = frozenset({"AB", "BC", "MB", "NB", "NL", "NT", "NS", "NU", "ON", "PE", "QC", "SK", "YT"})
_FOREIGN_COUNTRY_MARKERS = frozenset({"unassigned/foreign", "international", "foreign"})
_UNKNOWN_COUNTRY_MARKERS = _FOREIGN_COUNTRY_MARKERS | frozenset({
    "", "unassigned", "unknown", "n/a", "na", "none", "not available",
})
_US_CA_POSTAL = re.compile(
    r",\s*(?P<city>[^,]+),\s*(?P<state>[A-Z]{2})\s*"
    r"(?:\d{5}(?:-\d{4})?|[A-Z]\d[A-Z]\s*\d[A-Z]\d)"
    r"\s*,\s*(?P<country>US|USA|CA)\s*$",
    re.IGNORECASE,
)
_ALL_COUNTRIES = None
_LONG_COUNTRY_PREFIXES = None


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _country_tables():
    global _ALL_COUNTRIES, _LONG_COUNTRY_PREFIXES
    if _ALL_COUNTRIES is None:
        merged = {**_iso_countries(), **COUNTRY_ALIASES}
        _ALL_COUNTRIES = merged
        _LONG_COUNTRY_PREFIXES = tuple(sorted(
            ((alias_key, canonical) for alias_key, canonical in merged.items() if len(alias_key) >= 4),
            key=lambda item: -len(item[0]),
        ))
    return _ALL_COUNTRIES, _LONG_COUNTRY_PREFIXES


def lookup_country(value):
    """Return canonical (country, region) or None when unknown or non-specific."""
    cleaned = _text(value)
    if not cleaned or cleaned.casefold() in _UNKNOWN_COUNTRY_MARKERS:
        return None
    countries, _prefixes = _country_tables()
    return countries.get(_key(cleaned))


def _segment_country(segment, state, *, is_last, foreign_flag):
    cleaned = _text(segment)
    if not cleaned:
        return None
    key = _key(cleaned)
    countries, prefixes = _country_tables()
    if len(key) <= 2:
        # Guard against two-letter US state abbreviations such as AL (Alabama) or DE (Delaware).
        if not is_last:
            return None
        if not foreign_flag and state in _US_STATES and key.upper() == state:
            return None
        return countries.get(key)
    direct = countries.get(key)
    if direct:
        return direct
    for prefix, canonical in prefixes:
        if key.startswith(prefix) and len(key) > len(prefix):
            tail = key[len(prefix):]
            if re.search(r"\d", tail):
                return canonical
    return None


def resolve_directory_location(raw, *, mapped_country="", mapped_region="", mapped_city=""):
    """Normalize Directory city, state, country and region without trusting misleading ', US' suffixes."""
    raw_country = _text(mapped_country or raw.get("country"))
    raw_state = _text(raw.get("state_code") or raw.get("state")).upper()
    if not raw_state and _text(mapped_region).upper() in (_US_STATES | _CA_PROVINCES):
        raw_state = _text(mapped_region).upper()
    raw_city = _text(mapped_city or raw.get("city"))
    address = _text(raw.get("address"))
    foreign_flag = raw_country.casefold() in _FOREIGN_COUNTRY_MARKERS

    city = raw_city
    state = raw_state
    explicit = lookup_country(raw_country)
    if explicit:
        country, region = explicit
        postal = _US_CA_POSTAL.search(address)
        if postal and (not state or state == postal["state"].upper()):
            city = city or postal["city"].strip()
            state = state or postal["state"].upper()
        return {"city": city, "state": state, "country": country, "region": region}

    if not foreign_flag:
        postal = _US_CA_POSTAL.search(address)
        if postal:
            postal_state = postal["state"].upper()
            postal_code = "CA" if postal["country"].upper() == "CA" else "US"
            if not state or state == postal_state:
                city = city or postal["city"].strip()
                state = state or postal_state
                if postal_code == "CA" and (not state or state in _CA_PROVINCES):
                    return {"city": city, "state": state, "country": "Canada", "region": "Other"}
                if postal_code == "US" and (not state or state in _US_STATES):
                    return {"city": city, "state": state, "country": "United States", "region": "US"}

    parts = [part.strip() for part in address.split(",") if part.strip()]
    if foreign_flag and parts and parts[-1].upper() == "US":
        parts = parts[:-1]
    for index in range(len(parts) - 1, -1, -1):
        matched = _segment_country(parts[index], state, is_last=(index == len(parts) - 1), foreign_flag=foreign_flag)
        if matched:
            country, region = matched
            return {"city": city, "state": state, "country": country, "region": region}

    if not foreign_flag and state in _US_STATES and address.upper().endswith((", US", ", USA")):
        return {"city": city, "state": state, "country": "United States", "region": "US"}

    fallback_region = VALID_REGIONS.get(_key(_text(mapped_region)), "")
    return {"city": city, "state": state, "country": "", "region": fallback_region}


def directory_listing_identity(raw_value, raw_listing_url=""):
    """Validate and extract the canonical uppercase Directory GUID from a listing URL."""
    candidate = _text(raw_value) or _text(raw_listing_url)
    if not candidate:
        return "", "Directory listing requires a valid source_url listing URL."
    listing_id = directory_listing_key(candidate)
    if not listing_id:
        return "", "Directory listing source_url is malformed or missing a valid listing ID."
    return listing_id, ""


def directory_attributes(raw, *, members="", listing_url=""):
    """Build canonical R4-02 Directory attributes alongside preserved raw fields."""
    attrs = {}
    category = _text(raw.get("category"))
    listing_type = _text(raw.get("type") or raw.get("listing_type"))
    band = _text(members) or _text(raw.get("member_band")) or _text(raw.get("member_count"))
    url = _text(listing_url) or _text(raw.get("listing_url")) or _text(raw.get("source_url"))
    if category:
        attrs["directory_category"] = category
    if listing_type:
        attrs["directory_type"] = listing_type
    if band:
        attrs["member_band"] = band
    if url.startswith(("https://", "http://")):
        attrs["listing_url"] = url
    return attrs


def _policy_phrases(terms):
    for term in terms or ():
        for part in str(term or "").split("/"):
            phrase = normalized_words(part)
            if phrase:
                yield phrase


def directory_policy_reason(listing_type, members, category, policy):
    """Evaluate R4-02 type, member-band lower bound and category-only rules (exclusions win)."""
    allowed_types = {normalized_words(item) for item in policy.get("types") or () if normalized_words(item)}
    kind = normalized_words(listing_type or "")
    if not kind or kind not in allowed_types:
        return "Association type is outside the current promotion filter."

    lower_bound = parse_member_lower_bound(members)
    if lower_bound is None or lower_bound < int(policy.get("min_members", 1000)):
        return "Membership is missing or below the current promotion minimum."

    normalized_category = f" {normalized_words(category or '')} "
    if any(f" {phrase} " in normalized_category for phrase in _policy_phrases(policy.get("exclude"))):
        return "Directory category is excluded by the current promotion filter."

    include_phrases = tuple(_policy_phrases(policy.get("include")))
    if include_phrases and not any(f" {phrase} " in normalized_category for phrase in include_phrases):
        return "Directory category is outside the current promotion filter."
    return ""


def directory_upload_policy_reason(raw, payload, policy):
    """Evaluate one mapped Directory upload row against the saved source policy."""
    attrs = payload.get("_upload_attributes") or {}
    listing_type = attrs.get("directory_type") or raw.get("type") or raw.get("listing_type") or ""
    members = payload.get("members") or attrs.get("member_band") or raw.get("member_count") or raw.get("member_band") or ""
    category = attrs.get("directory_category") or raw.get("category") or ""
    return directory_policy_reason(listing_type, members, category, policy)


def directory_upload_listing_details(payload, *, external_id="", source_url="", observed_at=""):
    """Project an uploaded Directory evidence payload into the Account page listing shape."""
    data = payload if isinstance(payload, dict) else {}
    attrs = data.get("_upload_attributes") if isinstance(data.get("_upload_attributes"), dict) else {}
    listing_id = _text(external_id or data.get("source_id")).upper()
    resolved = resolve_directory_location(
        attrs,
        mapped_country=_text(data.get("country")),
        mapped_region=_text(data.get("region")),
        mapped_city=_text(data.get("city")),
    )
    website = _text(data.get("website") or data.get("domain") or attrs.get("website"))
    listing_url = _text(source_url or data.get("source_url") or attrs.get("listing_url") or attrs.get("source_url"))
    return {
        "id": listing_id,
        "name": _text(data.get("name") or attrs.get("name")),
        "listing_type": _text(attrs.get("directory_type") or attrs.get("type") or data.get("listing_type")),
        "category": _text(attrs.get("directory_category") or attrs.get("category") or data.get("category")),
        "members": _text(data.get("members") or attrs.get("member_band") or attrs.get("member_count")),
        "city": resolved["city"] or _text(data.get("city")),
        "state": resolved["state"] or _text(attrs.get("state_code") or attrs.get("state")),
        "country": resolved["country"] or _text(data.get("country")),
        "address": _text(attrs.get("address") or data.get("address")),
        "contact_person": _text(attrs.get("contact_person")),
        "contact_title": _text(attrs.get("contact_title")),
        "phone": _text(attrs.get("phone") or data.get("account_phone")),
        "conventions_events": _text(attrs.get("conventions_events")),
        "website": website,
        "source_url": listing_url,
        "observed_at": _text(observed_at),
        "last_updated": _text(attrs.get("last_updated")),
        "identity_evidence": (
            f"Imported from Directory of Associations upload (listing ID {listing_id})."
            if listing_id else "Imported from Directory of Associations upload."
        ),
        "reason": None,
    }
