"""Framework-free policy for mapping, filtering and previewing file rows."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter, defaultdict

from crm_core.account_profile import ORGANIZATION_TYPES
from crm_core.directory_fields import (
    directory_attributes, directory_listing_identity, resolve_directory_location,
)
from organization_identity import normalized_words, organization_host, root_domain
from source_identity import directory_listing_key


MAX_FILE_ROWS = 50_000
MAX_FILE_COLUMNS = 64
MAX_FILTERS = 2
DIRECTORY_TEMPLATE_NAME = "Directory of Associations export"
DIRECTORY_KEEP_COLUMNS = (
    "type", "category", "state_code", "address", "last_updated", "conventions_events",
    "contact_person", "contact_title", "fax", "year_founded", "staff_count",
    "budget_range", "description", "publications", "has_events", "has_contact",
)
DIRECTORY_DEFAULT_TEMPLATE = {
    "template_name": DIRECTORY_TEMPLATE_NAME,
    "mapping": {
        "name": "name",
        "domain": "website",
        "country": "country",
        "members": "member_count",
        "account_phone": "phone",
        "source_id": "source_url",
    },
    "defaults": {"organization_type": "Association"},
    "keep_columns": list(DIRECTORY_KEEP_COLUMNS),
}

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


def suggest_mapping(headers, template=None, *, keep_columns=()):
    """Suggest one-to-one header assignments, preferring a source template."""
    headers = list(headers)
    header_set = set(headers)
    template = template if isinstance(template, dict) else {}
    mapping = {}
    used = {header for header in keep_columns if isinstance(header, str) and header in header_set}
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


def _directory_source_id(raw_value, *, source_slug, mapped_header, raw_listing_url=""):
    """Extract the stable Directory listing GUID when mapping Directory rows or source_url."""
    if source_slug == "directory":
        listing_id, error = directory_listing_identity(raw_value, raw_listing_url)
        return listing_id, error
    if mapped_header == "source_url":
        listing_id = directory_listing_key(raw_value)
        return listing_id, ""
    return raw_value, ""


def map_row(raw, mapping, defaults=None, keep_columns=(), *, run_id=None, row_number=None,
            source_slug="upload", content_sha256="", sheet_name=""):
    """Build only allow-listed intake fields; unknown input never mass-assigns SQL."""
    defaults = validate_defaults(defaults)
    values = {field: raw.get(header) for field, header in mapping.items()}
    raw_source_id = _text(values.get("source_id"))
    raw_listing_url = _text(raw.get("source_url"))
    source_id, listing_error = _directory_source_id(
        raw_source_id, source_slug=source_slug, mapped_header=mapping.get("source_id"),
        raw_listing_url=raw_listing_url,
    )
    country = _text(values.get("country"))
    region = _text(values.get("region")) or defaults.get("region", "")
    city = _text(values.get("city"))
    if source_slug == "directory":
        location = resolve_directory_location(
            raw, mapped_country=country, mapped_region=region, mapped_city=city,
        )
        country = location["country"]
        region = location["region"] or defaults.get("region", "")
        city = location["city"]

    payload = {
        "name": _text(values.get("name")),
        "domain": _text(values.get("domain")),
        "organization_type": _text(values.get("organization_type")) or defaults.get("organization_type", ""),
        "country": country,
        "region": region,
        "city": city,
        "members": _text(values.get("members")),
        "account_phone": _text(values.get("account_phone")),
        "linkedin_company_url": _text(values.get("linkedin_company_url")),
        "platform": _text(values.get("platform")) or defaults.get("platform", ""),
        "source_id": source_id,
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
    upload_attrs = {
        header: raw.get(header) for header in keep_columns if header in raw and not _blank(raw.get(header))
    }
    if source_slug == "directory":
        listing_url = raw_listing_url or (raw_source_id if raw_source_id.startswith(("https://", "http://")) else "")
        upload_attrs.update(directory_attributes(raw, members=payload["members"], listing_url=listing_url))
        if listing_error:
            payload["_directory_listing_error"] = listing_error
    else:
        listing_url = ""
    payload["_upload_attributes"] = upload_attrs
    payload["_upload_mapping"] = dict(mapping)
    payload["_upload_run_id"] = run_id
    payload["_upload_row_number"] = row_number
    payload["_upload_sheet_name"] = sheet_name
    payload["_upload_source_slug"] = source_slug
    if not payload["source_id"] and not listing_error and content_sha256 and row_number is not None:
        stable = "\0".join((source_slug, content_sha256, sheet_name, str(row_number)))
        payload["source_id"] = hashlib.sha256(stable.encode("utf-8")).hexdigest()
    payload["_file_upload"] = True
    if source_slug == "directory" and listing_url.startswith(("https://", "http://")):
        payload["source_url"] = listing_url
    elif payload["domain"]:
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
    if payload.get("_directory_listing_error"):
        return payload["_directory_listing_error"]
    if payload.get("_upload_source_slug") == "directory" and not name:
        return "Directory listing requires an organization name."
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
                 source_slug="upload", content_sha256="", sheet_name="", policy_reason=None, domain_blocked=None):
    """Return exclusive preview counts and per-row outcomes without writes."""
    counts = Counter()
    samples = defaultdict(list)
    annotated = {}
    first_by_identity = {}
    first_by_source_id = {}
    first_name_by_root = {}
    has_directory_source_id = source_slug == "directory" and bool(mapping.get("source_id"))
    filtered = 0
    total = 0
    for row_number, raw in rows:
        total += 1
        payload = map_row(raw, mapping, defaults, keep_columns, run_id=run_id, row_number=row_number,
                          source_slug=source_slug, content_sha256=content_sha256, sheet_name=sheet_name)
        reason = validation_reason(payload)
        identity = duplicate_key(payload) if not reason else None
        row_domain = organization_host(_text(payload.get("domain") or payload.get("website"))) if not reason else ""
        row_root = root_domain(row_domain) if row_domain else ""
        row_name = normalized_words(_text(payload.get("name"))) if not reason else ""
        explicit_id = payload.get("source_id") if (has_directory_source_id and not reason) else ""
        duplicate_of = first_by_identity.get(identity) if identity else None
        duplicate_reason = f"Duplicates organization identity on row {duplicate_of}." if duplicate_of is not None else ""
        if duplicate_of is None and explicit_id:
            duplicate_of = first_by_source_id.get(explicit_id)
            if duplicate_of is not None:
                duplicate_reason = f"Duplicates listing ID on row {duplicate_of}."
        subdomain_conflict = (
            duplicate_of is None
            and bool(row_root)
            and row_root in first_name_by_root
            and first_name_by_root[row_root] != row_name
        )
        if identity and identity not in first_by_identity:
            first_by_identity[identity] = row_number
        if explicit_id and explicit_id not in first_by_source_id:
            first_by_source_id[explicit_id] = row_number
        if row_root and row_root not in first_name_by_root:
            first_name_by_root[row_root] = row_name
        column_match = matches_filters(raw, filters)
        if policy_reason is None:
            if reason:
                category, detail = "invalid", reason
            elif duplicate_of is not None:
                category, detail = "duplicate", duplicate_reason
            else:
                result, detail = evaluator(payload)
                if result == "suppressed":
                    category = "suppressed"
                elif result in {"invalid", "review"}:
                    category = result
                elif subdomain_conflict:
                    category = "review"
                    detail = "The domain is shared with a differently named or ambiguous account."
                elif result == "unchanged" or "Matches an existing account" in detail:
                    category = "merge"
                else:
                    category = "new"
            selected = column_match
            if not column_match:
                filtered += 1
        else:
            if reason:
                category, detail, selected = "invalid", reason, False
            elif duplicate_of is not None:
                category, detail, selected = "duplicate", duplicate_reason, False
            else:
                domain = organization_host(_text(payload.get("domain") or payload.get("website")))
                if domain and domain_blocked and domain_blocked(domain):
                    category, detail, selected = "suppressed", "Domain is on the suppression list.", False
                else:
                    policy_detail = policy_reason(raw, payload)
                    if policy_detail or not column_match:
                        category = "filtered"
                        detail = policy_detail or "Does not match the current promotion filters."
                        selected = False
                        filtered += 1
                    else:
                        result, detail = evaluator(payload)
                        if result == "suppressed":
                            category = "suppressed"
                        elif result in {"invalid", "review"}:
                            category = result
                        elif subdomain_conflict:
                            category = "review"
                            detail = "The domain is shared with a differently named or ambiguous account."
                        elif result == "unchanged" or "Matches an existing account" in detail:
                            category = "merge"
                        else:
                            category = "new"
                        selected = category not in {"suppressed", "invalid", "review"}
        annotated[row_number] = (category, detail, selected)
        if category != "filtered":
            counts[category] += 1
        if len(samples[category]) < 3:
            samples[category].append({"row_number": row_number, "name": payload["name"],
                                      "detail": detail, "selected": selected})
    return {"total": total, "filtered": filtered, "counts": dict(counts), "samples": dict(samples),
            "rows": annotated}
