"""Framework-free policy for mapping, filtering and previewing file rows."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, defaultdict

from crm_core.account_profile import ORGANIZATION_TYPES
from organization_identity import normalized_words, organization_host, root_domain


MAX_FILE_ROWS = 50_000
MAX_FILE_COLUMNS = 64
MAX_FILTERS = 2

FIELD_LABELS = (
    ("name", "Organization name"),
    ("domain", "Website or domain"),
    ("organization_type", "Organization type"),
    ("country", "Country"),
    ("region", "State or region"),
    ("city", "City"),
    ("members", "Members"),
    ("account_phone", "Organization phone"),
    ("linkedin_company_url", "LinkedIn company URL"),
    ("platform", "Event platform"),
    ("tags", "Tags"),
    ("source_id", "Source row ID"),
    ("person_first_name", "Person first name"),
    ("person_last_name", "Person last name"),
    ("person_full_name", "Person full name"),
    ("person_title", "Person job title"),
    ("person_email", "Person email"),
    ("person_phone", "Person phone"),
    ("person_linkedin_url", "Person LinkedIn URL"),
)

_ALIASES = {
    "name": ("organization name", "organisation name", "company name", "account name", "association name", "name", "organization", "company"),
    "domain": ("website", "web site", "url", "domain", "website url", "company website", "organization website", "organisation website"),
    "organization_type": ("organization type", "organisation type", "org type", "association type", "company type", "type"),
    "country": ("country", "country name"),
    "region": ("state region", "state", "province", "region", "sales region"),
    "city": ("city", "town"),
    "members": ("members", "member count", "membership", "number of members", "members count"),
    "account_phone": ("organization phone", "organisation phone", "company phone", "account phone", "phone"),
    "linkedin_company_url": ("company linkedin url", "linkedin company url", "linkedin company", "organization linkedin url", "organisation linkedin url"),
    "platform": ("event platform", "registration platform", "platform"),
    "tags": ("tags", "labels", "account tags"),
    "source_id": ("source id", "organization id", "organisation id", "external id", "record id"),
    "person_first_name": ("person first name", "contact first name", "first name", "given name"),
    "person_last_name": ("person last name", "contact last name", "last name", "family name", "surname"),
    "person_full_name": ("person full name", "contact full name", "contact name", "person name", "full name"),
    "person_title": ("person title", "contact title", "job title", "title", "role"),
    "person_email": ("person email", "contact email", "work email", "email address", "email"),
    "person_phone": ("person phone", "contact phone", "mobile phone", "phone number"),
    "person_linkedin_url": ("person linkedin url", "contact linkedin url", "linkedin profile", "linkedin url", "linkedin"),
}
_TOKEN = re.compile(r"[^a-z0-9]+")
_REGIONS = {"india", "us", "europe", "middle east", "other"}
_PLATFORMS = {"cvent", "other_detected", "none", "unknown"}


def _token(value):
    return _TOKEN.sub(" ", str(value or "").casefold()).strip()


def _text(value):
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else str(value).strip()


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def suggest_mapping(headers, template=None):
    """Suggest one-to-one header assignments, preferring a source template."""
    headers = list(headers)
    header_set = set(headers)
    template = template if isinstance(template, dict) else {}
    mapping = {}
    used = set()
    for field, _label in FIELD_LABELS:
        prior = template.get(field)
        if isinstance(prior, str) and prior in header_set and prior not in used:
            mapping[field] = prior
            used.add(prior)
    normalized = defaultdict(list)
    for header in headers:
        normalized[_token(header)].append(header)
    for field, _label in FIELD_LABELS:
        if field in mapping:
            continue
        for alias in _ALIASES[field]:
            matches = [header for header in normalized.get(_token(alias), ()) if header not in used]
            if matches:
                mapping[field] = matches[0]
                used.add(matches[0])
                break
    return mapping


def validate_mapping(headers, mapping):
    if not isinstance(mapping, dict):
        raise ValueError("Choose a column for each mapped field.")
    allowed = {field for field, _label in FIELD_LABELS}
    result = {}
    seen = set()
    for field, header in mapping.items():
        if field not in allowed:
            raise ValueError("The column mapping contains an unsupported field.")
        if header in (None, ""):
            continue
        if not isinstance(header, str) or header not in headers:
            raise ValueError("A selected column is no longer in this file.")
        if header in seen:
            raise ValueError("Use each file column for one field, or leave the other field blank.")
        result[field] = header
        seen.add(header)
    if "name" not in result and "domain" not in result:
        raise ValueError("Map an organization name or a website/domain column.")
    return result


def validate_defaults(defaults):
    defaults = defaults if isinstance(defaults, dict) else {}
    result = {}
    kind = _text(defaults.get("organization_type"))
    platform = _text(defaults.get("platform")).casefold()
    region = _text(defaults.get("region"))
    raw_tags = defaults.get("tags")
    if isinstance(raw_tags, (list, tuple)):
        tag_values = [_text(tag) for tag in raw_tags if _text(tag)]
        if any("," in tag or len(tag) > 100 for tag in tag_values):
            raise ValueError("Enter tags as comma-separated values under 100 characters each.")
    else:
        raw_tags_text = _text(raw_tags)
        tag_values = [tag.strip() for tag in raw_tags_text.split(",") if tag.strip()]
    tags = ",".join(tag_values)
    known_kind = {value.casefold(): value for value in ORGANIZATION_TYPES}
    if kind and kind.casefold() not in known_kind:
        raise ValueError("Choose a supported organization type.")
    if platform and platform not in _PLATFORMS:
        raise ValueError("Choose a supported event platform.")
    if region and region.casefold() not in _REGIONS:
        raise ValueError("Choose a supported sales region.")
    if len(tags) > 500:
        raise ValueError("Keep default tags under 500 characters.")
    if kind:
        result["organization_type"] = known_kind[kind.casefold()]
    if platform:
        result["platform"] = platform
    if region:
        result["region"] = next(value for value in ("India", "US", "Europe", "Middle East", "Other")
                                if value.casefold() == region.casefold())
    if tags:
        result["tags"] = list(dict.fromkeys(tag_values))[:30]
    return result


def validate_filters(filters, headers):
    if filters in (None, "", []):
        return []
    if not isinstance(filters, list) or len(filters) > MAX_FILTERS:
        raise ValueError("Use up to two preview filters.")
    result = []
    for item in filters:
        if not isinstance(item, dict) or item.get("column") not in headers:
            raise ValueError("Choose a column that exists in the staged file.")
        operator = item.get("operator")
        if operator == "gte":
            try:
                minimum = float(str(item.get("value", "")).replace(",", "").strip())
            except (TypeError, ValueError) as error:
                raise ValueError("Enter a numeric minimum for this preview filter.") from error
            if not 0 <= minimum <= 1_000_000_000_000:
                raise ValueError("Enter a non-negative numeric minimum.")
            result.append({"column": item["column"], "operator": operator, "value": minimum})
        elif operator == "in":
            values = item.get("values")
            if isinstance(values, str):
                values = values.split(",")
            if not isinstance(values, list):
                raise ValueError("Choose at least one value for this preview filter.")
            values = list(dict.fromkeys(_text(value).casefold() for value in values if _text(value)))
            if not values or len(values) > 100 or any(len(value) > 200 for value in values):
                raise ValueError("Choose between one and 100 filter values.")
            result.append({"column": item["column"], "operator": operator, "values": values})
        else:
            raise ValueError("Choose a supported preview filter.")
    if len({item["column"] for item in result}) != len(result):
        raise ValueError("Use a different column for each preview filter.")
    return result


def map_row(raw, mapping, defaults=None, keep_columns=(), *, run_id=None, row_number=None,
            source_slug="upload", content_sha256="", sheet_name=""):
    """Build only allow-listed intake fields; unknown input never mass-assigns SQL."""
    defaults = validate_defaults(defaults)
    values = {field: raw.get(header) for field, header in mapping.items()}
    payload = {
        "name": _text(values.get("name")),
        "domain": _text(values.get("domain")),
        "organization_type": _text(values.get("organization_type")) or defaults.get("organization_type", ""),
        "country": _text(values.get("country")),
        "region": _text(values.get("region")) or defaults.get("region", ""),
        "city": _text(values.get("city")),
        "members": _text(values.get("members")),
        "account_phone": _text(values.get("account_phone")),
        "linkedin_company_url": _text(values.get("linkedin_company_url")),
        "platform": _text(values.get("platform")) or defaults.get("platform", ""),
        "source_id": _text(values.get("source_id")),
        "contact_title": _text(values.get("person_title")),
        "contact_email": _text(values.get("person_email")),
        "contact_phone": _text(values.get("person_phone")),
        "contact_linkedin_url": _text(values.get("person_linkedin_url")),
    }
    first, last, full = (_text(values.get(field)) for field in
                         ("person_first_name", "person_last_name", "person_full_name"))
    payload["contact_name"] = full or " ".join(part for part in (first, last) if part)
    row_tags = _text(values.get("tags"))
    payload["tags"] = (list(dict.fromkeys(tag.strip() for tag in row_tags.split(",") if tag.strip()))
                       if row_tags else defaults.get("tags", []))
    payload["_upload_attributes"] = {
        header: raw.get(header) for header in keep_columns if header in raw and not _blank(raw.get(header))
    }
    payload["_upload_mapping"] = dict(mapping)
    payload["_upload_run_id"] = run_id
    payload["_upload_row_number"] = row_number
    payload["_upload_sheet_name"] = sheet_name
    payload["_upload_source_slug"] = source_slug
    if not payload["source_id"] and content_sha256 and row_number is not None:
        stable = "\0".join((source_slug, content_sha256, sheet_name, str(row_number)))
        payload["source_id"] = hashlib.sha256(stable.encode("utf-8")).hexdigest()
    payload["_file_upload"] = True
    if payload["domain"]:
        payload["source_url"] = payload["domain"] if payload["domain"].startswith(("https://", "http://")) else ""
    return payload


def matches_filters(raw, filters):
    for item in filters:
        value = raw.get(item["column"])
        if item["operator"] == "gte":
            try:
                number = float(str(value).replace(",", "").strip())
            except (TypeError, ValueError):
                return False
            if not math.isfinite(number) or number < item["value"]:
                return False
        elif _text(value).casefold() not in item["values"]:
            return False
    return True


def validation_reason(payload):
    name = _text(payload.get("name"))
    raw_domain = _text(payload.get("domain") or payload.get("website"))
    if not name and not raw_domain:
        return "Provide an organization name or a website/domain."
    if raw_domain and not root_domain(organization_host(raw_domain)):
        return "The website/domain is malformed or is not a public organization domain."
    return ""


def duplicate_key(payload):
    domain = organization_host(_text(payload.get("domain") or payload.get("website")))
    root = root_domain(domain) if domain else ""
    name = normalized_words(_text(payload.get("name")))
    if root and name:
        return (root, name)
    if root:
        return (root, "")
    return ("", name) if name else None


def preview_rows(rows, mapping, defaults, keep_columns, filters, evaluator, *, run_id=None,
                 source_slug="upload", content_sha256="", sheet_name=""):
    """Return exclusive preview counts and per-row outcomes without writes."""
    counts = Counter()
    samples = defaultdict(list)
    annotated = {}
    first_by_identity = {}
    filtered = 0
    total = 0
    for row_number, raw in rows:
        total += 1
        payload = map_row(raw, mapping, defaults, keep_columns, run_id=run_id, row_number=row_number,
                          source_slug=source_slug, content_sha256=content_sha256, sheet_name=sheet_name)
        reason = validation_reason(payload)
        identity = duplicate_key(payload) if not reason else None
        duplicate_of = first_by_identity.get(identity) if identity else None
        if identity and duplicate_of is None:
            first_by_identity[identity] = row_number
        selected = matches_filters(raw, filters)
        if reason:
            category, detail = "invalid", reason
        elif duplicate_of is not None:
            category, detail = "duplicate", f"Duplicates organization identity on row {duplicate_of}."
        else:
            result, detail = evaluator(payload)
            if result == "suppressed":
                category = "suppressed"
            elif result in {"invalid", "review"}:
                category = result
            elif result == "unchanged" or "Matches an existing account" in detail:
                category = "merge"
            else:
                category = "new"
        annotated[row_number] = (category, detail, selected)
        counts[category] += 1
        if not selected:
            filtered += 1
        if len(samples[category]) < 3:
            samples[category].append({"row_number": row_number, "name": payload["name"],
                                      "detail": detail, "selected": selected})
    return {"total": total, "filtered": filtered, "counts": dict(counts), "samples": dict(samples),
            "rows": annotated}
