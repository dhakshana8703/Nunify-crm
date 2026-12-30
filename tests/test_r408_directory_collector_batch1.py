"""Offline unit tests for R4-08 Batch 1 pure collector helpers and additive schema."""

import shutil
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from crm_core.directory_collector import (
    ALL_SCRAPER_FIELDS,
    DEFAULT_DELAY_MAX_SECONDS,
    DEFAULT_DELAY_MIN_SECONDS,
    DEFAULT_PROMOTION_MODE,
    CollectorCursor,
    advance_cursor,
    classify_collection_region,
    compute_gone_updates,
    evaluate_listing_delta,
    listing_content_hash,
    parse_directory_listing_html,
    reset_cursor_for_full_refresh,
    validate_delay_range,
)
from crm_store import connect
from source_run_store import initialize as init_source_runs
from workflow_store import transaction


SAMPLE_HTML = """
<html><body>
  <h1>Northstar Medical Association</h1>
  <dl>
    <dt>Type</dt><dd>National</dd>
    <dt>Category</dt><dd>Medical</dd>
    <dt>Conventions/Events</dt><dd>Annual Meeting</dd>
    <dt>Members</dt><dd>20,000-29,999</dd>
    <dt>Year Founded</dt><dd>1954</dd>
    <dt>Staff Count</dt><dd>45</dd>
    <dt>Budget Range</dt><dd>$5M-$10M</dd>
    <dt>Last Updated</dt><dd>2026-12-01</dd>
    <dt>Address</dt><dd>123 Main St, Chicago, IL 60601, US</dd>
    <dt>Contact Person</dt><dd>Jane Doe</dd>
    <dt>Contact Title</dt><dd>Executive Director</dd>
    <dt>Phone</dt><dd>+1-555-0101</dd>
    <dt>Fax</dt><dd>+1-555-0199</dd>
    <dt>Website</dt><dd><a href="https://northstar-med.example">northstar-med.example</a></dd>
  </dl>
</body></html>
"""


class R408DirectoryCollectorBatch1Test(unittest.TestCase):
    def test_defaults_and_delay_validation(self):
        self.assertEqual(DEFAULT_PROMOTION_MODE, "preview")
        self.assertEqual((DEFAULT_DELAY_MIN_SECONDS, DEFAULT_DELAY_MAX_SECONDS), (2.0, 5.0))
        self.assertEqual(validate_delay_range(2, 5), (2.0, 5.0))
        with self.assertRaises(ValueError):
            validate_delay_range(5, 2)
        with self.assertRaises(ValueError):
            validate_delay_range(-1, 2)
        with self.assertRaises(ValueError):
            validate_delay_range(1, 61)

    def test_parses_all_17_fields_including_fax_and_region_tag(self):
        rec = parse_directory_listing_html(
            SAMPLE_HTML,
            "https://directory.example/listing/123",
            state_code="IL",
        )
        for field in ALL_SCRAPER_FIELDS:
            self.assertIn(field, rec)
        self.assertEqual(rec["fax"], "+1-555-0199")
        self.assertEqual(rec["year_founded"], "1954")
        self.assertEqual(rec["staff_count"], "45")
        self.assertEqual(rec["budget_range"], "$5M-$10M")
        self.assertEqual(rec["website"], "https://northstar-med.example")
        self.assertEqual(rec["collection_region"], "US")

        self.assertEqual(classify_collection_region("ON"), "Canada")
        self.assertEqual(classify_collection_region("", partition_region="International"), "International")
        self.assertEqual(classify_collection_region("", address="12 Fleet St, London, UK"), "International")

    def test_content_hash_delta_and_cursor_helpers(self):
        rec = parse_directory_listing_html(SAMPLE_HTML, "https://directory.example/1", state_code="IL")
        h1 = listing_content_hash(rec)
        h2 = listing_content_hash({**rec, "fax": "+1-555-0200"})
        self.assertEqual(evaluate_listing_delta(None, h1), "new")
        self.assertEqual(evaluate_listing_delta(h1, h1), "unchanged")
        self.assertEqual(evaluate_listing_delta(h1, h2), "changed")

        c = advance_cursor(CollectorCursor(), partition_key="IL", page=3, watermark="2026-12-01")
        self.assertEqual((c.partition_key, c.last_page, c.last_updated_watermark), ("IL", 3, "2026-12-01"))
        full = reset_cursor_for_full_refresh(c)
        self.assertEqual((full.mode, full.partition_key, full.last_page), ("full", "", 0))

    def test_gone_counts_only_on_completed_full_refreshes(self):
        existing = {"a": {"missing_runs": 2, "status": "active"}, "b": {"missing_runs": 0, "status": "active"}}
        # Incremental or incomplete runs never increment missing_runs.
        inc = compute_gone_updates(existing, {"b"}, mode="incremental", run_state="complete", all_partitions_complete=True)
        self.assertNotIn("a", inc)
        self.assertEqual(inc["b"], {"missing_runs": 0, "status": "active"})
        partial_parts = compute_gone_updates(existing, set(), mode="full", run_state="complete", all_partitions_complete=False)
        self.assertEqual(partial_parts, {})
        failed = compute_gone_updates(existing, set(), mode="full", run_state="failed", all_partitions_complete=True)
        self.assertEqual(failed, {})
        # Completed full refresh marks 'a' gone on miss #3.
        full = compute_gone_updates(existing, {"b"}, mode="full", run_state="complete", all_partitions_complete=True)
        self.assertEqual(full["a"], {"missing_runs": 3, "status": "gone"})
        self.assertEqual(full["b"], {"missing_runs": 0, "status": "active"})

    def test_additive_r408_schema_and_zero_records_check(self):
        base = Path(__file__).resolve().parents[1] / "instance" / f"r408-schema-{uuid4().hex[:8]}"
        base.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, base, True)
        db = base / "schema.sqlite3"
        from app import create_app
        create_app(db, demo=True)
        with closing(connect(db)) as conn:
            init_source_runs(conn)  # idempotent repeat
            with transaction(conn):
                conn.execute(
                    "INSERT OR IGNORE INTO ingest_sources(slug, name, adapter) VALUES ('directory', 'Directory of Associations', 'directory')",
                )
                conn.execute(
                    "INSERT INTO source_collector_state(source_slug, enabled, delay_min_seconds, delay_max_seconds, cursor_json, updated_at) "
                    "VALUES ('directory', 0, 2.0, 5.0, '{}', '2026-12-30T00:00:00+00:00')",
                )
                conn.execute(
                    "INSERT INTO source_listing_state(source_slug, source_id, content_hash, last_updated_text, last_seen_run_id, missing_runs, status, collection_region) "
                    "VALUES ('directory', 'L-1', 'abc', '2026-12-01', NULL, 0, 'active', 'US')",
                )
                conn.execute(
                    "INSERT INTO source_health_events(source_slug, run_id, kind, message, occurred_at) "
                    "VALUES ('directory', NULL, 'zero_records', 'No rows returned', '2026-12-30T00:00:00+00:00')",
                )
            row = conn.execute("SELECT status, collection_region FROM source_listing_state WHERE source_id = 'L-1'").fetchone()
            self.assertEqual(tuple(row), ("active", "US"))
            kind = conn.execute("SELECT kind FROM source_health_events").fetchone()[0]
            self.assertEqual(kind, "zero_records")


if __name__ == "__main__":
    unittest.main()
