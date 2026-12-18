"""Persist facts derived from linked evidence on both CRM databases."""

import json
import os
from collections import defaultdict
from datetime import date, datetime, timezone

from crm_core.account_facts import business_day, derive_account_facts


FACT_COLUMNS = {
    "platform": "TEXT NOT NULL DEFAULT 'unknown' CHECK (platform IN ('cvent', 'other_detected', 'none', 'unknown'))",
    "platform_detail": "TEXT",
    "platform_confidence": "TEXT NOT NULL DEFAULT 'unknown' CHECK (platform_confidence IN ('confirmed', 'detected', 'unknown'))",
    "next_event_date": "TEXT",
    "events_per_year": "INTEGER CHECK (events_per_year >= 0)",
    "members": "BIGINT CHECK (members >= 0)",
    "country": "TEXT",
    "region": "TEXT CHECK (region IN ('India', 'US', 'Europe', 'Middle East', 'Other'))",
    "facts_as_of": "TEXT",
}
DAILY_KEY = "account_facts_business_date"


def _day(observed):
    return business_day(observed or datetime.now(timezone.utc), os.environ.get("CRM_BUSINESS_TIMEZONE", "Asia/Kolkata"))


def crm_business_day(observed=None):
    return _day(observed)


def _columns(connection):
    return {row[1] for row in connection.execute("PRAGMA table_info(accounts)")}


def _decode(value, default):
    try:
        decoded = json.loads(value)
    except (TypeError, ValueError):
        return default
    return decoded if isinstance(decoded, type(default)) else default


def _table_exists(connection, name):
    if getattr(connection, "dialect", "sqlite") == "postgresql":
        sql = """SELECT 1 FROM information_schema.tables
                 WHERE table_schema = current_schema() AND table_name = ?"""
    else:
        sql = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?"
    return connection.execute(sql, (name,)).fetchone() is not None


def _evidence(connection, account_ids):
    records = connection.execute("""
        WITH selected(id) AS (SELECT value FROM json_each(?))
        SELECT r.account_id, r.source AS kind, r.source_id, r.details_json AS payload
        FROM source_records r JOIN selected ON selected.id = r.account_id
        UNION ALL
        SELECT e.account_id,
               CASE WHEN e.source_slug = 'cvent' AND e.external_id LIKE ? THEN 'cvent_roster'
                    WHEN e.source_slug = 'directory' THEN 'directory'
                    ELSE 'upload' END,
               e.external_id,
               e.payload_json
        FROM imported_source_evidence e JOIN selected ON selected.id = e.account_id
        UNION ALL
        SELECT q.account_id, 'qualification', NULL, q.signals
        FROM qualifications q JOIN selected ON selected.id = q.account_id
    """, (json.dumps(account_ids), "company:%"))
    events, listings, qualifications, uploaded = defaultdict(list), defaultdict(list), {}, defaultdict(list)
    crawl_signals, crawl_events = defaultdict(list), defaultdict(list)
    roster = set()
    for record in records:
        account_id, kind = record["account_id"], record["kind"]
        if kind == "cvent":
            detail = _decode(record["payload"], {})
            events[account_id].append((record["source_id"], detail.get("start_date_iso")))
        elif kind == "directory":
            listings[account_id].append(_decode(record["payload"], {}))
        elif kind == "cvent_roster":
            roster.add(account_id)
        elif kind == "upload":
            payload = _decode(record["payload"], {})
            if payload.get("_file_upload") is True:
                uploaded[account_id].append(payload)
        else:
            qualifications[account_id] = {"signals": _decode(record["payload"], [])}

    if _table_exists(connection, "account_signals"):
        for row in connection.execute("""
            WITH selected(id) AS (SELECT value FROM json_each(?))
            SELECT s.account_id, s.signal_type, s.signal_value, s.detail_json, s.confidence
            FROM account_signals s JOIN selected ON selected.id = s.account_id
            WHERE s.source = 'website_crawl'
        """, (json.dumps(account_ids),)):
            crawl_signals[row["account_id"]].append({
                "signal_type": row["signal_type"],
                "signal_value": row["signal_value"],
                "detail": _decode(row["detail_json"], {}),
                "confidence": row["confidence"],
            })

    if _table_exists(connection, "events") and _table_exists(connection, "event_orgs"):
        for row in connection.execute("""
            WITH selected(id) AS (SELECT value FROM json_each(?))
            SELECT eo.account_id, e.identity_key, e.start_date
            FROM event_orgs eo
            JOIN events e ON e.id = eo.event_id
            JOIN selected ON selected.id = eo.account_id
            WHERE eo.role = 'host' AND e.start_date IS NOT NULL
        """, (json.dumps(account_ids),)):
            crawl_events[row["account_id"]].append((row["identity_key"], row["start_date"]))

    return events, listings, qualifications, roster, uploaded, crawl_signals, crawl_events


def _save_facts(connection, updates):
    fields = ("id", *FACT_COLUMNS)
    column_list = ", ".join(fields)
    replacements = ", ".join(f"{name} = refreshed.{name}" for name in FACT_COLUMNS)
    numbers = {"id", "members", "events_per_year"}
    placeholder = "(" + ", ".join(f"CAST(? AS {'BIGINT' if field in numbers else 'TEXT'})" for field in fields) + ")"
    # Keep batched writes within SQLite's older 999-variable limit.
    for start in range(0, len(updates), 90):
        batch = updates[start:start + 90]
        values = ", ".join(placeholder for _ in batch)
        connection.execute(f"""
            WITH refreshed ({column_list}) AS (VALUES {values})
            UPDATE accounts SET {replacements}
            FROM refreshed WHERE accounts.id = refreshed.id
        """, tuple(item for update in batch for item in update))


def _refresh(connection, day, account_ids):
    params = ()
    selected = ""
    if account_ids is not None:
        ids = sorted({account_id for account_id in account_ids if account_id is not None})
        if not ids:
            return 0
        selected = "AND a.id IN (SELECT value FROM json_each(?))"
        params = (json.dumps(ids),)
    existing_cols = _columns(connection)
    select_overrides = ", a.fact_overrides_json" if "fact_overrides_json" in existing_cols else ""
    accounts = connection.execute(f"""
        SELECT a.id, {", ".join(f"a.{name}" for name in FACT_COLUMNS)}{select_overrides}
        FROM accounts a WHERE a.deleted_at IS NULL AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)
        {selected} ORDER BY a.id
    """, params).fetchall()
    if not accounts:
        return 0
    events, listings, qualifications, roster, uploaded, crawl_signals, crawl_events = _evidence(
        connection, [row["id"] for row in accounts],
    )
    updates = []
    for account in accounts:
        account_id = account["id"]
        previous_day = account["facts_as_of"]
        as_of = date.fromisoformat(previous_day) if previous_day and previous_day > day.isoformat() else day
        overrides = _decode(account["fact_overrides_json"], {}) if "fact_overrides_json" in account.keys() else None
        values = derive_account_facts(
            observed_on=as_of, events=events[account_id], listings=listings[account_id],
            qualification=qualifications.get(account_id), cvent_roster=account_id in roster,
            uploaded=uploaded[account_id],
            crawl_signals=crawl_signals[account_id],
            crawl_events=crawl_events[account_id],
            overrides=overrides,
        )
        values["facts_as_of"] = as_of.isoformat()
        if any(account[name] != values[name] for name in FACT_COLUMNS):
            updates.append((account_id, *(values[name] for name in FACT_COLUMNS)))
    _save_facts(connection, updates)
    return len(updates)


def refresh_account_facts(connection, account_ids=None, *, observed=None, recalculate_scores=True):
    """Refresh within the caller's writer transaction after changing linked evidence."""
    if "facts_as_of" not in _columns(connection):
        return 0
    changed = _refresh(connection, _day(observed), account_ids)
    if recalculate_scores and account_ids is not None and _table_exists(connection, "qualifications"):
        from growth_store import recalculate_scored_accounts

        recalculate_scored_accounts(connection, account_ids, observed=observed)
    return changed


def _daily_is_current(connection, day):
    row = connection.execute("SELECT value FROM workflow_settings WHERE key = ?", (DAILY_KEY,)).fetchone()
    return row is not None and row[0] >= day.isoformat()


def _refresh_daily(connection, day, *, force=False):
    if not force and _daily_is_current(connection, day):
        return 0
    count = _refresh(connection, day, None)
    connection.execute("""
        INSERT INTO workflow_settings(key, value) VALUES (?, ?)
        ON CONFLICT (key) DO UPDATE SET value = excluded.value
    """, (DAILY_KEY, day.isoformat()))
    return count


def initialize_account_facts(connection, *, observed=None):
    from workflow_store import transaction

    with transaction(connection):
        existing = _columns(connection)
        for name, definition in FACT_COLUMNS.items():
            if name not in existing:
                connection.execute(f"ALTER TABLE accounts ADD COLUMN {name} {definition}")
        if "fact_overrides_json" not in existing:
            connection.execute("ALTER TABLE accounts ADD COLUMN fact_overrides_json TEXT NOT NULL DEFAULT '{}'")
        changed = not FACT_COLUMNS.keys() <= existing
        if changed and getattr(connection, "dialect", "sqlite") == "postgresql":
            connection.execute("ALTER TABLE accounts ALTER COLUMN organization_type SET DEFAULT 'Unknown'")
        return _refresh_daily(connection, _day(observed), force=changed)


def refresh_daily_account_facts(connection, observed):
    from workflow_store import transaction

    day = _day(observed)
    if _daily_is_current(connection, day) or "facts_as_of" not in _columns(connection):
        return 0
    with transaction(connection):
        return _refresh_daily(connection, day)
