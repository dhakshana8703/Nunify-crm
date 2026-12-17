"""Derive account facts from corroborated source evidence."""

import re
from calendar import monthrange
from datetime import date
from functools import lru_cache
from importlib.resources import files
from zoneinfo import ZoneInfo


COUNTRIES_BY_REGION = {
    "India": {
        "India": ("IN", "IND", "Republic of India"),
    },
    "US": {
        "United States": ("US", "USA", "United States of America"),
    },
    "Europe": {
        "Albania": ("AL", "ALB"), "Andorra": ("AD", "AND"), "Austria": ("AT", "AUT"),
        "Belarus": ("BY", "BLR"), "Belgium": ("BE", "BEL"),
        "Bosnia and Herzegovina": ("BA", "BIH"), "Bulgaria": ("BG", "BGR"),
        "Croatia": ("HR", "HRV"), "Cyprus": ("CY", "CYP"),
        "Czechia": ("CZ", "CZE", "Czech Republic"), "Denmark": ("DK", "DNK"),
        "Estonia": ("EE", "EST"), "Finland": ("FI", "FIN"), "France": ("FR", "FRA"),
        "Germany": ("DE", "DEU"), "Greece": ("GR", "GRC"), "Hungary": ("HU", "HUN"),
        "Iceland": ("IS", "ISL"), "Ireland": ("IE", "IRL"), "Italy": ("IT", "ITA"),
        "Latvia": ("LV", "LVA"), "Liechtenstein": ("LI", "LIE"), "Lithuania": ("LT", "LTU"),
        "Luxembourg": ("LU", "LUX"), "Malta": ("MT", "MLT"),
        "Moldova": ("MD", "MDA", "Republic of Moldova"), "Monaco": ("MC", "MCO"),
        "Montenegro": ("ME", "MNE"), "Netherlands": ("NL", "NLD", "The Netherlands"),
        "North Macedonia": ("MK", "MKD"), "Norway": ("NO", "NOR"), "Poland": ("PL", "POL"),
        "Portugal": ("PT", "PRT"), "Romania": ("RO", "ROU"), "Russia": ("RU", "RUS", "Russian Federation"),
        "San Marino": ("SM", "SMR"), "Serbia": ("RS", "SRB"), "Slovakia": ("SK", "SVK"),
        "Slovenia": ("SI", "SVN"), "Spain": ("ES", "ESP"), "Sweden": ("SE", "SWE"),
        "Switzerland": ("CH", "CHE"), "Ukraine": ("UA", "UKR"), "Vatican City": ("VA", "VAT", "Holy See"),
        "United Kingdom": ("GB", "GBR", "UK", "Great Britain", "England", "Scotland", "Wales", "Northern Ireland"),
    },
    "Middle East": {
        "Bahrain": ("BH", "BHR"), "Egypt": ("EG", "EGY"), "Iran": ("IR", "IRN"),
        "Iraq": ("IQ", "IRQ"), "Israel": ("IL", "ISR"), "Jordan": ("JO", "JOR"),
        "Kuwait": ("KW", "KWT"), "Lebanon": ("LB", "LBN"), "Oman": ("OM", "OMN"),
        "Palestine": ("PS", "PSE", "State of Palestine"), "Qatar": ("QA", "QAT"),
        "Saudi Arabia": ("SA", "SAU", "KSA"), "Syria": ("SY", "SYR", "Syrian Arab Republic"),
        "Türkiye": ("TR", "TUR", "Turkey"), "United Arab Emirates": ("AE", "ARE", "UAE"),
        "Yemen": ("YE", "YEM"),
    },
    "Other": {
        "Argentina": ("AR", "ARG"), "Australia": ("AU", "AUS"), "Brazil": ("BR", "BRA"),
        "Canada": ("CA", "CAN"), "China": ("CN", "CHN", "PRC"), "Colombia": ("CO", "COL"),
        "Hong Kong": ("HK", "HKG"), "Indonesia": ("ID", "IDN"), "Japan": ("JP", "JPN"),
        "Kenya": ("KE", "KEN"), "Malaysia": ("MY", "MYS"), "Mexico": ("MX", "MEX"),
        "New Zealand": ("NZ", "NZL"), "Nigeria": ("NG", "NGA"), "Pakistan": ("PK", "PAK"),
        "Philippines": ("PH", "PHL"), "Singapore": ("SG", "SGP"), "South Africa": ("ZA", "ZAF"),
        "South Korea": ("KR", "KOR", "Republic of Korea"), "Taiwan": ("TW", "TWN"),
        "Thailand": ("TH", "THA"), "Vietnam": ("VN", "VNM", "Viet Nam"),
    },
}
UNKNOWN_VALUES = {"", "na", "none", "unknown", "unspecified", "notspecified", "notavailable", "notapplicable",
                  "notprovided", "other"}
VALID_REGIONS = {"india": "India", "us": "US", "europe": "Europe", "middleeast": "Middle East", "other": "Other"}
EXACT_MEMBER_COUNT = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)")
MEMBER_RANGE = re.compile(
    r"^\s*(?P<low>\d{1,3}(?:,\d{3})+|\d+)\s*"
    r"(?:\+|(?:-|–|—|\bto\b)\s*(?P<high>\d{1,3}(?:,\d{3})+|\d+))?\s*$",
    re.IGNORECASE,
)
PLATFORM_PREFIX = "Registration platform - "


def _key(value):
    return "".join(character for character in value.casefold() if character.isalnum())


COUNTRY_ALIASES = {
    _key(alias): (country, region)
    for region, countries in COUNTRIES_BY_REGION.items()
    for country, aliases in countries.items()
    for alias in (country, *aliases)
}


@lru_cache(maxsize=1)
def _iso_countries():
    countries = {}
    for line in files("tzdata.zoneinfo").joinpath("iso3166.tab").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        code, name = line.split("\t")
        country = COUNTRY_ALIASES.get(_key(code), (name, "Other"))
        countries[_key(code)] = country
        countries[_key(name)] = country
    return countries


def business_day(observed, timezone_name):
    return observed.astimezone(ZoneInfo(timezone_name)).date()


def parse_member_lower_bound(value):
    """Return the non-negative lower bound for an exact count or range, or None when unusable."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 100_000_000_000 else None
    text = "" if value is None else str(value).strip()
    if not text:
        return None
    match = MEMBER_RANGE.fullmatch(text)
    if not match:
        return None
    low_digits = match["low"].replace(",", "")
    if len(low_digits) > 12:
        return None
    low = int(low_digits)
    if match["high"]:
        high_digits = match["high"].replace(",", "")
        if len(high_digits) > 12 or int(high_digits) < low:
            return None
    return low


def verified_event_date(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _event_facts(events, observed_on, crawl_events=()):
    by_event = {}
    for source_id, start_date in events:
        if not isinstance(source_id, str) or not source_id.strip() or source_id.startswith("company:"):
            continue
        dates = by_event.setdefault(source_id, set())
        if (valid_date := verified_event_date(start_date)) is not None:
            dates.add(valid_date)
    verified_dates = [next(iter(dates)) for dates in by_event.values() if len(dates) == 1]
    next_event = min((day for day in verified_dates if day >= observed_on), default=None)
    if next_event is None and crawl_events:
        crawl_dates = [
            valid_date for _, start_date in crawl_events
            if (valid_date := verified_event_date(start_date)) is not None
        ]
        next_event = min((day for day in crawl_dates if day >= observed_on), default=None)
    if not verified_dates:
        return bool(by_event), next_event, None
    previous_year = observed_on.year - 1
    last_day = monthrange(previous_year, observed_on.month)[1]
    cutoff = observed_on.replace(year=previous_year, day=min(observed_on.day, last_day))
    return bool(by_event), next_event, sum(cutoff < day <= observed_on for day in verified_dates)


def _crawl_platform(crawl_signals):
    platforms = {}
    for signal in crawl_signals:
        if signal.get("signal_type") != "platform":
            continue
        detail = signal.get("detail") if isinstance(signal.get("detail"), dict) else {}
        if detail.get("ambiguous"):
            return "unknown", None, "unknown"
        kind = detail.get("canonical_kind")
        if not kind:
            raw_val = text_value_str(signal.get("signal_value"))
            kind = "cvent" if raw_val.casefold() == "cvent" else ("other_detected" if raw_val else "")
        if kind not in {"cvent", "other_detected", "none"}:
            continue
        label = detail.get("detail")
        label = label.strip() if isinstance(label, str) and label.strip() else None
        key = _key(label or kind)
        platforms[key] = (kind, label)
    if len(platforms) != 1:
        return "unknown", None, "unknown"
    kind, label = next(iter(platforms.values()))
    return kind, label, "detected"


def text_value_str(value):
    return value.strip() if isinstance(value, str) else ""


def _platform(qualification, *, cvent):
    if cvent:
        return "cvent", None, "confirmed"
    platforms = {}
    for signal in (qualification or {}).get("signals") or ():
        label = signal.get("label") if isinstance(signal, dict) else None
        if isinstance(label, str) and label.startswith(PLATFORM_PREFIX):
            name = label.removeprefix(PLATFORM_PREFIX).strip()
            key = _key(name)
            if key == "none" or key not in UNKNOWN_VALUES:
                platforms[key] = min(name, platforms.get(key, name))
    if len(platforms) != 1:
        return "unknown", None, "unknown"
    key, detail = next(iter(platforms.items()))
    if key == "none":
        return "none", None, "confirmed"
    if key == "cvent":
        return "cvent", None, "detected"
    return "other_detected", detail, "detected"


def _uploaded_platform(uploaded):
    platforms = {}
    for record in uploaded:
        value = record.get("platform")
        if not isinstance(value, str):
            continue
        key = _key(value)
        if key in UNKNOWN_VALUES and key != "none":
            continue
        if key == "none":
            platforms["none"] = ("none", None)
        elif key == "cvent":
            platforms["cvent"] = ("cvent", None)
        elif key == "otherdetected":
            platforms["otherdetected"] = ("other_detected", None)
        else:
            existing = platforms.get(key)
            label = value.strip()
            detail = min(label, existing[1]) if existing and existing[1] else label
            platforms[key] = ("other_detected", detail)
    if len(platforms) != 1:
        return "unknown", None, "unknown"
    kind, detail = next(iter(platforms.values()))
    return kind, detail, "detected"


def _location_countries(listings):
    countries = {}
    for listing in listings:
        value = listing.get("country")
        if not isinstance(value, str):
            continue
        key = _key(value)
        if key in UNKNOWN_VALUES:
            continue
        if (known := COUNTRY_ALIASES.get(key) or _iso_countries().get(key)) is not None:
            countries[_key(known[0])] = known
    return countries


def _location(listings, uploaded=()):
    dir_countries = _location_countries(listings)
    if dir_countries:
        return next(iter(dir_countries.values())) if len(dir_countries) == 1 else (None, None)
    upload_countries = {}
    regions = set()
    for record in uploaded:
        row_countries = _location_countries((record,))
        if len(row_countries) == 1:
            country, derived_region = next(iter(row_countries.values()))
            upload_countries[_key(country)] = country
            regions.add(derived_region)
        else:
            raw_region = record.get("region")
            if isinstance(raw_region, str) and (canonical_region := VALID_REGIONS.get(_key(raw_region))) is not None:
                regions.add(canonical_region)
    if len(upload_countries) > 1:
        return None, None
    country = next(iter(upload_countries.values())) if len(upload_countries) == 1 else None
    region = next(iter(regions)) if len(regions) == 1 else None
    return country, region


def _member_counts(listings):
    counts = set()
    for listing in listings:
        value = listing.get("members")
        if isinstance(value, str) and EXACT_MEMBER_COUNT.fullmatch(value.strip()):
            digits = value.strip().replace(",", "")
            value = int(digits) if len(digits) <= 10 else None
        if type(value) is int and 0 <= value <= 2_147_483_647:
            counts.add(value)
    return counts


def _member_lower_bounds(records):
    """Extract lower bounds only from uploaded R4-02 Directory records when no exact count exists."""
    bounds = set()
    for record in records:
        if record.get("_file_upload") is not True or record.get("_upload_source_slug") != "directory":
            continue
        value = record.get("members")
        bound = parse_member_lower_bound(value)
        if type(bound) is int and 0 <= bound <= 2_147_483_647:
            bounds.add(bound)
    return bounds


def _crawl_members(crawl_signals, *, precision_set):
    counts = set()
    for signal in crawl_signals:
        if signal.get("signal_type") != "member_count":
            continue
        detail = signal.get("detail") if isinstance(signal.get("detail"), dict) else {}
        precision = detail.get("precision") or "exact"
        if precision not in precision_set:
            continue
        value = detail.get("count", signal.get("signal_value"))
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value.strip())
        if type(value) is int and 0 <= value <= 2_147_483_647:
            counts.add(value)
    return counts


def _members(listings, uploaded=(), crawl_signals=()):
    dir_counts = _member_counts(listings)
    if dir_counts:
        return next(iter(dir_counts)) if len(dir_counts) == 1 else None
    upload_counts = _member_counts(uploaded)
    if upload_counts:
        return next(iter(upload_counts)) if len(upload_counts) == 1 else None
    crawl_exact = _crawl_members(crawl_signals, precision_set={"exact"})
    if crawl_exact:
        return next(iter(crawl_exact)) if len(crawl_exact) == 1 else None
    # Fall back to uploaded Directory member-band lower bounds before weaker website crawl estimates.
    dir_bounds = _member_lower_bounds(listings)
    if dir_bounds:
        return next(iter(dir_bounds)) if len(dir_bounds) == 1 else None
    crawl_estimates = _crawl_members(crawl_signals, precision_set={"lower_bound", "approximate"})
    return next(iter(crawl_estimates)) if len(crawl_estimates) == 1 else None


def derive_account_facts(
    *,
    observed_on,
    events,
    listings,
    qualification=None,
    cvent_roster=False,
    uploaded=(),
    crawl_signals=(),
    crawl_events=(),
    overrides=None,
):
    listings = tuple(listings)
    uploaded = tuple(uploaded)
    crawl_signals = tuple(crawl_signals)
    crawl_events = tuple(crawl_events)
    cvent_event, next_event, frequency = _event_facts(events, observed_on, crawl_events=crawl_events)
    platform, detail, confidence = _platform(qualification, cvent=cvent_event or cvent_roster)
    if platform == "unknown" and crawl_signals:
        platform, detail, confidence = _crawl_platform(crawl_signals)
    if platform == "unknown" and uploaded:
        platform, detail, confidence = _uploaded_platform(uploaded)
    country, region = _location(listings, uploaded)
    facts = {
        "platform": platform,
        "platform_detail": detail,
        "platform_confidence": confidence,
        "next_event_date": next_event.isoformat() if next_event else None,
        "events_per_year": frequency,
        "members": _members(listings, uploaded, crawl_signals),
        "country": country,
        "region": region,
    }
    if isinstance(overrides, dict):
        if "platform" in overrides and "platform_confidence" not in overrides:
            facts["platform_confidence"] = "confirmed"
            if "platform_detail" not in overrides:
                facts["platform_detail"] = None
        for key, value in overrides.items():
            if key in facts:
                facts[key] = value
    return facts
