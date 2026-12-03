"""Project sensitive workflow events into the structured R2-12 audit log."""

import json


from crm_core.audit_history import ENTITY_ACTIONS, audit_time, clean_snapshot, project_event


BATCH_SIZE = 250


def append_audit_log(connection, event_id, user_id, account_id, action, details, at):
    if action not in ENTITY_ACTIONS:
        return
    at, verified = audit_time(at)
    entity, entity_id, before, after = project_event(action, account_id, details, user_id, at)
    connection.execute("""
        INSERT INTO audit_log(id, user_id, action, entity, entity_id, "before", "after", at, at_verified)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (event_id, user_id, action, entity, entity_id,
          _encode(before), _encode(after), at, verified))


def _encode(value):
    return json.dumps(value, sort_keys=True) if value is not None else None


def _decode(value):
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _batches(connection, sql, params=()):
    """Bound memory on both adapters, including the eager PostgreSQL adapter."""
    last_id = None
    while True:
        cursor = " AND id > ?" if last_id is not None else ""
        values = (*params, last_id) if cursor else params
        rows = connection.execute(sql + cursor + " ORDER BY id LIMIT ?", (*values, BATCH_SIZE)).fetchall()
        if not rows:
            return
        yield from rows
        last_id = rows[-1]["id"]


def _upgrade_existing_projection(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(audit_log)")}
    if "at_verified" in columns:
        return
    connection.execute("""ALTER TABLE audit_log ADD COLUMN at_verified INTEGER NOT NULL DEFAULT 1
                          CHECK (at_verified IN (0, 1))""")
    conflict = connection.execute("""
        SELECT a.id FROM audit_log a JOIN audit_events e ON a.id=e.id
        WHERE a.action <> e.action OR a.user_id <> e.actor_id ORDER BY a.id LIMIT 1
    """).fetchone()
    if conflict:
        raise ValueError(f"Audit entry {conflict['id']} conflicts with its recorded workflow event.")
    # Use the original snapshot: a merge may already have repointed audit_events.account_id.
    rows = _batches(connection, """SELECT id, action, at, CAST("before" AS TEXT) AS before_json,
                                   CAST("after" AS TEXT) AS after_json FROM audit_log WHERE 1=1""")
    for row in rows:
        at, verified = audit_time(row["at"])
        if row["action"] in ENTITY_ACTIONS:
            before, before_changed = _upgraded_snapshot(row["action"], row["before_json"])
            after, after_changed = _upgraded_snapshot(row["action"], row["after_json"])
            if at != row["at"] or not verified or before_changed or after_changed:
                connection.execute("""UPDATE audit_log SET at=?, at_verified=?, "before"=?, "after"=? WHERE id=?""",
                                   (at, verified, _encode(before), _encode(after), row["id"]))
        elif at != row["at"] or not verified:
            connection.execute("UPDATE audit_log SET at=?, at_verified=? WHERE id=?", (at, verified, row["id"]))


def _upgraded_snapshot(action, raw):
    old = _decode(raw)
    clean = clean_snapshot(action, old)
    # JSON null, scalars and arrays are different from a SQL NULL.
    return clean, old != clean or (raw is not None and clean is None)


def initialize_audit_log(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            action TEXT NOT NULL,
            entity TEXT NOT NULL,
            entity_id TEXT,
            "before" JSON,
            "after" JSON,
            at TEXT NOT NULL,
            at_verified INTEGER NOT NULL DEFAULT 1 CHECK (at_verified IN (0, 1))
        )
    """)
    _upgrade_existing_projection(connection)
    connection.execute("CREATE INDEX IF NOT EXISTS audit_log_actor_at ON audit_log(user_id, at, id)")
    connection.execute("CREATE INDEX IF NOT EXISTS audit_log_action_at ON audit_log(action, at, id)")
    actions = ", ".join("?" for _ in ENTITY_ACTIONS)
    rows = _batches(connection, f"""
        SELECT e.id, e.actor_id, e.account_id, e.action, e.details, e.created_at FROM audit_events e
        WHERE e.action IN ({actions}) AND NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.id = e.id)
    """, tuple(ENTITY_ACTIONS))
    for row in rows:
        append_audit_log(connection, row["id"], row["actor_id"], row["account_id"], row["action"],
                         _decode(row["details"]) or {}, row["created_at"])
