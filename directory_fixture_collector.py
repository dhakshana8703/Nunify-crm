"""Offline fixture adapter implementing CollectorPort for R4-08 testing and demos.

Performs zero network requests and makes zero assumptions about stakeholder decisions
D1 (live email gate) or D2 (live recently-updated endpoint).
"""

from __future__ import annotations

import random
import time
from typing import Callable, Mapping

from crm_core.directory_collector import (
    DEFAULT_DELAY_MAX_SECONDS,
    DEFAULT_DELAY_MIN_SECONDS,
    CollectorCursor,
    parse_directory_listing_html,
    validate_delay_range,
)


class FixtureDirectoryCollector:
    """Deterministic CollectorPort backed by local HTML strings or record dicts."""

    def __init__(
        self,
        partitions: Mapping[str, list[list[Mapping[str, object] | str]]] | None = None,
        *,
        sleeper: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
        fail_after_pages: int | None = None,
        default_partition_regions: Mapping[str, str] | None = None,
    ) -> None:
        self._partitions = {k: list(v) for k, v in (partitions or {}).items()}
        self._sleeper = sleeper if sleeper is not None else time.sleep
        self._rng = rng if rng is not None else random.Random(0)
        self._fail_after_pages = fail_after_pages
        self._partition_regions = dict(default_partition_regions or {})
        self.delays_used: list[float] = []

    def run(self, source_config: Mapping[str, object], cursor: Mapping[str, object]) -> dict:
        delay_min, delay_max = validate_delay_range(
            source_config.get("delay_min_seconds", DEFAULT_DELAY_MIN_SECONDS),
            source_config.get("delay_max_seconds", DEFAULT_DELAY_MAX_SECONDS),
        )
        cur = CollectorCursor.from_dict(cursor)
        mode = cur.mode
        partition_names = sorted(self._partitions)
        if not partition_names:
            return {
                "records": [],
                "new_cursor": cur.to_dict(),
                "all_partitions_complete": mode == "full",
                "stats": {"pages_fetched": 0, "errors": 0, "mode": mode},
            }

        start_idx = 0
        if cur.partition_key and cur.partition_key in partition_names:
            start_idx = partition_names.index(cur.partition_key)

        records: list[dict[str, object]] = []
        pages_fetched = 0
        watermark = cur.last_updated_watermark
        latest_watermark = watermark
        last_partition = cur.partition_key or partition_names[start_idx]
        last_page = cur.last_page
        interrupted = False

        for p_idx in range(start_idx, len(partition_names)):
            partition_key = partition_names[p_idx]
            pages = self._partitions[partition_key]
            resume_page = cur.last_page if (p_idx == start_idx and cur.partition_key == partition_key) else 0
            for page_num in range(resume_page + 1, len(pages) + 1):
                if pages_fetched > 0:
                    delay = self._rng.uniform(delay_min, delay_max)
                    self.delays_used.append(delay)
                    self._sleeper(delay)
                for item_idx, item in enumerate(pages[page_num - 1], 1):
                    rec = self._coerce_record(partition_key, page_num, item_idx, item)
                    updated = str(rec.get("last_updated") or "")
                    # In incremental mode, skip items older than the saved watermark when both exist.
                    if mode == "incremental" and watermark and updated and updated <= watermark:
                        continue
                    if updated and updated > latest_watermark:
                        latest_watermark = updated
                    records.append(rec)
                pages_fetched += 1
                last_partition = partition_key
                last_page = page_num
                if self._fail_after_pages is not None and pages_fetched >= self._fail_after_pages:
                    interrupted = True
                    break
            if interrupted:
                break

        all_complete = (mode == "full" and not interrupted)
        if not interrupted:
            # Completed sweep across all configured fixture partitions.
            next_cursor = CollectorCursor(
                mode=mode,
                partition_key="",
                last_page=0,
                last_updated_watermark=latest_watermark,
                last_full_run_at=cur.last_full_run_at,
            )
        else:
            next_cursor = CollectorCursor(
                mode=mode,
                partition_key=last_partition,
                last_page=last_page,
                last_updated_watermark=latest_watermark,
                last_full_run_at=cur.last_full_run_at,
            )

        payload = {
            "records": records,
            "new_cursor": next_cursor.to_dict(),
            "all_partitions_complete": all_complete,
            "stats": {
                "pages_fetched": pages_fetched,
                "errors": 1 if interrupted else 0,
                "mode": mode,
                "interrupted": interrupted,
            },
        }
        if interrupted:
            payload["interrupted"] = True
            payload["error"] = f"Fixture collector interrupted after page {last_page} in partition {last_partition}."
        return payload

    def _coerce_record(
        self,
        partition_key: str,
        page_num: int,
        item_idx: int,
        item: Mapping[str, object] | str,
    ) -> dict[str, object]:
        region_hint = self._partition_regions.get(partition_key, "")
        if isinstance(item, str):
            url = f"https://directory.fixture.invalid/{partition_key}/p{page_num}/i{item_idx}"
            parsed = parse_directory_listing_html(
                item,
                url,
                state_code=partition_key if len(partition_key) == 2 else "",
                partition_region=region_hint,
            )
            parsed["source_id"] = f"{partition_key}-{page_num}-{item_idx}"
            parsed["_raw_html"] = item
            return parsed
        rec = dict(item)
        if not rec.get("source_id"):
            rec["source_id"] = str(rec.get("source_url") or f"{partition_key}-{page_num}-{item_idx}")
        if not rec.get("collection_region"):
            from crm_core.directory_collector import classify_collection_region

            rec["collection_region"] = classify_collection_region(
                str(rec.get("state_code") or (partition_key if len(partition_key) == 2 else "")),
                address=str(rec.get("address") or ""),
                partition_region=region_hint,
            )
        return rec
