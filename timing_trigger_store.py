"""SQLite and PostgreSQL persistence for R5-06 planning-window timing triggers."""

import json

from crm_core.account_facts import verified_event_date
from crm_core.timing_triggers import (
    DEFAULT_PLANNING_MAX_MONTHS,
    DEFAULT_PLANNING_MIN_MONTHS,
    validate_planning_window,
)
from workflow_store import SAVED_CVENT_EVENT, account_rows, audit, is_blocked, timestamp


SETTINGS_KEY = "planning_window"
LAST_RUN_KEY = "timing_triggers_last_day"
SYSTEM_EMAIL = "timing-triggers@nunify.invalid"


def load_planning_window(
    connection,
    default_min: int = DEFAULT_PLANNING_MIN_MONTHS,
    default_max: int = DEFAULT_PLANNING_MAX_MONTHS,
) -> tuple[int, int]:
    row = connection.execute(
        "SELECT value FROM workflow_settings WHERE key = ?",
        (SETTINGS_KEY,),
    ).fetchone()
    if row is None or not row["value"]:
        return default_min, default_max
    try:
        data = json.loads(row["value"])
        return validate_planning_window(data["min_months"], data["max_months"])
    except (ValueError, KeyError, TypeError):
        return default_min, default_max


def save_planning_window(connection, actor_id: int, min_raw, max_raw, observed_at, *,
                         default_min: int = DEFAULT_PLANNING_MIN_MONTHS,
                         default_max: int = DEFAULT_PLANNING_MAX_MONTHS) -> tuple[int, int]:
    min_months, max_months = validate_planning_window(min_raw, max_raw)
    before_min, before_max = load_planning_window(connection, default_min, default_max)
    payload = json.dumps({"min_months": min_months, "max_months": max_months})
    connection.execute(
        """
        INSERT INTO workflow_settings(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (SETTINGS_KEY, payload),
    )
    audit(
        connection,
        actor_id,
        None,
        "planning_window_updated",
        {
            "before": {"min_months": before_min, "max_months": before_max},
            "after": {"min_months": min_months, "max_months": max_months},
        },
        observed_at,
    )
    return min_months, max_months


class SqlTimingTriggerStore:
    def __init__(self, connection):
        self.connection = connection

    def last_run_day(self):
        row = self.connection.execute(
            "SELECT value FROM workflow_settings WHERE key = ?",
            (LAST_RUN_KEY,),
        ).fetchone()
        return row["value"] if row else None

    def mark_run_day(self, day_iso: str):
        self.connection.execute(
            """
            INSERT INTO workflow_settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (LAST_RUN_KEY, day_iso),
        )

    def system_actor_id(self) -> int:
        self.connection.execute(
            """
            INSERT INTO users(name, email, role, timezone, password_hash, active)
            VALUES ('Timing triggers', ?, 'sdr', 'UTC', '', 0)
            ON CONFLICT (email) DO NOTHING
            """,
            (SYSTEM_EMAIL,),
        )
        return self.connection.execute(
            "SELECT id FROM users WHERE email = ?",
            (SYSTEM_EMAIL,),
        ).fetchone()["id"]

    def owned_window_candidates(self, today_iso: str, start_iso: str, end_iso: str) -> list[dict]:
        """Select owned accounts whose canonical next event falls inside [start_iso, end_iso].

        Reuses workflow_store.account_rows() / _account_for_day() so facts_as_of,
        SAVED_CVENT_EVENT, and verified_event_date fallback stay identical to Today
        and Assignments.
        """
        active_owners = {
            row["id"]
            for row in self.connection.execute("SELECT id FROM users WHERE active = 1")
        }
        candidates = []
        for account in account_rows(self.connection, today_iso):
            owner_id = account["owner_id"]
            if owner_id is None or owner_id not in active_owners:
                continue
            event_day = verified_event_date(account["next_event"])
            if event_day is None:
                continue
            event_iso = event_day.isoformat()
            if event_iso < today_iso or not (start_iso <= event_iso <= end_iso):
                continue
            event_row = self.connection.execute(
                f"""
                SELECT e.event_name
                FROM cvent_read e
                WHERE e.company_id = ?
                  AND e.start_date_iso = ?
                  AND {SAVED_CVENT_EVENT}
                ORDER BY e.id
                LIMIT 1
                """,
                (account["id"], event_iso),
            ).fetchone()
            event_name = event_row["event_name"] if event_row and event_row["event_name"] else None
            candidates.append({
                "account_id": account["id"],
                "owner_id": owner_id,
                "owner_timezone": account["owner_timezone"],
                "next_event": event_iso,
                "event_name": event_name,
            })
        return candidates

    def is_blocked(self, account_id: int) -> bool:
        return bool(is_blocked(self.connection, account_id))

    def has_activity_since(self, account_id: int, cutoff) -> bool:
        return self.connection.execute(
            """
            SELECT 1 FROM activities
            WHERE account_id = ? AND occurred_at >= ?
            LIMIT 1
            """,
            (account_id, timestamp(cutoff)),
        ).fetchone() is not None

    def task_exists(self, created_by: int, request_key: str) -> bool:
        return self.connection.execute(
            """
            SELECT 1 FROM tasks
            WHERE created_by = ? AND request_key = ?
            LIMIT 1
            """,
            (created_by, request_key),
        ).fetchone() is not None

    def create_timing_task(
        self,
        *,
        account_id: int,
        owner_id: int,
        created_by: int,
        request_key: str,
        title: str,
        due_on: str,
        due_at: str,
        created_at,
        note: str,
    ):
        self.connection.execute(
            """
            INSERT INTO tasks(account_id, owner_id, title, due_on, due_at, status,
                              kind, note, created_at, created_by, request_key)
            VALUES (?, ?, ?, ?, ?, 'open', 'research', ?, ?, ?, ?)
            """,
            (
                account_id,
                owner_id,
                title,
                due_on,
                due_at,
                note,
                timestamp(created_at),
                created_by,
                request_key,
            ),
        )
