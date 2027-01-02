"""SQL persistence and read projections for source registrations and staged runs."""

import hashlib
import json

from workflow_store import audit, timestamp, transaction


SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_sources (
    slug TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    adapter TEXT NOT NULL CHECK (adapter IN ('cvent', 'directory', 'upload', 'external')),
    schedule_days INTEGER CHECK (schedule_days BETWEEN 1 AND 365),
    next_run_at TEXT,
    key_hash TEXT
);
CREATE TABLE IF NOT EXISTS source_runs (
    id INTEGER PRIMARY KEY,
    source_slug TEXT NOT NULL REFERENCES ingest_sources(slug),
    input_name TEXT NOT NULL,
    trigger TEXT NOT NULL CHECK (trigger IN ('manual', 'scheduled', 'upload', 'api')),
    state TEXT NOT NULL CHECK (state IN ('ready', 'queued', 'running', 'complete', 'partial', 'failed')),
    queued_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    lease_until TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    retry_after TEXT,
    error TEXT,
    request_key TEXT,
    request_hash TEXT,
    pages_fetched INTEGER,
    accounts_new INTEGER,
    accounts_merged INTEGER,
    errors INTEGER,
    UNIQUE (source_slug, request_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS source_run_one_active ON source_runs(source_slug)
    WHERE state IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS raw_pages (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES source_runs(id),
    url TEXT NOT NULL,
    content TEXT NOT NULL,
    content_kind TEXT NOT NULL DEFAULT 'payload_json' CHECK (content_kind IN ('html', 'payload_json', 'text')),
    content_hash TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    UNIQUE (run_id, url)
);
CREATE TABLE IF NOT EXISTS source_run_rows (
    run_id INTEGER NOT NULL REFERENCES source_runs(id),
    row_number INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    validation_flags TEXT NOT NULL DEFAULT '[]',
    result TEXT NOT NULL DEFAULT 'staged'
        CHECK (result IN ('staged', 'imported', 'unchanged', 'review', 'suppressed', 'invalid')),
    detail TEXT,
    deleted_at TEXT,
    PRIMARY KEY (run_id, row_number)
);
CREATE TABLE IF NOT EXISTS imported_source_evidence (
    id INTEGER PRIMARY KEY,
    source_slug TEXT NOT NULL REFERENCES ingest_sources(slug),
    external_id TEXT NOT NULL,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    source_url TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    first_seen_at TEXT,
    payload_json TEXT NOT NULL,
    UNIQUE (source_slug, external_id)
);
CREATE INDEX IF NOT EXISTS imported_source_account ON imported_source_evidence(account_id);
CREATE TABLE IF NOT EXISTS saved_export_runs (
    run_id INTEGER PRIMARY KEY REFERENCES source_runs(id),
    policy_json TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'preview' CHECK (phase IN ('preview', 'promote')),
    last_row INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS source_schedules (
    source_slug TEXT PRIMARY KEY REFERENCES ingest_sources(slug),
    cadence TEXT NOT NULL CHECK (cadence IN ('daily', 'weekly', 'monthly')),
    timezone TEXT NOT NULL,
    local_time TEXT NOT NULL,
    schedule_day INTEGER
);
CREATE TABLE IF NOT EXISTS source_promotion_policies (
    source_slug TEXT PRIMARY KEY REFERENCES ingest_sources(slug),
    policy_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_health_events (
    id INTEGER PRIMARY KEY,
    source_slug TEXT NOT NULL REFERENCES ingest_sources(slug),
    run_id INTEGER REFERENCES source_runs(id),
    kind TEXT NOT NULL CHECK (kind IN ('skipped', 'failed', 'low_yield', 'zero_records')),
    message TEXT NOT NULL,
    occurred_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_collector_state (
    source_slug TEXT PRIMARY KEY REFERENCES ingest_sources(slug),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    delay_min_seconds REAL NOT NULL DEFAULT 2.0,
    delay_max_seconds REAL NOT NULL DEFAULT 5.0,
    cursor_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_listing_state (
    source_slug TEXT NOT NULL REFERENCES ingest_sources(slug),
    source_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    last_updated_text TEXT NOT NULL DEFAULT '',
    last_seen_run_id INTEGER REFERENCES source_runs(id),
    missing_runs INTEGER NOT NULL DEFAULT 0 CHECK (missing_runs >= 0),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'gone')),
    collection_region TEXT NOT NULL DEFAULT 'International'
        CHECK (collection_region IN ('US', 'Canada', 'International')),
    PRIMARY KEY (source_slug, source_id)
);
INSERT OR IGNORE INTO ingest_sources (slug, name, adapter) VALUES
    ('cvent', 'Cvent', 'cvent'),
    ('directory', 'Directory of Associations', 'directory'),
    ('upload', 'File uploads', 'upload');
"""


def initialize(connection):
    from file_upload_store import initialize as initialize_file_upload
    from source_review_store import initialize as initialize_review

    if getattr(connection, "dialect", "sqlite") == "sqlite":
        with transaction(connection):
            if connection.execute("""
                SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'directory_import_runs'
            """).fetchone():
                connection.execute("ALTER TABLE directory_import_runs RENAME TO saved_export_runs")
    connection.executescript(SCHEMA)
    with transaction(connection):
        columns = {row[1] for row in connection.execute("PRAGMA table_info(source_runs)")}
        if "retry_count" not in columns:
            connection.execute("ALTER TABLE source_runs ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
        if "retry_after" not in columns:
            connection.execute("ALTER TABLE source_runs ADD COLUMN retry_after TEXT")
        for extra_col in ("pages_fetched", "accounts_new", "accounts_merged", "errors"):
            if extra_col not in columns:
                connection.execute(f"ALTER TABLE source_runs ADD COLUMN {extra_col} INTEGER")
        row_columns = {row[1] for row in connection.execute("PRAGMA table_info(source_run_rows)")}
        if "validation_flags" not in row_columns:
            connection.execute("ALTER TABLE source_run_rows ADD COLUMN validation_flags TEXT NOT NULL DEFAULT '[]'")
        if "deleted_at" not in row_columns:
            connection.execute("ALTER TABLE source_run_rows ADD COLUMN deleted_at TEXT")
        evidence_columns = {row[1] for row in connection.execute("PRAGMA table_info(imported_source_evidence)")}
        if "first_seen_at" not in evidence_columns:
            connection.execute("ALTER TABLE imported_source_evidence ADD COLUMN first_seen_at TEXT")
        raw_page_columns = {row[1] for row in connection.execute("PRAGMA table_info(raw_pages)")}
        if "content_kind" not in raw_page_columns:
            connection.execute(
                "ALTER TABLE raw_pages ADD COLUMN content_kind TEXT NOT NULL DEFAULT 'payload_json' "
                "CHECK (content_kind IN ('html', 'payload_json', 'text'))"
            )
        _migrate_health_zero_records(connection)
    initialize_review(connection)
    initialize_file_upload(connection)


def _migrate_health_zero_records(connection):
    dialect = getattr(connection, "dialect", "sqlite")
    if dialect == "sqlite":
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'source_health_events'",
        ).fetchone()
        if row and row[0] and "zero_records" not in row[0]:
            connection.execute("""
                CREATE TABLE source_health_events_new (
                    id INTEGER PRIMARY KEY,
                    source_slug TEXT NOT NULL REFERENCES ingest_sources(slug),
                    run_id INTEGER REFERENCES source_runs(id),
                    kind TEXT NOT NULL CHECK (kind IN ('skipped', 'failed', 'low_yield', 'zero_records')),
                    message TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                )
            """)
            connection.execute("""
                INSERT INTO source_health_events_new(id, source_slug, run_id, kind, message, occurred_at)
                SELECT id, source_slug, run_id, kind, message, occurred_at FROM source_health_events
            """)
            connection.execute("DROP TABLE source_health_events")
            connection.execute("ALTER TABLE source_health_events_new RENAME TO source_health_events")
    else:
        constraints = connection.execute("""
            SELECT c.conname, pg_get_constraintdef(c.oid) AS def
            FROM pg_constraint c
            WHERE c.conrelid = to_regclass('source_health_events') AND c.contype = 'c'
        """).fetchall()
        if any("zero_records" in (row[1] or "") for row in constraints):
            return
        for row in constraints:
            if "kind" in (row[1] or ""):
                connection.execute(f'ALTER TABLE source_health_events DROP CONSTRAINT "{row[0]}"')
        connection.execute("""
            ALTER TABLE source_health_events
            ADD CONSTRAINT source_health_events_kind_check
            CHECK (kind IN ('skipped', 'failed', 'low_yield', 'zero_records'))
        """)



def _compact(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, default=str)


def _stage(connection, run_id, rows):
    connection.executemany("""
        INSERT INTO source_run_rows (run_id, row_number, payload_json) VALUES (?, ?, ?)
    """, ((run_id, row_number, _compact(data)) for row_number, data in rows))


def _new_run(connection, slug, input_name, trigger, state="queued", *, rows=(), key=None, digest=None):
    run_id = connection.execute("""
        INSERT INTO source_runs (source_slug, input_name, trigger, state, queued_at, request_key, request_hash)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (slug, input_name, trigger, state, timestamp(), key, digest)).lastrowid
    _stage(connection, run_id, rows)
    return run_id


def _active(connection, slug):
    return connection.execute("""
        SELECT id FROM source_runs WHERE source_slug = ? AND state IN ('queued', 'running')
    """, (slug,)).fetchone()


def _stage_saved(connection, source, file_name, policy, trigger):
    run_id = _new_run(connection, source, file_name, trigger)
    connection.execute("INSERT INTO saved_export_runs(run_id, policy_json) VALUES (?, ?)", (run_id, _compact(policy)))
    return run_id


def _new_saved_export(connection, source, connector, policy, trigger):
    return _stage_saved(connection, source, connector.adapter.FILE_NAME, policy, trigger)


def saved_source_policy(connection, source, default_policy):
    row = connection.execute("SELECT policy_json FROM source_promotion_policies WHERE source_slug = ?", (source,)).fetchone()
    return json.loads(row["policy_json"]) if row else default_policy


def _saved_source_policy(connection, source, connector):
    return saved_source_policy(connection, source, connector.adapter.DEFAULT_POLICY)


def _page(total, size, page):
    pages = max(1, (total + size - 1) // size)
    return {"size": size, "page": min(pages, max(1, page)), "pages": pages}


class SqlSourceRuns:
    def __init__(self, connection):
        self.connection = connection

    def active(self, source):
        return _active(self.connection, source)

    def stage(self, source, input_name, trigger, state="queued", **options):
        return _new_run(self.connection, source, input_name, trigger, state, **options)

    def stage_file_upload(self, source, input_name, rows, *, actor_id, digest, sheet_name, headers,
                          mapping, defaults, keep_columns, duplicate_run_id):
        from file_upload_store import create_run

        # File rows have their own raw_records store. Avoid duplicating up to
        # 50,000 full rows into the generic worker table.
        run_id = _new_run(self.connection, source, input_name, "upload", "ready")
        create_run(self.connection, run_id, actor_id=actor_id, digest=digest, sheet_name=sheet_name,
                   headers=headers, mapping=mapping, defaults=defaults, keep_columns=keep_columns,
                   duplicate_run_id=duplicate_run_id, rows=rows)
        return run_id

    def stage_saved(self, source, file_name, policy, trigger):
        return _stage_saved(self.connection, source, file_name, policy, trigger)

    def saved_policy(self, source):
        return saved_source_policy(self.connection, source, None)

    def save_policy(self, source, policy):
        self.connection.execute("""
            INSERT INTO source_promotion_policies(source_slug, policy_json)
            VALUES (?, ?) ON CONFLICT (source_slug) DO UPDATE SET policy_json = excluded.policy_json
        """, (source, _compact(policy)))

    def queue_again(self, run_id, promote, observed):
        if promote:
            self.connection.execute("""
                UPDATE saved_export_runs SET phase = 'promote', last_row = 0 WHERE run_id = ?
            """, (run_id,))
        self.connection.execute("""
            UPDATE source_runs SET state = 'queued', error = NULL, queued_at = ?,
                retry_count = 0, retry_after = NULL WHERE id = ?
        """, (timestamp(observed), run_id))

    def schedule(self, source, calendar, days, due_at):
        if calendar:
            self.connection.execute("""
                INSERT INTO source_schedules(source_slug, cadence, timezone, local_time, schedule_day)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT (source_slug) DO UPDATE SET
                    cadence = excluded.cadence, timezone = excluded.timezone, local_time = excluded.local_time,
                    schedule_day = excluded.schedule_day
            """, (source, calendar["cadence"], calendar["timezone"], calendar["local_time"], calendar["schedule_day"]))
        elif days:
            self.connection.execute("DELETE FROM source_schedules WHERE source_slug = ?", (source,))
        scheduled = timestamp(due_at) if due_at else None
        self.connection.execute("UPDATE ingest_sources SET schedule_days = ?, next_run_at = ? WHERE slug = ?",
                                (days, scheduled, source))
        return scheduled

    def schedule_state(self, source):
        row = self.connection.execute("""
            SELECT s.schedule_days, s.next_run_at, c.cadence, c.timezone, c.local_time, c.schedule_day
            FROM ingest_sources s LEFT JOIN source_schedules c ON c.source_slug = s.slug WHERE s.slug = ?
        """, (source,)).fetchone()
        if row is None:
            return None
        return {"interval_days": row["schedule_days"], "next_run_at": row["next_run_at"],
                "calendar": None if row["cadence"] is None else {
                    key: row[key] for key in ("cadence", "timezone", "local_time", "schedule_day")},
                }

    def connector_kind(self, source):
        row = self.connection.execute("SELECT adapter FROM ingest_sources WHERE slug = ?", (source,)).fetchone()
        return row["adapter"] if row else None

    def save_key(self, source, name, digest):
        self.connection.execute("""
            INSERT INTO ingest_sources (slug, name, adapter, key_hash) VALUES (?, ?, 'external', ?)
            ON CONFLICT (slug) DO UPDATE SET name = excluded.name, key_hash = excluded.key_hash
        """, (source, name, digest))

    def remove_key(self, source):
        return bool(self.connection.execute("""
            UPDATE ingest_sources SET key_hash = NULL WHERE slug = ? AND adapter = 'external' AND key_hash IS NOT NULL
        """, (source,)).rowcount)

    def key_digest(self, source):
        row = self.connection.execute("""
            SELECT key_hash FROM ingest_sources WHERE slug = ? AND adapter = 'external'
        """, (source,)).fetchone()
        return row["key_hash"] if row else None

    def key_is_current(self, source, digest):
        return self.key_digest(source) == digest

    def key_active(self, source):
        return bool(self.key_digest(source))

    def prior_request(self, source, key):
        return self.connection.execute("""
            SELECT id, state, request_hash FROM source_runs WHERE source_slug = ? AND request_key = ?
        """, (source, key)).fetchone()

    def record(self, actor_id, action, details):
        audit(self.connection, actor_id, None, action, details)

    def source_list(self):
        return self.connection.execute("""
            SELECT s.slug, s.name, s.adapter, s.schedule_days, s.next_run_at, s.key_hash IS NOT NULL AS key_active,
                   cal.cadence, cal.timezone, cal.local_time, cal.schedule_day
            FROM ingest_sources s LEFT JOIN source_schedules cal ON cal.source_slug = s.slug ORDER BY s.name
        """).fetchall()

    def run(self, run_id):
        return self.connection.execute("""
            SELECT r.*, s.name AS source_name, s.adapter FROM source_runs r
            JOIN ingest_sources s ON s.slug = r.source_slug WHERE r.id = ?
        """, (run_id,)).fetchone()

    def run_list(self, *, search, source, state, oldest, size, page):
        clauses = ["instr(lower(s.name || ' ' || r.input_name), lower(?)) > 0"]
        params = [search]
        if source:
            clauses.append("s.slug = ?")
            params.append(source)
        if state:
            clauses.append("r.state = ?")
            params.append(state)
        query = (" FROM source_runs r JOIN ingest_sources s ON s.slug = r.source_slug "
                 "LEFT JOIN file_upload_runs f ON f.run_id = r.id WHERE " + " AND ".join(clauses))
        total = self.connection.execute("SELECT count(*)" + query, params).fetchone()[0]
        pagination = _page(total, size, page)
        order = "ASC" if oldest else "DESC"
        runs = self.connection.execute("""SELECT r.*, s.name AS source_name, f.staged_count,
                                       f.selected_count, f.imported_count, f.created_count,
                                       f.merged_count, f.skipped_count""" + query +
                                       f" ORDER BY r.id {order} LIMIT ? OFFSET ?",
                                       (*params, size, (pagination["page"] - 1) * size)).fetchall()
        return runs, pagination

    def latest_source_run_summary(self, source_slug):
        """Return reconciled counts from the latest run for a source without discarding history."""
        run = self.connection.execute("""
            SELECT r.id, r.input_name, r.trigger, r.state, r.queued_at, r.finished_at,
                   EXISTS(SELECT 1 FROM file_upload_runs f WHERE f.run_id = r.id) AS is_upload,
                   COALESCE((SELECT f.preview_stale FROM file_upload_runs f WHERE f.run_id = r.id), 0) AS preview_stale
            FROM source_runs r
            WHERE r.source_slug = ?
            ORDER BY r.id DESC LIMIT 1
        """, (source_slug,)).fetchone()
        if run is None:
            return None
        run_id = run["id"]
        if run["is_upload"]:
            counts = self.connection.execute("""
                SELECT COUNT(*) AS staged,
                       SUM(CASE WHEN outcome = 'created' OR (outcome = '' AND result = 'imported' AND SUBSTR(detail, 1, 7) = 'Created') THEN 1 ELSE 0 END) AS created,
                       SUM(CASE WHEN outcome = 'merged' OR (outcome = '' AND result = 'imported' AND SUBSTR(detail, 1, 7) <> 'Created') THEN 1 ELSE 0 END) AS merged,
                       SUM(CASE WHEN outcome = 'unchanged' OR (outcome = '' AND result = 'unchanged') THEN 1 ELSE 0 END) AS unchanged,
                       SUM(CASE WHEN status = 'suppressed' THEN 1 ELSE 0 END) AS suppressed,
                       SUM(CASE WHEN status = 'filtered' THEN 1 ELSE 0 END) AS filtered,
                       SUM(CASE WHEN status = 'duplicate' THEN 1 ELSE 0 END) AS duplicate,
                       SUM(CASE WHEN status = 'invalid' THEN 1 ELSE 0 END) AS invalid,
                       SUM(CASE WHEN status = 'review' THEN 1 ELSE 0 END) AS review,
                       SUM(CASE WHEN status IN ('staged', 'new', 'merge') THEN 1 ELSE 0 END) AS awaiting
                FROM raw_records
                WHERE run_id = ?
            """, (run_id,)).fetchone()
        else:
            counts = self.connection.execute("""
                SELECT COUNT(*) AS staged,
                       SUM(CASE WHEN result = 'imported' AND SUBSTR(COALESCE(detail, ''), 1, 7) = 'Created' THEN 1 ELSE 0 END) AS created,
                       SUM(CASE WHEN result = 'imported' AND SUBSTR(COALESCE(detail, ''), 1, 7) <> 'Created' THEN 1 ELSE 0 END) AS merged,
                       SUM(CASE WHEN result = 'unchanged' THEN 1 ELSE 0 END) AS unchanged,
                       SUM(CASE WHEN result = 'suppressed' THEN 1 ELSE 0 END) AS suppressed,
                       0 AS filtered,
                       0 AS duplicate,
                       SUM(CASE WHEN result = 'invalid' THEN 1 ELSE 0 END) AS invalid,
                       SUM(CASE WHEN result = 'review' THEN 1 ELSE 0 END) AS review,
                       SUM(CASE WHEN result = 'staged' THEN 1 ELSE 0 END) AS awaiting
                FROM source_run_rows
                WHERE run_id = ?
            """, (run_id,)).fetchone()
        summary = {
            key: int(counts[key] or 0)
            for key in ("staged", "created", "merged", "unchanged", "suppressed",
                        "filtered", "duplicate", "invalid", "review", "awaiting")
        }
        if not run["is_upload"] and run["state"] == "ready" and summary["awaiting"]:
            from ingest_store import SourceStore
            from organization_identity import organization_host

            intake = SourceStore(self.connection)
            staged_rows = self.connection.execute(
                "SELECT payload_json FROM source_run_rows WHERE run_id = ? AND result = 'staged'",
                (run_id,),
            ).fetchall()
            suppressed_now = 0
            for staged_row in staged_rows:
                try:
                    payload = json.loads(staged_row["payload_json"])
                except (TypeError, ValueError):
                    continue
                host = organization_host(str(payload.get("domain") or payload.get("website") or "").strip())
                if host and intake.organization_blocked(host):
                    suppressed_now += 1
            if suppressed_now:
                summary["suppressed"] += suppressed_now
                summary["awaiting"] = max(0, summary["awaiting"] - suppressed_now)
        summary.update({
            "run_id": run_id,
            "input_name": run["input_name"],
            "trigger": run["trigger"],
            "state": run["state"],
            "queued_at": run["queued_at"],
            "finished_at": run["finished_at"],
            "preview_stale": bool(run["preview_stale"]),
            "promoted": summary["created"] + summary["merged"],
            "not_promoted": (
                summary["filtered"] + summary["duplicate"] + summary["invalid"]
                + summary["review"] + summary["awaiting"]
            ),
        })
        return summary

    def health_events(self):
        return self.connection.execute("""
            SELECT e.*, s.name FROM source_health_events e JOIN ingest_sources s ON s.slug = e.source_slug
            ORDER BY e.id DESC LIMIT 10
        """).fetchall()

    def urgent_health_alert_count(self):
        return self.connection.execute("""
            SELECT COUNT(*) FROM source_health_events
            WHERE kind IN ('failed', 'low_yield', 'zero_records')
        """).fetchone()[0]

    def active_runs_by_source(self):
        return {
            row["source_slug"]: dict(row)
            for row in self.connection.execute(
                "SELECT id, source_slug, state FROM source_runs WHERE state IN ('queued', 'running')"
            ).fetchall()
        }

    def stop_active_run(self, source_slug, actor_id, observed):
        at = timestamp(observed)
        active = self.active(source_slug)
        if active is None:
            return None
        self.connection.execute(
            "UPDATE source_runs SET state = 'failed', finished_at = ?, lease_until = NULL, error = ? WHERE id = ?",
            (at, "Stopped by Admin.", active["id"]),
        )
        audit(self.connection, actor_id, None, "source_run_stopped", {
            "source": source_slug, "run_id": active["id"],
        }, observed)
        return active["id"]

    def run_details(self, run_id):
        return self.connection.execute("SELECT * FROM source_runs WHERE id = ?", (run_id,)).fetchone()

    def requeue_failed_run(self, run_id):
        self.connection.execute(
            "UPDATE source_runs SET state = 'queued', finished_at = NULL, lease_until = NULL, retry_after = NULL, error = NULL WHERE id = ?",
            (run_id,),
        )

    def save_raw_page(self, run_id, url, content, fetched_at, *, content_kind="payload_json"):
        if content_kind not in {"html", "payload_json", "text"}:
            raise ValueError(f"Unsupported raw page content_kind: {content_kind}")
        text = str(content or "")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        at = timestamp(fetched_at)
        self.connection.execute(
            """INSERT INTO raw_pages(run_id, url, content, content_kind, content_hash, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(run_id, url) DO UPDATE SET
                   content = excluded.content,
                   content_kind = excluded.content_kind,
                   content_hash = excluded.content_hash,
                   fetched_at = excluded.fetched_at""",
            (run_id, str(url).strip(), text, content_kind, digest, at),
        )
        return digest

    def raw_pages(self, run_id):
        return self.connection.execute(
            "SELECT * FROM raw_pages WHERE run_id = ? ORDER BY id", (run_id,),
        ).fetchall()

    def record_run_metrics(self, run_id, *, pages_fetched=None, accounts_new=None, accounts_merged=None, errors=None):
        self.connection.execute(
            """UPDATE source_runs
               SET pages_fetched = COALESCE(?, pages_fetched),
                   accounts_new = COALESCE(?, accounts_new),
                   accounts_merged = COALESCE(?, accounts_merged),
                   errors = COALESCE(?, errors)
               WHERE id = ?""",
            (pages_fetched, accounts_new, accounts_merged, errors, run_id),
        )

    def reextract_from_raw_pages(self, run_id, extractor):
        """Re-run a pure deterministic extractor over stored raw_pages without network access."""
        extracted = []
        for page in self.raw_pages(run_id):
            extracted.append({
                "url": page["url"],
                "content_hash": page["content_hash"],
                "records": list(extractor(page["url"], page["content"])),
            })
        return extracted

    def row_counts(self, run_id):
        if self.connection.execute("SELECT 1 FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone():
            return dict(self.connection.execute(
                "SELECT status, count(*) FROM raw_records WHERE run_id = ? GROUP BY status", (run_id,)
            ).fetchall())
        return dict(self.connection.execute("""
            SELECT result, count(*) FROM source_run_rows WHERE run_id = ? GROUP BY result
        """, (run_id,)).fetchall())

    def preview_counts(self, run_id, evaluator):
        rows = self.connection.execute(
            "SELECT payload_json, result FROM source_run_rows WHERE run_id = ?", (run_id,),
        ).fetchall()
        if not any(row["result"] == "staged" for row in rows):
            return None
        tally = {}
        for row in rows:
            if row["result"] == "staged":
                state_key, _ = evaluator(json.loads(row["payload_json"]))
            else:
                state_key = row["result"]
            tally[state_key] = tally.get(state_key, 0) + 1
        return {
            "suppressed": tally.get("suppressed", 0),
            "review": tally.get("review", 0),
            "invalid": tally.get("invalid", 0),
            "awaiting": tally.get("staged", 0),
        }

    def rows(self, run_id, *, result, search, newest, size, page):
        if self.connection.execute("SELECT 1 FROM file_upload_runs WHERE run_id = ?", (run_id,)).fetchone():
            where = "WHERE run_id = ? AND (? = '' OR status = ?) AND (? = '' OR instr(lower(data_json), lower(?)) > 0)"
            params = (run_id, result, result, search, search)
            total = self.connection.execute("SELECT COUNT(*) FROM raw_records " + where, params).fetchone()[0]
            pagination = _page(total, size, page)
            order = "DESC" if newest else "ASC"
            rows = self.connection.execute("""
                SELECT run_id, row_number, data_json AS payload_json, result, detail
                FROM raw_records """ + where + f" ORDER BY row_number {order} LIMIT ? OFFSET ?",
                (*params, size, (pagination["page"] - 1) * size),
            ).fetchall()
            return rows, pagination
        where = """
            WHERE run_id = ? AND (? = '' OR result = ?) AND (
                ? = '' OR instr(lower(COALESCE(json_extract(payload_json, '$.raw.name'),
                json_extract(payload_json, '$.raw.event_name'), json_extract(payload_json, '$.name'), '')), lower(?)) > 0
            )
        """
        params = (run_id, result, result, search, search)
        total = self.connection.execute("SELECT COUNT(*) FROM source_run_rows" + where, params).fetchone()[0]
        pagination = _page(total, size, page)
        order = "DESC" if newest else "ASC"
        rows = self.connection.execute("SELECT * FROM source_run_rows" + where + f" ORDER BY row_number {order} LIMIT ? OFFSET ?",
                                       (*params, size, (pagination["page"] - 1) * size)).fetchall()
        return rows, pagination
