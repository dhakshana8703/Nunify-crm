"""Focused regression tests for Batch 3 R1/R2 audit fixes (A-1 collector, B-1, B-2, B-4, B-5)."""

import json
import os
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import worker
from app import create_app
from collector_store import SqlCollectorStore
from crm_core.collector_runner import run_collector_cycle
from crm_core.source_alerts import RecordingAlertSink
from crm_store import connect
from source_run_store import SqlSourceRuns, initialize as initialize_sources
from workflow_store import timestamp


class _PgSelectRecorder:
    dialect = "postgresql"

    def __init__(self, real_db):
        self.real_db = real_db
        self.statements = []

    def execute(self, sql, params=()):
        self.statements.append((sql, params))
        if "information_schema.tables" in sql:
            return self.real_db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", params,
            )
        return self.real_db.execute(sql.replace("FALSE", "0"), params)


class _SingleCollector:
    def __init__(self, records):
        self.records = records
        self.calls = 0

    def run(self, source_config, cursor):
        self.calls += 1
        return {
            "records": self.records,
            "new_cursor": {"partition_key": "US", "last_page": 1},
            "all_partitions_complete": True,
            "stats": {"pages_fetched": len(self.records), "errors": 0},
        }


class Batch3CollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "batch3.sqlite3"
        self.app = create_app(self.db_path, demo=True)
        self.app.config["SECRET_KEY"] = "batch3-secret"
        self.now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
        self.today = self.now.date()
        with closing(connect(self.db_path)) as db, db:
            initialize_sources(db)
            self.admin_id = db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]

    def tearDown(self):
        self.tmp.cleanup()

    def _new_run(self, db, slug="directory"):
        return db.execute(
            "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at) "
            "VALUES (?, 'fixture', 'manual', 'running', ?)",
            (slug, timestamp(self.now)),
        ).lastrowid

    def test_a1_collector_store_uses_boolean_safe_suppressed_default(self):
        with closing(connect(self.db_path)) as db, db:
            db.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, suppressed) "
                "VALUES ('a1c', 'Clean Org', 'clean-c.org', 'clean-c.org', 'Association', 0)"
            )
            run_id = self._new_run(db)
            rec = _PgSelectRecorder(db)
            store = SqlCollectorStore(rec)
            store.promote_or_stage_record(
                "directory", run_id, 1,
                {
                    "name": "Clean Org", "domain": "clean-c.org", "website": "https://clean-c.org",
                    "type": "National", "category": "professional", "member_count": "5000",
                },
                promotion_mode="automatic",
            )
            acct_select = next(s for s, _ in rec.statements if "FROM accounts a" in s and "suppressed" in s)
            self.assertNotIn("COALESCE(a.suppressed, 0)", acct_select)
            self.assertIn("COALESCE(a.suppressed, FALSE)", acct_select)

    def test_b1_worker_configures_offline_fixture_collector_and_alert_sink_safely(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CRM_COLLECTOR_FIXTURE_JSON", None)
            os.environ.pop("CRM_SOURCE_ALERT_MODE", None)
            self.assertEqual(worker.configured_collectors(), {})
            self.assertIsNone(worker.configured_alert_port())

        fixture_path = Path(self.tmp.name) / "dir_fixture.json"
        fixture_path.write_text(json.dumps({
            "partitions": {"US": [[{"source_id": "F-1", "name": "Fixture Assoc", "domain": "fixture-assoc.org",
                                    "source_url": "https://dir.example/f1", "collection_region": "US"}]]}
        }), encoding="utf-8")
        with patch.dict(os.environ, {
            "CRM_COLLECTOR_FIXTURE_JSON": str(fixture_path),
            "CRM_SOURCE_ALERT_MODE": "recording",
        }, clear=False):
            collectors = worker.configured_collectors()
            alert_port = worker.configured_alert_port()
            self.assertIn("directory", collectors)
            self.assertIsInstance(alert_port, RecordingAlertSink)

        with patch.dict(os.environ, {"CRM_SOURCE_ALERT_MODE": "smtp"}, clear=False):
            with self.assertRaises(ValueError):
                worker.configured_alert_port()

    def test_b2_collector_runs_extraction_validation_before_promotion(self):
        with closing(connect(self.db_path)) as db, db:
            run_id = self._new_run(db, slug="cvent")
            store = SqlCollectorStore(db)
            bad_record = {
                "source_id": "BAD-1",
                "source_url": "https://web.cvent.com/event/bad-1",
                "name": "Annual Summit",
                "organizer_company": "Event Team",
                "domain": "bad-evt.org",
                "start_date": "2035-06-01",
                "start_date_iso": "2035-06-01",
                "end_date": "2035-05-01",
            }
            out = store.promote_or_stage_record(
                "cvent", run_id, 1, bad_record, promotion_mode="automatic",
            )
            self.assertEqual(out["status"], "review")
            self.assertIsNone(out["account_id"])
            row = db.execute(
                "SELECT result, validation_flags FROM source_run_rows WHERE run_id = ? AND row_number = 1",
                (run_id,),
            ).fetchone()
            self.assertEqual(row["result"], "review")
            flags = json.loads(row["validation_flags"])
            self.assertTrue(len(flags) >= 1)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM accounts WHERE root_domain = 'bad-evt.org'").fetchone()[0], 0,
            )

    def test_b4_raw_pages_distinguishes_html_from_structured_payload_json(self):
        html = "<html><body><h1>Real Event HTML</h1></body></html>"
        with closing(connect(self.db_path)) as db, db:
            r1 = self._new_run(db, slug="directory")
            store = SqlCollectorStore(db)
            store.set_enabled("directory", True, self.now)
            run_collector_cycle(
                store,
                _SingleCollector([
                    {
                        "source_id": "H-1", "name": "HTML Org", "domain": "html-org.org",
                        "source_url": "https://dir.example/h1", "_raw_html": html,
                    },
                    {
                        "source_id": "J-1", "name": "JSON Org", "domain": "json-org.org",
                        "source_url": "https://dir.example/j1",
                    },
                ]),
                source_slug="directory", run_id=r1, source_config={}, observed_at=self.now, today=self.today,
            )
            pages = {r["url"]: dict(r) for r in SqlSourceRuns(db).raw_pages(r1)}
            self.assertEqual(pages["https://dir.example/h1"]["content"], html)
            self.assertEqual(pages["https://dir.example/h1"]["content_kind"], "html")
            self.assertEqual(pages["https://dir.example/j1"]["content_kind"], "payload_json")
            parsed = json.loads(pages["https://dir.example/j1"]["content"])
            self.assertEqual(parsed["source_id"], "J-1")

    def test_b5_sources_shows_collector_controls_when_saved_exports_disconnected(self):
        with patch.dict(os.environ, {"CRM_SOURCE_CONNECTORS": "none"}, clear=False):
            disconnected_app = create_app(self.db_path, demo=True)
            disconnected_app.config["SECRET_KEY"] = "batch3-secret"
            client = disconnected_app.test_client()
            with client.session_transaction() as sess:
                sess["user_id"] = self.admin_id
            resp = client.get("/sources")
            self.assertEqual(resp.status_code, 200)
            body = resp.get_data(as_text=True)
            self.assertIn("Saved export disconnected", body)
            self.assertIn("Collector settings", body)
            self.assertIn("Enable collector", body)
            self.assertNotIn("Run incremental", body)


if __name__ == "__main__":
    unittest.main()
