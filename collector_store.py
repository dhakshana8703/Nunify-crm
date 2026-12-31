"""SQL persistence adapter for R1-13 collector cycles, cursors, listing presence, and event tasks."""

import json

from crm_core.ingest import evaluate_intake
from ingest_store import SourceStore
from source_run_store import SqlSourceRuns
from workflow_store import timestamp


SYSTEM_ACTOR_EMAIL = "source-collector@nunify.invalid"


class SqlCollectorStore:
    def __init__(self, connection):
        self.connection = connection
        self.runs = SqlSourceRuns(connection)
        self.intake = SourceStore(connection)

    def collector_state(self, source_slug):
        row = self.connection.execute(
            "SELECT enabled, delay_min_seconds, delay_max_seconds, cursor_json FROM source_collector_state WHERE source_slug = ?",
            (source_slug,),
        ).fetchone()
        if row is None:
            return {"enabled": False, "delay_min_seconds": 2.0, "delay_max_seconds": 5.0, "cursor": {}}
        return {
            "enabled": bool(row["enabled"]),
            "delay_min_seconds": float(row["delay_min_seconds"]),
            "delay_max_seconds": float(row["delay_max_seconds"]),
            "cursor": json.loads(row["cursor_json"] or "{}"),
        }

    def set_enabled(self, source_slug, enabled, observed_at):
        at = timestamp(observed_at)
        self.connection.execute(
            """INSERT INTO source_collector_state(source_slug, enabled, cursor_json, updated_at)
               VALUES (?, ?, '{}', ?)
               ON CONFLICT(source_slug) DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at""",
            (source_slug, 1 if enabled else 0, at),
        )

    def save_collector_cursor(self, source_slug, cursor, observed_at):
        at = timestamp(observed_at)
        self.connection.execute(
            """INSERT INTO source_collector_state(source_slug, enabled, cursor_json, updated_at)
               VALUES (?, 0, ?, ?)
               ON CONFLICT(source_slug) DO UPDATE SET cursor_json = excluded.cursor_json, updated_at = excluded.updated_at""",
            (source_slug, json.dumps(cursor, sort_keys=True), at),
        )

    def listing_states(self, source_slug):
        return {
            row["source_id"]: dict(row)
            for row in self.connection.execute(
                "SELECT source_id, content_hash, missing_runs, status, collection_region "
                "FROM source_listing_state WHERE source_slug = ?",
                (source_slug,),
            ).fetchall()
        }

    def upsert_listing_state(self, *, source_slug, source_id, content_hash, last_updated_text, run_id, collection_region):
        self.connection.execute(
            """INSERT INTO source_listing_state
               (source_slug, source_id, content_hash, last_updated_text, last_seen_run_id, missing_runs, status, collection_region)
               VALUES (?, ?, ?, ?, ?, 0, 'active', ?)
               ON CONFLICT(source_slug, source_id) DO UPDATE SET
                   content_hash = excluded.content_hash,
                   last_updated_text = excluded.last_updated_text,
                   last_seen_run_id = excluded.last_seen_run_id,
                   missing_runs = 0,
                   status = 'active',
                   collection_region = excluded.collection_region""",
            (source_slug, source_id, content_hash, last_updated_text, run_id, collection_region),
        )

    def update_listing_presence(self, source_slug, source_id, missing_runs, status):
        self.connection.execute(
            "UPDATE source_listing_state SET missing_runs = ?, status = ? WHERE source_slug = ? AND source_id = ?",
            (missing_runs, status, source_slug, source_id),
        )

    def save_raw_page(self, run_id, url, content, fetched_at):
        return self.runs.save_raw_page(run_id, url, content, fetched_at)

    def record_health_event(self, source_slug, run_id, kind, message, occurred_at):
        self.connection.execute(
            "INSERT INTO source_health_events(source_slug, run_id, kind, message, occurred_at) VALUES (?, ?, ?, ?, ?)",
            (source_slug, run_id, kind, message, timestamp(occurred_at)),
        )

    def record_run_metrics(self, run_id, *, pages_fetched=None, accounts_new=None, accounts_merged=None, errors=None):
        self.runs.record_run_metrics(
            run_id, pages_fetched=pages_fetched, accounts_new=accounts_new,
            accounts_merged=accounts_merged, errors=errors,
        )

    def recent_completed_counts(self, source_slug, exclude_run_id):
        rows = self.connection.execute(
            """SELECT (SELECT COUNT(*) FROM source_run_rows WHERE run_id = r.id) AS total
               FROM source_runs r
               WHERE r.source_slug = ? AND r.id != ? AND r.state IN ('complete', 'partial')
               ORDER BY r.id DESC LIMIT 5""",
            (source_slug, exclude_run_id),
        ).fetchall()
        return [int(r["total"] or 0) for r in rows]

    def finish_run(self, run_id, state, observed_at, *, error=None):
        self.connection.execute(
            "UPDATE source_runs SET state = ?, finished_at = ?, lease_until = NULL, error = ? WHERE id = ?",
            (state, timestamp(observed_at), error, run_id),
        )

    def promote_or_stage_record(self, source_slug, run_id, row_number, record):
        payload = json.dumps(record, sort_keys=True)
        result, detail = evaluate_intake(self.intake, source_slug, record)
        self.connection.execute(
            """INSERT INTO source_run_rows(run_id, row_number, payload_json, result, detail)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(run_id, row_number) DO UPDATE SET
                   payload_json = excluded.payload_json,
                   result = excluded.result,
                   detail = excluded.detail""",
            (run_id, row_number, payload, result, detail),
        )
        status = "created" if (result == "imported" and str(detail or "").startswith("Created")) else (
            "merged" if result == "imported" else result
        )
        account_id = owner_id = None
        owner_tz = "UTC"
        suppressed = (result == "suppressed")
        if result in {"imported", "unchanged"} and record.get("domain"):
            from organization_identity import root_domain

            rd = root_domain(record["domain"])
            if rd:
                acct = self.connection.execute(
                    """SELECT a.id, COALESCE(a.suppressed, 0) AS suppressed, w.owner_id, u.timezone
                       FROM accounts a
                       LEFT JOIN account_work w ON w.account_id = a.id
                       LEFT JOIN users u ON u.id = w.owner_id
                       WHERE a.root_domain = ? AND a.deleted_at IS NULL
                       AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)""",
                    (rd,),
                ).fetchone()
                if acct:
                    account_id = acct["id"]
                    suppressed = suppressed or bool(acct["suppressed"])
                    owner_id = acct["owner_id"]
                    owner_tz = acct["timezone"] or "UTC"
        return {
            "status": status,
            "account_id": account_id,
            "owner_id": owner_id,
            "owner_timezone": owner_tz,
            "suppressed": suppressed,
        }

    def _system_actor_id(self):
        row = self.connection.execute("SELECT id FROM users WHERE email = ?", (SYSTEM_ACTOR_EMAIL,)).fetchone()
        if row:
            return row["id"]
        cur = self.connection.execute(
            "INSERT INTO users(name, email, role, active, timezone, password_hash, daily_unlock_quota) "
            "VALUES ('Source Collector', ?, 'admin', 0, 'UTC', '', 0)",
            (SYSTEM_ACTOR_EMAIL,),
        )
        return cur.lastrowid

    def task_exists(self, request_key):
        return self.connection.execute(
            "SELECT 1 FROM tasks WHERE request_key = ? LIMIT 1", (request_key,),
        ).fetchone() is not None

    def create_event_task(self, *, account_id, owner_id, request_key, title, due_on, due_at, created_at):
        actor_id = self._system_actor_id()
        self.connection.execute(
            """INSERT INTO tasks(account_id, owner_id, created_by, title, kind, due_on, due_at, created_at, status, request_key, note)
               VALUES (?, ?, ?, ?, 'research', ?, ?, ?, 'open', ?, 'Created by scheduled source event trigger.')""",
            (account_id, owner_id, actor_id, title, due_on, due_at, timestamp(created_at), request_key),
        )
