"""Current and historical ownership periods persisted beside account work."""

import json
from collections import defaultdict


def end_assignment(db, account_id, at):
    db.execute("UPDATE assignments SET ended_at = ? WHERE account_id = ? AND ended_at IS NULL", (at, account_id))


def add_assignment(db, account_id, owner_id, actor_id, assigned_at, ended_at=None):
    db.execute("""INSERT INTO assignments(account_id, user_id, assigned_by, assigned_at, ended_at)
                  VALUES (?, ?, ?, ?, ?)""", (account_id, owner_id, actor_id, assigned_at, ended_at))


def initialize_assignment_history(db):
    db.execute("""CREATE TABLE IF NOT EXISTS assignments (
        id INTEGER PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES accounts(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        assigned_by INTEGER REFERENCES users(id),
        assigned_at TEXT,
        ended_at TEXT
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS assignments_one_active
                  ON assignments(account_id) WHERE ended_at IS NULL""")
    marker = db.execute("""INSERT OR IGNORE INTO workflow_settings(key, value)
                           VALUES ('assignment_history_v1', '1')""")
    if not marker.rowcount:
        return

    current = {row["id"]: row for row in db.execute("""
        SELECT a.id, w.owner_id, w.assigned_at, COALESCE(m.merged_at, a.deleted_at) AS retired_at
        FROM accounts a LEFT JOIN account_work w ON w.account_id = a.id
        LEFT JOIN account_merges m ON m.from_id = a.id
    """)}
    users = {row[0] for row in db.execute("SELECT id FROM users")}
    events = defaultdict(list)
    for row in db.execute("""SELECT account_id, actor_id, details, created_at FROM audit_events
                             WHERE action = 'assignment' AND account_id IS NOT NULL ORDER BY created_at, id"""):
        try:
            owner = json.loads(row["details"])["owner_id"]
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(owner, int) and owner in users and row["account_id"] in current:
            events[row["account_id"]].append((owner, row["actor_id"], row["created_at"]))

    for account_id, row in current.items():
        saved = events[account_id]
        owner, assigned_at, retired_at = row["owner_id"], row["assigned_at"], row["retired_at"]
        for before, after in zip(saved, saved[1:]):
            add_assignment(db, account_id, *before, ended_at=after[2])
        if saved:
            last = saved[-1]
            if retired_at or last[0] == owner:
                add_assignment(db, account_id, *last, ended_at=retired_at)
                continue
            if assigned_at and assigned_at >= last[2]:
                add_assignment(db, account_id, *last, ended_at=assigned_at)
        if owner in users:
            add_assignment(db, account_id, owner, None, assigned_at, ended_at=retired_at)
