"""Current and historical ownership periods persisted beside account work."""

import json
from collections import defaultdict
from datetime import datetime, timezone


def end_assignment(db, account_id, at):
    db.execute("UPDATE assignments SET ended_at = ? WHERE account_id = ? AND ended_at IS NULL", (at, account_id))


def add_assignment(db, account_id, owner_id, actor_id, assigned_at, ended_at=None):
    db.execute("""INSERT INTO assignments(account_id, user_id, assigned_by, assigned_at, ended_at)
                  VALUES (?, ?, ?, ?, ?)""", (account_id, owner_id, actor_id, assigned_at, ended_at))


def _instant(value):
    """Return a comparable UTC instant only for trustworthy stored timestamps."""
    if not isinstance(value, str) or not value:
        return None
    try:
        observed = datetime.fromisoformat(value)
    except (ValueError, OverflowError):
        return None
    if observed.tzinfo is None:
        return None
    return observed.astimezone(timezone.utc)


def _retired_at(row):
    candidates = [
        (instant, value)
        for value in (row["merged_at"], row["deleted_at"])
        if (instant := _instant(value)) is not None
    ]
    return min(candidates, default=(None, None))


def _collapse_events(events):
    """Keep one deterministic transition per instant and remove same-owner retries."""
    by_time = {}
    for event in sorted(events, key=lambda item: (item["instant"], item["event_id"] or 0)):
        by_time[event["instant"]] = event
    collapsed = []
    for event in (by_time[key] for key in sorted(by_time)):
        if collapsed and collapsed[-1]["owner_id"] == event["owner_id"]:
            continue
        collapsed.append(event)
    return collapsed


def _current_owner_event(events, row, users, retired_instant):
    owner = row["owner_id"]
    owner = owner if type(owner) is int and owner in users else None
    if owner is None:
        return events

    assigned_at = row["assigned_at"]
    assigned_instant = _instant(assigned_at)
    if assigned_instant is not None and retired_instant is not None and assigned_instant > retired_instant:
        assigned_at = None
        assigned_instant = None

    if assigned_instant is not None:
        # account_work is the authoritative final state. Audit evidence at or
        # after its saved start either corroborates that state or conflicts
        # with it; never append an earlier account_work time after later audit.
        earlier = [event for event in events if event["instant"] < assigned_instant]
        matching = [
            event for event in events
            if event["instant"] == assigned_instant and event["owner_id"] == owner
        ]
        actor_id = matching[-1]["actor_id"] if matching else None
        return [*earlier, {
            "owner_id": owner, "actor_id": actor_id, "at": assigned_at,
            "instant": assigned_instant, "event_id": None,
        }]

    if not events:
        return [{
            "owner_id": owner, "actor_id": None, "at": None,
            "instant": None, "event_id": None,
        }]
    if events[-1]["owner_id"] == owner:
        return events

    # The final owner is known but its start is not. A NULL start records that
    # uncertainty without inventing a transition or overlapping audit periods.
    return [{
        "owner_id": owner, "actor_id": None, "at": None,
        "instant": None, "event_id": None,
    }]


def _periods_for(row, events, users):
    retired_instant, retired_at = _retired_at(row)
    events = [event for event in events if retired_instant is None or event["instant"] < retired_instant]
    owner = row["owner_id"]
    owner = owner if type(owner) is int and owner in users else None
    if owner is None and retired_instant is None:
        # An active unassigned account supplies no trustworthy end for its last
        # audit event. Retain only transitions whose end is proven by a later
        # event; never invent a current owner from the audit trail.
        events = _collapse_events(events)
        return [
            (event["owner_id"], event["actor_id"], event["at"], events[index + 1]["at"])
            for index, event in enumerate(events)
            if index + 1 < len(events)
        ]
    events = _collapse_events(_current_owner_event(_collapse_events(events), row, users, retired_instant))
    periods = []
    for index, event in enumerate(events):
        ended_at = events[index + 1]["at"] if index + 1 < len(events) else retired_at
        ended_instant = events[index + 1]["instant"] if index + 1 < len(events) else retired_instant
        if event["instant"] is not None and ended_instant is not None and event["instant"] >= ended_instant:
            continue
        periods.append((event["owner_id"], event["actor_id"], event["at"], ended_at))
    return periods


def _existing_periods(db):
    grouped = defaultdict(list)
    for period in db.execute("""
        SELECT id, account_id, user_id, assigned_by, assigned_at, ended_at
        FROM assignments ORDER BY account_id, id
    """):
        grouped[period["account_id"]].append(period)
    return grouped


def _safe_current_start(row, retired_instant, users):
    owner = row["owner_id"]
    if type(owner) is not int or owner not in users:
        return None, None
    assigned_instant = _instant(row["assigned_at"])
    if assigned_instant is None or retired_instant is not None and assigned_instant > retired_instant:
        return owner, None
    return owner, assigned_instant


def _matches_audit(period, events):
    start = _instant(period["assigned_at"])
    return any(
        event["instant"] == start
        and event["owner_id"] == period["user_id"]
        and event["actor_id"] == period["assigned_by"]
        for event in events
    )


def _reconcile_existing(db, account_id, row, existing, events, users):
    """Correct only boundaries proven by account_work; preserve every row ID."""
    retired_instant, retired_at = _retired_at(row)
    owner, assigned_instant = _safe_current_start(row, retired_instant, users)

    active = [period for period in existing if period["ended_at"] is None]
    closed_at_retirement = set()
    retirement_conflict = None
    if retired_instant is not None:
        for period in active:
            start = _instant(period["assigned_at"])
            if start is None or start < retired_instant:
                db.execute("UPDATE assignments SET ended_at = ? WHERE id = ?", (retired_at, period["id"]))
                closed_at_retirement.add(period["id"])
            else:
                retirement_conflict = "retirement is not after an active ownership period start"

    if owner is None:
        if retirement_conflict:
            return retirement_conflict
        if retired_instant is None and active:
            return "active period exists for a currently unassigned account"
        return None
    if retirement_conflict:
        return retirement_conflict
    if retired_instant is None and any(
        period["user_id"] == owner and period["ended_at"] is None for period in active
    ):
        return None
    if assigned_instant is None:
        return "current owner has no trustworthy assignment start"
    desired_end = retired_at
    for period in existing:
        if period["user_id"] == owner and _instant(period["assigned_at"]) == assigned_instant:
            # The exact final period already exists. Only a known retirement
            # may safely close it; never reopen or move its recorded start.
            ended_at = retired_at if period["id"] in closed_at_retirement else period["ended_at"]
            if retired_at is None:
                if ended_at is not None:
                    return "the current owner's matching period is already closed"
            elif ended_at != retired_at:
                if not _matches_audit(period, events):
                    return "the current owner's hand-recorded boundary conflicts with retirement"
                end = _instant(ended_at)
                if end is None or end != retired_instant:
                    db.execute("UPDATE assignments SET ended_at = ? WHERE id = ?", (retired_at, period["id"]))
            return None

    before = []
    ambiguous = False
    for period in existing:
        start = _instant(period["assigned_at"])
        end = _instant(period["ended_at"])
        if start is None or start >= assigned_instant:
            ambiguous = True
            break
        if period["ended_at"] is None or end is None or end > assigned_instant:
            before.append(period)
    if ambiguous or len(before) > 1:
        return "saved ownership periods conflict with the current assignment start"
    if before:
        if before[0]["ended_at"] is not None and not _matches_audit(before[0], events):
            return "a hand-recorded or merge-origin period has a conflicting known boundary"
        db.execute("UPDATE assignments SET ended_at = ? WHERE id = ?", (row["assigned_at"], before[0]["id"]))
    matching = [
        event for event in events
        if event["instant"] == assigned_instant and event["owner_id"] == owner
    ]
    actor_id = matching[-1]["actor_id"] if matching else None
    add_assignment(db, account_id, owner, actor_id, row["assigned_at"], ended_at=desired_end)
    return None


def initialize_assignment_history(db):
    history_existed = db.execute("PRAGMA table_info(assignments)").fetchone() is not None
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
    db.execute("""INSERT OR IGNORE INTO workflow_settings(key, value)
                  VALUES ('assignment_history_v1', '1')""")
    marker = db.execute("""INSERT OR IGNORE INTO workflow_settings(key, value)
                           VALUES ('assignment_history_v2', '1')""")
    if not marker.rowcount and history_existed:
        return

    current = {row["id"]: row for row in db.execute("""
        SELECT a.id, w.owner_id, w.assigned_at, m.merged_at, a.deleted_at
        FROM accounts a LEFT JOIN account_work w ON w.account_id = a.id
        LEFT JOIN account_merges m ON m.from_id = a.id
    """)}
    # Older merges repointed audit_events from every retired account to the
    # survivor.  Those pre-merge events no longer identify which account was
    # assigned, so they cannot truthfully be used as survivor history.
    merge_cutoffs = {}
    for row in db.execute("SELECT to_id, merged_at FROM account_merges"):
        instant = _instant(row["merged_at"])
        previous = merge_cutoffs.get(row["to_id"])
        if instant is not None and (previous is None or instant > previous):
            merge_cutoffs[row["to_id"]] = instant
    users = {row[0] for row in db.execute("SELECT id FROM users")}
    events = defaultdict(list)
    for row in db.execute("""SELECT id, account_id, actor_id, details, created_at FROM audit_events
                             WHERE action = 'assignment' AND account_id IS NOT NULL ORDER BY created_at, id"""):
        try:
            owner = json.loads(row["details"])["owner_id"]
        except (KeyError, TypeError, ValueError):
            continue
        account_id = row["account_id"]
        observed = _instant(row["created_at"])
        cutoff = merge_cutoffs.get(account_id)
        if observed is None or cutoff is not None and observed <= cutoff:
            continue
        if type(owner) is int and owner in users and account_id in current:
            actor = row["actor_id"] if row["actor_id"] in users else None
            events[account_id].append({
                "owner_id": owner, "actor_id": actor, "at": row["created_at"],
                "instant": observed, "event_id": row["id"],
            })

    saved_periods = _existing_periods(db)
    conflicts = []
    for account_id, row in sorted(current.items()):
        existing = saved_periods.get(account_id, ())
        if existing:
            reason = _reconcile_existing(db, account_id, row, existing, events[account_id], users)
            if reason:
                conflicts.append({
                    "account_id": account_id,
                    "period_ids": [period["id"] for period in existing],
                    "reason": reason,
                })
            continue
        for period in _periods_for(row, events[account_id], users):
            add_assignment(db, account_id, *period)
    db.execute("""
        INSERT INTO workflow_settings(key, value) VALUES ('assignment_history_v2_review', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
    """, (json.dumps(conflicts, sort_keys=True, separators=(",", ":")),))
