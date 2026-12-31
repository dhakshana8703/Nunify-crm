"""Persistence adapter for R4-01 file metadata and row lineage.

`raw_records` is the file-import record of truth from staging through
promotion. Generic source runs continue to use `source_run_rows`.
"""

import json
import re
import unicodedata

from workflow_store import timestamp, transaction


SCHEMA = """
CREATE TABLE IF NOT EXISTS file_upload_runs (
    run_id INTEGER PRIMARY KEY REFERENCES source_runs(id),
    uploader_id INTEGER NOT NULL REFERENCES users(id),
    content_sha256 TEXT NOT NULL,
    sheet_name TEXT NOT NULL DEFAULT '',
    headers_json TEXT NOT NULL,
    mapping_json TEXT NOT NULL,
    defaults_json TEXT NOT NULL,
    keep_columns_json TEXT NOT NULL,
    filters_json TEXT NOT NULL DEFAULT '[]',
    policy_json TEXT,
    preview_counts_json TEXT NOT NULL DEFAULT '{}',
    preview_samples_json TEXT NOT NULL DEFAULT '{}',
    duplicate_run_id INTEGER REFERENCES source_runs(id),
    configured INTEGER NOT NULL DEFAULT 0 CHECK (configured IN (0, 1)),
    confirmed INTEGER NOT NULL DEFAULT 0 CHECK (confirmed IN (0, 1)),
    preview_stale INTEGER NOT NULL DEFAULT 0 CHECK (preview_stale IN (0, 1)),
    last_row INTEGER NOT NULL DEFAULT 0,
    staged_count INTEGER NOT NULL DEFAULT 0,
    selected_count INTEGER NOT NULL DEFAULT 0,
    imported_count INTEGER NOT NULL DEFAULT 0,
    created_count INTEGER NOT NULL DEFAULT 0,
    merged_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS raw_records (
    run_id INTEGER NOT NULL REFERENCES file_upload_runs(run_id),
    row_number INTEGER NOT NULL,
    sheet_name TEXT NOT NULL DEFAULT '',
    data_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'staged',
    preview_category TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT 'staged',
    outcome TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, row_number)
);
CREATE INDEX IF NOT EXISTS raw_records_status ON raw_records(run_id, status, row_number);
CREATE TABLE IF NOT EXISTS source_upload_templates (
    source_slug TEXT NOT NULL REFERENCES ingest_sources(slug),
    template_name TEXT NOT NULL,
    mapping_json TEXT NOT NULL,
    defaults_json TEXT NOT NULL,
    keep_columns_json TEXT NOT NULL,
    updated_by INTEGER NOT NULL REFERENCES users(id),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source_slug, template_name)
);
CREATE TABLE IF NOT EXISTS account_sources (
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    source_slug TEXT NOT NULL REFERENCES ingest_sources(slug),
    source_id TEXT NOT NULL,
    run_id INTEGER NOT NULL REFERENCES source_runs(id),
    row_number INTEGER NOT NULL,
    sheet_name TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL,
    source_record_url TEXT,
    last_seen TEXT,
    PRIMARY KEY (source_slug, run_id, row_number)
);
CREATE INDEX IF NOT EXISTS account_sources_account ON account_sources(account_id, source_slug);
CREATE TABLE IF NOT EXISTS account_attributes (
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    source_slug TEXT NOT NULL REFERENCES ingest_sources(slug),
    source_id TEXT NOT NULL,
    run_id INTEGER NOT NULL REFERENCES source_runs(id),
    row_number INTEGER NOT NULL,
    header TEXT NOT NULL,
    value_json TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    PRIMARY KEY (account_id, source_slug, source_id, header)
);
CREATE INDEX IF NOT EXISTS account_attributes_source ON account_attributes(source_slug, run_id, row_number);
"""


def migrate_file_upload(connection):
    for statement in SCHEMA.split(";"):
        sql = statement.strip()
        if sql:
            connection.execute(sql)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(raw_records)")}
    if "preview_category" not in columns:
        connection.execute("ALTER TABLE raw_records ADD COLUMN preview_category TEXT NOT NULL DEFAULT ''")
    if "outcome" not in columns:
        connection.execute("ALTER TABLE raw_records ADD COLUMN outcome TEXT NOT NULL DEFAULT ''")
    upload_columns = {row[1] for row in connection.execute("PRAGMA table_info(file_upload_runs)")}
    if "created_count" not in upload_columns:
        connection.execute("ALTER TABLE file_upload_runs ADD COLUMN created_count INTEGER NOT NULL DEFAULT 0")
    if "merged_count" not in upload_columns:
        connection.execute("ALTER TABLE file_upload_runs ADD COLUMN merged_count INTEGER NOT NULL DEFAULT 0")
    if "preview_stale" not in upload_columns:
        connection.execute("ALTER TABLE file_upload_runs ADD COLUMN preview_stale INTEGER NOT NULL DEFAULT 0 CHECK (preview_stale IN (0, 1))")
    if "policy_json" not in upload_columns:
        connection.execute("ALTER TABLE file_upload_runs ADD COLUMN policy_json TEXT")
    as_columns = {row[1] for row in connection.execute("PRAGMA table_info(account_sources)")}
    if as_columns:
        if "source_record_url" not in as_columns:
            connection.execute("ALTER TABLE account_sources ADD COLUMN source_record_url TEXT")
        if "last_seen" not in as_columns:
            connection.execute("ALTER TABLE account_sources ADD COLUMN last_seen TEXT")
    admin = connection.execute("SELECT id FROM users WHERE role = 'admin' AND active = 1 ORDER BY id LIMIT 1").fetchone()
    if admin is not None:
        ensure_directory_template(connection, admin["id"])


def initialize(connection):
    if getattr(connection, "_transaction", False) or getattr(connection, "in_transaction", False):
        migrate_file_upload(connection)
    else:
        with transaction(connection):
            migrate_file_upload(connection)


def compact(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, default=str)


def normalize_slug(name):
    value = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().casefold()
    value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
    value = (value or "file-list")[:40].strip("-")
    if len(value) < 2:
        value = "file-list"
    return value if value[0].isalpha() else "file-" + value[:35]


def source_slug_for_name(connection, name):
    base = normalize_slug(name)
    candidate, suffix = base, 2
    while connection.execute("SELECT 1 FROM ingest_sources WHERE slug = ?", (candidate,)).fetchone():
        tail = f"-{suffix}"
        candidate = base[:40 - len(tail)].rstrip("-") + tail
        suffix += 1
    return candidate


def register_source(connection, name):
    name = str(name or "").strip()
    if not name or len(name) > 100:
        raise ValueError("Enter a source name of up to 100 characters.")
    slug = source_slug_for_name(connection, name)
    connection.execute("INSERT INTO ingest_sources(slug, name, adapter) VALUES (?, ?, 'upload')", (slug, name))
    return slug


def create_run(connection, run_id, *, actor_id, digest, sheet_name, headers, mapping, defaults,
               keep_columns, duplicate_run_id, rows):
    connection.execute("""
        INSERT INTO file_upload_runs(
            run_id, uploader_id, content_sha256, sheet_name, headers_json, mapping_json,
            defaults_json, keep_columns_json, duplicate_run_id, staged_count, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (run_id, actor_id, digest, sheet_name or "", compact(headers), compact(mapping),
          compact(defaults), compact(list(keep_columns)), duplicate_run_id, len(rows), timestamp()))
    connection.executemany("""
        INSERT INTO raw_records(run_id, row_number, sheet_name, data_json)
        VALUES (?, ?, ?, ?)
    """, ((run_id, row_number, sheet_name or "", compact(data)) for row_number, data in rows))


def run_config(connection, run_id):
    row = connection.execute("""
        SELECT f.*, u.name AS uploader_name
        FROM file_upload_runs f
        LEFT JOIN users u ON u.id = f.uploader_id
        WHERE f.run_id = ?
    """, (run_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    for name, key in (("headers_json", "headers"), ("mapping_json", "mapping"),
                      ("defaults_json", "defaults"), ("keep_columns_json", "keep_columns"),
                      ("filters_json", "filters"), ("preview_counts_json", "preview_counts"),
                      ("preview_samples_json", "preview_samples")):
        result[key] = json.loads(result.pop(name))
    raw_policy = result.pop("policy_json", None)
    result["policy"] = json.loads(raw_policy) if raw_policy else None
    return result


def templates(connection, source_slug):
    rows = connection.execute("""
        SELECT template_name, mapping_json, defaults_json, keep_columns_json, updated_at
        FROM source_upload_templates WHERE source_slug = ? ORDER BY updated_at DESC, template_name
    """, (source_slug,)).fetchall()
    return [dict(template_name=row["template_name"], mapping=json.loads(row["mapping_json"]),
                 defaults=json.loads(row["defaults_json"]), keep_columns=json.loads(row["keep_columns_json"]),
                 updated_at=row["updated_at"]) for row in rows]


def save_template(connection, source_slug, template_name, mapping, defaults, keep_columns, actor_id):
    template_name = str(template_name or "").strip()
    if not template_name or len(template_name) > 80:
        raise ValueError("Give the mapping template a name of up to 80 characters.")
    connection.execute("""
        INSERT INTO source_upload_templates(source_slug, template_name, mapping_json, defaults_json,
                                            keep_columns_json, updated_by, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_slug, template_name) DO UPDATE SET
            mapping_json = excluded.mapping_json, defaults_json = excluded.defaults_json,
            keep_columns_json = excluded.keep_columns_json, updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
    """, (source_slug, template_name, compact(mapping), compact(defaults), compact(list(keep_columns)),
          actor_id, timestamp()))


def ensure_directory_template(connection, actor_id):
    """Idempotently seed the starter Directory upload template without overwriting Admin edits."""
    from crm_core.file_uploads import DIRECTORY_DEFAULT_TEMPLATE, DIRECTORY_TEMPLATE_NAME

    if not actor_id:
        return
    if not connection.execute("SELECT 1 FROM ingest_sources WHERE slug = 'directory'").fetchone():
        return
    connection.execute("""
        INSERT INTO source_upload_templates(source_slug, template_name, mapping_json, defaults_json,
                                            keep_columns_json, updated_by, updated_at)
        VALUES ('directory', ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_slug, template_name) DO NOTHING
    """, (
        DIRECTORY_TEMPLATE_NAME,
        compact(DIRECTORY_DEFAULT_TEMPLATE["mapping"]),
        compact(DIRECTORY_DEFAULT_TEMPLATE["defaults"]),
        compact(DIRECTORY_DEFAULT_TEMPLATE["keep_columns"]),
        actor_id,
        timestamp(),
    ))


def run_summary(connection, run_id):
    row = connection.execute("""
        SELECT f.run_id, r.source_slug, r.input_name, r.state
        FROM file_upload_runs f JOIN source_runs r ON r.id = f.run_id
        WHERE f.run_id = ?
    """, (run_id,)).fetchone()
    return dict(row) if row else None


def matching_content(connection, digest, exclude_run_id=None):
    query = """SELECT f.run_id, r.source_slug, r.input_name, r.state
               FROM file_upload_runs f JOIN source_runs r ON r.id = f.run_id
               WHERE f.content_sha256 = ?"""
    values = [digest]
    if exclude_run_id is not None:
        query += " AND f.run_id <> ?"
        values.append(exclude_run_id)
    query += " ORDER BY f.run_id LIMIT 1"
    row = connection.execute(query, values).fetchone()
    return dict(row) if row else None


def mark_preview(connection, run_id, results, counts, samples, filters):
    fixed_categories = {"invalid", "duplicate", "suppressed", "review"}
    connection.executemany("""
        UPDATE raw_records
        SET status = CASE WHEN status IN ('imported', 'unchanged') THEN status ELSE ? END,
            preview_category = CASE WHEN status IN ('imported', 'unchanged') THEN preview_category ELSE ? END,
            detail = CASE WHEN status IN ('imported', 'unchanged') THEN detail ELSE ? END,
            outcome = CASE WHEN status IN ('imported', 'unchanged') THEN outcome ELSE '' END
        WHERE run_id = ? AND row_number = ?
    """, ((category if selected or category in fixed_categories else "filtered",
           category,
           detail if (selected or category in fixed_categories or (category == "filtered" and detail))
           else "Does not match the current promotion filters.",
           run_id, row_number)
          for row_number, (category, detail, selected) in results.items()))
    connection.execute("""
        UPDATE file_upload_runs SET preview_counts_json = ?, preview_samples_json = ?, filters_json = ?,
            configured = 1, preview_stale = 0, selected_count = ?, updated_at = ? WHERE run_id = ?
    """, (compact(counts), compact(samples), compact(filters), sum(1 for _row, (_category, _detail, selected) in results.items() if selected),
          timestamp(), run_id))


def mark_upload_runs_preview_stale(connection, source_slug):
    """Mark idle configured upload runs as needing re-preview without scanning staged rows."""
    changed = connection.execute("""
        UPDATE file_upload_runs
        SET preview_stale = 1, updated_at = ?
        WHERE configured = 1
          AND run_id IN (
              SELECT id FROM source_runs
              WHERE source_slug = ? AND state IN ('ready', 'complete', 'partial', 'failed')
          )
    """, (timestamp(), source_slug))
    return int(changed.rowcount or 0)


def save_mapping(connection, run_id, mapping, defaults, keep_columns, actor_id):
    connection.execute("""
        UPDATE file_upload_runs SET mapping_json = ?, defaults_json = ?, keep_columns_json = ?,
            configured = 1, updated_at = ? WHERE run_id = ?
    """, (compact(mapping), compact(defaults), compact(list(keep_columns)), timestamp(), run_id))


def save_filters(connection, run_id, filters):
    connection.execute("UPDATE file_upload_runs SET filters_json = ?, updated_at = ? WHERE run_id = ?",
                       (compact(filters), timestamp(), run_id))


def confirm(connection, run_id, filters, *, policy=None):
    changed = connection.execute("""
        UPDATE file_upload_runs SET filters_json = ?, policy_json = ?, confirmed = 1, last_row = 0,
            updated_at = ? WHERE run_id = ? AND configured = 1 AND preview_stale = 0
    """, (compact(filters), compact(policy) if policy is not None else None, timestamp(), run_id))
    return bool(changed.rowcount)


def row_status(connection, run_id, row_number):
    return connection.execute("SELECT status FROM raw_records WHERE run_id = ? AND row_number = ?",
                              (run_id, row_number)).fetchone()


def account_attributes(connection, account_id):
    rows = connection.execute("""
        SELECT header, value_json, source_slug, run_id, row_number, observed_at
        FROM account_attributes WHERE account_id = ? ORDER BY observed_at DESC, source_slug, header
    """, (account_id,)).fetchall()
    return [dict(row, value=json.loads(row["value_json"])) for row in rows]


def upload_source(connection, slug):
    return connection.execute("SELECT slug, adapter FROM ingest_sources WHERE slug = ?", (slug,)).fetchone()


def staged_rows(connection, run_id):
    rows = connection.execute(
        "SELECT row_number, data_json FROM raw_records WHERE run_id = ? ORDER BY row_number",
        (run_id,),
    ).fetchall()
    for row in rows:
        yield row["row_number"], json.loads(row["data_json"])


def row_states(connection, run_id, row_numbers):
    if not row_numbers:
        return {}
    placeholders = ",".join("?" for _ in row_numbers)
    rows = connection.execute(
        f"SELECT row_number, data_json, status, preview_category, detail FROM raw_records WHERE run_id = ? AND row_number IN ({placeholders})",
        (run_id, *row_numbers),
    ).fetchall()
    return {row["row_number"]: row for row in rows}


def error_rows(connection, run_id):
    return connection.execute("""
        SELECT row_number, sheet_name, data_json, status, preview_category, detail
        FROM raw_records WHERE run_id = ? AND
            (status IN ('filtered', 'duplicate', 'invalid', 'suppressed', 'review', 'staged')
             OR result IN ('invalid', 'suppressed', 'review'))
        ORDER BY row_number
    """, (run_id,)).fetchall()


def queue_confirmed_run(connection, run_id, queued_at):
    changed = connection.execute("""
        UPDATE source_runs SET state = 'queued', error = NULL, queued_at = ?,
            retry_count = 0, retry_after = NULL
        WHERE id = ? AND state IN ('ready', 'failed', 'complete', 'partial')
    """, (queued_at, run_id))
    return bool(changed.rowcount)
