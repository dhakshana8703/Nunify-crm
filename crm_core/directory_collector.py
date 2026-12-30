"""Pure R4-08 Directory of Associations collector helpers and port (zero HTTP/SQL/Flask).

Product decisions applied (2026-12-30):
- D3: Collect all regions (US, Canada, and International), tagging each staged listing
  with explicit ``collection_region``.
- D5: Default promotion mode is ``preview`` (Admin manually approves before accounts
  are created or qualification crawls are queued).
- Preserves all 17 fields emitted by the external scraper, including ``fax``.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Mapping, Protocol

from crm_core.directory_fields import _CA_PROVINCES, _US_STATES


ALL_SCRAPER_FIELDS: tuple[str, ...] = (
    "state_code",
    "name",
    "type",
    "category",
    "conventions_events",
    "member_count",
    "year_founded",
    "staff_count",
    "budget_range",
    "last_updated",
    "address",
    "contact_person",
    "contact_title",
    "phone",
    "fax",
    "website",
    "source_url",
)

COLLECTION_REGIONS: tuple[str, ...] = ("US", "Canada", "International")
DEFAULT_DELAY_MIN_SECONDS = 2.0
DEFAULT_DELAY_MAX_SECONDS = 5.0
DEFAULT_PROMOTION_MODE = "preview"
MAX_GONE_MISSING_RUNS = 3

_LABEL_MAP: dict[str, str] = {
    "type": "type",
    "category": "category",
    "conventions/events": "conventions_events",
    "conventions / events": "conventions_events",
    "conventions": "conventions_events",
    "events": "conventions_events",
    "members": "member_count",
    "member count": "member_count",
    "founded": "year_founded",
    "year founded": "year_founded",
    "staff": "staff_count",
    "staff count": "staff_count",
    "budget": "budget_range",
    "budget range": "budget_range",
    "last updated": "last_updated",
    "updated": "last_updated",
    "address": "address",
    "contact": "contact_person",
    "contact person": "contact_person",
    "title": "contact_title",
    "contact title": "contact_title",
    "phone": "phone",
    "telephone": "phone",
    "fax": "fax",
    "website": "website",
    "url": "website",
}


class CollectorPort(Protocol):
    """Standard R1-13 built-in collector boundary."""

    def run(self, source_config: Mapping[str, object], cursor: Mapping[str, object]) -> dict: ...


@dataclass(frozen=True)
class CollectorCursor:
    mode: str = "incremental"
    partition_key: str = ""
    last_page: int = 0
    last_updated_watermark: str = ""
    last_full_run_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "partition_key": self.partition_key,
            "last_page": self.last_page,
            "last_updated_watermark": self.last_updated_watermark,
            "last_full_run_at": self.last_full_run_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object] | None) -> "CollectorCursor":
        if not isinstance(raw, Mapping):
            return cls()
        mode = str(raw.get("mode") or "incremental")
        if mode not in {"incremental", "full"}:
            mode = "incremental"
        try:
            last_page = max(0, int(raw.get("last_page") or 0))
        except (TypeError, ValueError):
            last_page = 0
        return cls(
            mode=mode,
            partition_key=str(raw.get("partition_key") or ""),
            last_page=last_page,
            last_updated_watermark=str(raw.get("last_updated_watermark") or ""),
            last_full_run_at=str(raw.get("last_full_run_at") or ""),
        )


def validate_delay_range(delay_min: object, delay_max: object) -> tuple[float, float]:
    """Validate configurable random request delay bounds (defaults 2.0-5.0s)."""
    try:
        low = float(delay_min)
        high = float(delay_max)
    except (TypeError, ValueError) as exc:
        raise ValueError("Enter numeric delay bounds in seconds.") from exc
    if low < 0 or high < low or high > 60:
        raise ValueError("Delay bounds must satisfy 0 <= min <= max <= 60 seconds.")
    return low, high


def classify_collection_region(
    state_code: str = "",
    *,
    address: str = "",
    country: str = "",
    partition_region: str = "",
) -> str:
    """Tag collected Directory records as US, Canada, or International (D3)."""
    hint = (partition_region or "").strip()
    if hint in COLLECTION_REGIONS:
        return hint
    hint_low = hint.casefold()
    if hint_low in {"usa", "united states", "us"}:
        return "US"
    if hint_low in {"ca", "can", "canada"}:
        return "Canada"
    if hint_low in {"intl", "international", "non-us", "foreign"}:
        return "International"

    code = (state_code or "").strip().upper()
    if code in _US_STATES:
        return "US"
    if code in _CA_PROVINCES:
        return "Canada"

    country_low = (country or "").strip().casefold()
    if country_low in {"us", "usa", "united states", "united states of america"}:
        return "US"
    if country_low in {"ca", "can", "canada"}:
        return "Canada"

    addr = (address or "").strip()
    if addr:
        if re.search(r",\s*(?:US|USA|United States)\s*$", addr, re.IGNORECASE):
            return "US"
        if re.search(r",\s*(?:CA|Canada)\s*$", addr, re.IGNORECASE):
            return "Canada"
    return "International"


def _normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip()


class _DetailHTMLParser(HTMLParser):
    """Minimal dependency-free parser for synthetic and captured Directory detail pages."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.heading = ""
        self._in_h1 = False
        self._in_label = False
        self._in_value = False
        self._current_label = ""
        self._current_value_parts: list[str] = []
        self.pairs: list[tuple[str, str]] = []
        self.website = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "h1":
            self._in_h1 = True
        elif tag in {"dt", "th"}:
            self._in_label = True
            self._current_label = ""
        elif tag in {"dd", "td"} and self._current_label:
            self._in_value = True
            self._current_value_parts = []
        elif tag == "a" and self._in_value and attr_map.get("href", "").startswith(("http://", "https://")):
            if _LABEL_MAP.get(self._current_label.casefold().rstrip(":")) == "website":
                self.website = attr_map["href"].strip()

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self.heading += data
        elif self._in_label:
            self._current_label += data
        elif self._in_value:
            self._current_value_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "h1":
            self._in_h1 = False
        elif tag in {"dt", "th"}:
            self._in_label = False
            self._current_label = _normalize_space(self._current_label)
        elif tag in {"dd", "td"} and self._in_value:
            self._in_value = False
            value = _normalize_space(" ".join(self._current_value_parts))
            if self._current_label:
                self.pairs.append((self._current_label, value))
                self._current_label = ""
                self._current_value_parts = []


def parse_directory_listing_html(
    html: str,
    source_url: str,
    *,
    state_code: str = "",
    partition_region: str = "",
) -> dict[str, str]:
    """Parse one Directory detail HTML document preserving all 17 scraper fields + collection_region."""
    parser = _DetailHTMLParser()
    parser.feed(html or "")
    record: dict[str, str] = {field: "" for field in ALL_SCRAPER_FIELDS}
    record["state_code"] = (state_code or "").strip().upper()
    record["name"] = _normalize_space(parser.heading)
    record["source_url"] = (source_url or "").strip()
    if parser.website:
        record["website"] = parser.website

    for raw_label, raw_value in parser.pairs:
        key = _LABEL_MAP.get(raw_label.casefold().rstrip(":"))
        if key and raw_value and not record[key]:
            record[key] = raw_value

    record["collection_region"] = classify_collection_region(
        record["state_code"],
        address=record["address"],
        partition_region=partition_region,
    )
    return record


def listing_content_hash(record: Mapping[str, object]) -> str:
    """Stable SHA-256 hash across all 17 canonical fields plus collection_region."""
    canonical = {
        field: _normalize_space(str(record.get(field) or ""))
        for field in (*ALL_SCRAPER_FIELDS, "collection_region")
    }
    return hashlib.sha256(
        json.dumps(canonical, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def evaluate_listing_delta(previous_hash: str | None, new_hash: str) -> str:
    """Classify a listing snapshot as new, changed, or unchanged."""
    if not previous_hash:
        return "new"
    return "unchanged" if previous_hash == new_hash else "changed"


def advance_cursor(
    cursor: CollectorCursor,
    *,
    partition_key: str,
    page: int,
    watermark: str = "",
) -> CollectorCursor:
    """Return the updated checkpoint after persisting one completed page."""
    return CollectorCursor(
        mode=cursor.mode,
        partition_key=partition_key,
        last_page=max(0, int(page)),
        last_updated_watermark=watermark or cursor.last_updated_watermark,
        last_full_run_at=cursor.last_full_run_at,
    )


def reset_cursor_for_full_refresh(cursor: CollectorCursor) -> CollectorCursor:
    """Explicit full refresh starts cleanly from partition '', page 0."""
    return CollectorCursor(
        mode="full",
        partition_key="",
        last_page=0,
        last_updated_watermark=cursor.last_updated_watermark,
        last_full_run_at=cursor.last_full_run_at,
    )


def compute_gone_updates(
    existing_states: Mapping[str, Mapping[str, object]],
    seen_ids: set[str],
    *,
    mode: str,
    run_state: str,
    all_partitions_complete: bool,
) -> dict[str, dict[str, object]]:
    """Compute missing_runs/status transitions; ``gone`` increments ONLY on completed full refreshes."""
    updates: dict[str, dict[str, object]] = {}
    qualifies_for_missing = (
        mode == "full"
        and run_state in {"complete", "partial"}
        and bool(all_partitions_complete)
    )
    for source_id, state in existing_states.items():
        if source_id in seen_ids:
            updates[source_id] = {"missing_runs": 0, "status": "active"}
        elif qualifies_for_missing:
            missed = int(state.get("missing_runs") or 0) + 1
            updates[source_id] = {
                "missing_runs": missed,
                "status": "gone" if missed >= MAX_GONE_MISSING_RUNS else "active",
            }
    return updates
