"""SQLite and PostgreSQL persistence for campaigns, plays, and sequencer events."""

import json
import sqlite3

from crm_core.campaign import EVENT_COUNTER_FIELDS, SEEDED_PLAYS
from crm_store import table_exists
from workflow_store import (
    audit, is_blocked, pause_restricted_campaign_members, save_suppression_rule, timestamp, transaction, utcnow,
)


SYSTEM_EMAIL = "sequencer-integration@nunify.invalid"
CAMPAIGNS = """
    SELECT c.*, c.view_id AS play_id, v.name AS view_name, v.is_play AS view_is_play,
           v.message_angle AS view_message_angle, u.name AS owner_name
    FROM campaigns c
    LEFT JOIN sales_views v ON v.id = c.view_id
    LEFT JOIN users u ON u.id = c.owner_id
"""
PLATFORM_CHECK = "CHECK (platform IN ('', 'cvent', 'unknown', 'none', 'unknown_or_none'))"
EVENT_WINDOW_CHECK = "CHECK (event_window IN ('', '0-3', '4-9', '10-18', 'none'))"
CHANNEL_CHECK = "CHECK (channel IN ('email', 'linkedin', 'call', 'multi'))"
CAMPAIGN_STATUS_CHECK = "CHECK (status IN ('draft', 'active', 'paused', 'done'))"
MEMBER_STATUS_CHECK = "CHECK (status IN ('active', 'paused', 'finished', 'removed'))"

SALES_VIEWS_DDL = f"""
CREATE TABLE IF NOT EXISTS sales_views (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    organization_type TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '' {PLATFORM_CHECK},
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL,
    is_play INTEGER NOT NULL DEFAULT 0 CHECK (is_play IN (0, 1)),
    description TEXT NOT NULL DEFAULT '',
    message_angle TEXT NOT NULL DEFAULT '',
    min_members BIGINT CHECK (min_members IS NULL OR min_members >= 0),
    event_window TEXT NOT NULL DEFAULT '' {EVENT_WINDOW_CHECK},
    seed_key TEXT UNIQUE,
    filters_json TEXT NOT NULL DEFAULT '{{}}'
);
"""
CAMPAIGNS_DDL = f"""
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    view_id INTEGER REFERENCES sales_views(id),
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT 'email' {CHANNEL_CHECK},
    sequencer_sequence_id TEXT NOT NULL DEFAULT '',
    owner_id INTEGER REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'draft' {CAMPAIGN_STATUS_CHECK}
);
"""
CAMPAIGN_MEMBERS_DDL = f"""
CREATE TABLE IF NOT EXISTS campaign_members (
    id INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    person_id INTEGER NOT NULL REFERENCES people(id),
    added_by INTEGER NOT NULL REFERENCES users(id),
    added_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' {MEMBER_STATUS_CHECK},
    removed_reason TEXT NOT NULL DEFAULT '',
    open_count INTEGER NOT NULL DEFAULT 0 CHECK (open_count >= 0),
    click_count INTEGER NOT NULL DEFAULT 0 CHECK (click_count >= 0),
    UNIQUE(campaign_id, person_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_campaign ON campaign_members(person_id) WHERE status = 'active';
"""
SEQUENCE_EVENTS_DDL = """
CREATE TABLE IF NOT EXISTS sequence_events (
    id TEXT PRIMARY KEY,
    member_id INTEGER NOT NULL REFERENCES campaign_members(id),
    event_type TEXT NOT NULL CHECK (event_type IN ('sent', 'opened', 'clicked', 'replied', 'bounced', 'unsubscribed')),
    payload_hash TEXT NOT NULL,
    activity_id INTEGER REFERENCES activities(id),
    occurred_at TEXT NOT NULL,
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS sequence_events_member ON sequence_events(member_id, event_type);
"""
CAMPAIGN_STEPS_DDL = """
CREATE TABLE IF NOT EXISTS campaign_steps (
    id INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    step_order INTEGER NOT NULL CHECK (step_order >= 1),
    day_offset INTEGER NOT NULL CHECK (day_offset >= 0),
    step_type TEXT NOT NULL CHECK (step_type IN ('linkedin_connect', 'linkedin_message', 'call')),
    instruction_text TEXT NOT NULL DEFAULT '',
    UNIQUE(campaign_id, step_order)
);
"""
SCHEMA = SALES_VIEWS_DDL + CAMPAIGNS_DDL + CAMPAIGN_MEMBERS_DDL + SEQUENCE_EVENTS_DDL + CAMPAIGN_STEPS_DDL


def _columns(connection, table):
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _pg_drop_check_constraints(connection, table, column_hint):
    rows = connection.execute("""
        SELECT c.conname
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = current_schema() AND t.relname = ? AND c.contype = 'c'
          AND pg_get_constraintdef(c.oid) LIKE ?
    """, (table, f"%{column_hint}%")).fetchall()
    for row in rows:
        name = row[0].replace('"', '""')
        connection.execute(f'ALTER TABLE "{table}" DROP CONSTRAINT "{name}"')


def _migrate_sales_views(connection):
    cols = _columns(connection, "sales_views")
    if not cols:
        return
    needs_upgrade = "seed_key" not in cols or "is_play" not in cols
    if getattr(connection, "dialect", "sqlite") == "postgresql":
        additions = {
            "is_play": "INTEGER NOT NULL DEFAULT 0 CHECK (is_play IN (0, 1))",
            "description": "TEXT NOT NULL DEFAULT ''",
            "message_angle": "TEXT NOT NULL DEFAULT ''",
            "min_members": "BIGINT CHECK (min_members IS NULL OR min_members >= 0)",
            "event_window": f"TEXT NOT NULL DEFAULT '' {EVENT_WINDOW_CHECK}",
            "seed_key": "TEXT UNIQUE",
        }
        for name, definition in additions.items():
            if name not in cols:
                connection.execute(f"ALTER TABLE sales_views ADD COLUMN {name} {definition}")
        if needs_upgrade:
            connection.execute("ALTER TABLE sales_views ALTER COLUMN created_by DROP NOT NULL")
            _pg_drop_check_constraints(connection, "sales_views", "platform")
            connection.execute(f"ALTER TABLE sales_views ADD CONSTRAINT sales_views_platform_check {PLATFORM_CHECK}")
        if "filters_json" not in cols:
            connection.execute("ALTER TABLE sales_views ADD COLUMN filters_json TEXT NOT NULL DEFAULT '{}'")
        return

    if not needs_upgrade:
        if "filters_json" not in cols:
            connection.execute("ALTER TABLE sales_views ADD COLUMN filters_json TEXT NOT NULL DEFAULT '{}'")
        return
    rows = connection.execute("SELECT * FROM sales_views").fetchall()
    old_cols = set(rows[0].keys()) if rows else cols
    fk_was_on = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    legacy_was_on = connection.execute("PRAGMA legacy_alter_table").fetchone()[0]
    if fk_was_on:
        connection.execute("PRAGMA foreign_keys = OFF")
    if not legacy_was_on:
        connection.execute("PRAGMA legacy_alter_table = ON")
    try:
        with transaction(connection):
            connection.execute("ALTER TABLE sales_views RENAME TO sales_views_pre_r502")
            connection.execute(SALES_VIEWS_DDL)
            for row in rows:
                connection.execute("""
                    INSERT INTO sales_views(
                        id, name, organization_type, platform, created_by, created_at,
                        is_play, description, message_angle, min_members, event_window, seed_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    row["id"], row["name"], row["organization_type"], row["platform"],
                    row["created_by"], row["created_at"],
                    row["is_play"] if "is_play" in old_cols else 0,
                    row["description"] if "description" in old_cols else "",
                    row["message_angle"] if "message_angle" in old_cols else "",
                    row["min_members"] if "min_members" in old_cols else None,
                    row["event_window"] if "event_window" in old_cols else "",
                    row["seed_key"] if "seed_key" in old_cols else None,
                ))
            connection.execute("DROP TABLE sales_views_pre_r502")
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise sqlite3.IntegrityError("Foreign key check failed while upgrading sales_views.")
    finally:
        if not legacy_was_on:
            connection.execute("PRAGMA legacy_alter_table = OFF")
        if fk_was_on:
            connection.execute("PRAGMA foreign_keys = ON")


def _migrate_campaigns(connection):
    cols = _columns(connection, "campaigns")
    if not cols:
        return
    additions = {
        "channel": f"TEXT NOT NULL DEFAULT 'email' {CHANNEL_CHECK}",
        "sequencer_sequence_id": "TEXT NOT NULL DEFAULT ''",
        "owner_id": "INTEGER REFERENCES users(id)",
        "status": f"TEXT NOT NULL DEFAULT 'draft' {CAMPAIGN_STATUS_CHECK}",
    }
    added_owner = "owner_id" not in cols
    for name, definition in additions.items():
        if name not in cols:
            connection.execute(f"ALTER TABLE campaigns ADD COLUMN {name} {definition}")
    if added_owner:
        connection.execute("UPDATE campaigns SET owner_id = created_by WHERE owner_id IS NULL")


def _add_member_counter_columns(connection):
    cols = _columns(connection, "campaign_members")
    if not cols:
        return
    for name in ("open_count", "click_count"):
        if name not in cols:
            connection.execute(
                f"ALTER TABLE campaign_members ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0 CHECK ({name} >= 0)"
            )


def _migrate_campaign_members(connection):
    cols = _columns(connection, "campaign_members")
    if not cols:
        return
    if "removed_reason" in cols:
        _add_member_counter_columns(connection)
        return
    if getattr(connection, "dialect", "sqlite") == "postgresql":
        connection.execute("ALTER TABLE campaign_members ADD COLUMN removed_reason TEXT NOT NULL DEFAULT ''")
        _pg_drop_check_constraints(connection, "campaign_members", "status")
        connection.execute(f"ALTER TABLE campaign_members ADD CONSTRAINT campaign_members_status_check {MEMBER_STATUS_CHECK}")
        _add_member_counter_columns(connection)
        return

    rows = connection.execute("SELECT * FROM campaign_members").fetchall()
    fk_was_on = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    legacy_was_on = connection.execute("PRAGMA legacy_alter_table").fetchone()[0]
    if fk_was_on:
        connection.execute("PRAGMA foreign_keys = OFF")
    if not legacy_was_on:
        connection.execute("PRAGMA legacy_alter_table = ON")
    try:
        with transaction(connection):
            connection.execute("ALTER TABLE campaign_members RENAME TO campaign_members_pre_r502")
            connection.executescript(CAMPAIGN_MEMBERS_DDL)
            for row in rows:
                connection.execute("""
                    INSERT INTO campaign_members(
                        id, campaign_id, person_id, added_by, added_at, status, removed_reason, open_count, click_count
                    ) VALUES (?, ?, ?, ?, ?, ?, '', 0, 0)
                """, (row["id"], row["campaign_id"], row["person_id"], row["added_by"], row["added_at"], row["status"]))
            connection.execute("DROP TABLE campaign_members_pre_r502")
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise sqlite3.IntegrityError("Foreign key check failed while upgrading campaign_members.")
    finally:
        if not legacy_was_on:
            connection.execute("PRAGMA legacy_alter_table = OFF")
        if fk_was_on:
            connection.execute("PRAGMA foreign_keys = ON")


def _seed_plays(connection):
    at = timestamp()
    for play in SEEDED_PLAYS:
        existing_key = connection.execute(
            "SELECT 1 FROM sales_views WHERE seed_key = ?", (play["seed_key"],)
        ).fetchone()
        if existing_key is not None:
            continue
        connection.execute("""
            INSERT OR IGNORE INTO sales_views(
                name, organization_type, platform, created_by, created_at,
                is_play, description, message_angle, min_members, event_window, seed_key
            ) VALUES (?, ?, ?, NULL, ?, 1, ?, ?, ?, ?, ?)
        """, (
            play["name"], play["organization_type"], play["platform"], at,
            play["description"], play["message_angle"], play["min_members"],
            play["event_window"], play["seed_key"],
        ))


def _migrate_task_campaign_links(connection):
    cols = _columns(connection, "tasks")
    if not cols:
        return
    additions = {
        "campaign_member_id": "INTEGER REFERENCES campaign_members(id)",
        "campaign_step_id": "INTEGER REFERENCES campaign_steps(id)",
    }
    for name, definition in additions.items():
        if name not in cols:
            connection.execute(f"ALTER TABLE tasks ADD COLUMN {name} {definition}")
    connection.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS tasks_campaign_member_step
        ON tasks(campaign_member_id, campaign_step_id)
        WHERE campaign_member_id IS NOT NULL AND campaign_step_id IS NOT NULL
    """)


def initialize(connection):
    connection.executescript(SCHEMA)
    if getattr(connection, "dialect", "sqlite") == "postgresql":
        with transaction(connection):
            _migrate_sales_views(connection)
            _migrate_campaigns(connection)
            _migrate_campaign_members(connection)
            _migrate_task_campaign_links(connection)
            _seed_plays(connection)
            pause_restricted_campaign_members(connection, utcnow())
    else:
        _migrate_sales_views(connection)
        _migrate_campaign_members(connection)
        with transaction(connection):
            _migrate_campaigns(connection)
            _migrate_task_campaign_links(connection)
            _seed_plays(connection)
            pause_restricted_campaign_members(connection, utcnow())


class CampaignStore:
    def __init__(self, connection):
        self.connection = connection

    def views(self, *, plays_only=False):
        where = " WHERE is_play = 1" if plays_only else ""
        return self.connection.execute(f"SELECT * FROM sales_views{where} ORDER BY is_play DESC, name").fetchall()

    def view(self, view_id):
        return self.connection.execute("SELECT * FROM sales_views WHERE id = ?", (view_id,)).fetchone()

    def campaigns(self):
        return self.connection.execute(CAMPAIGNS + " ORDER BY c.id DESC").fetchall()

    def campaign(self, campaign_id):
        return self.connection.execute(CAMPAIGNS + " WHERE c.id = ?", (campaign_id,)).fetchone()

    def active_owners(self):
        return self.connection.execute("""
            SELECT id, name, role FROM users
            WHERE active = 1 AND role IN ('admin', 'manager', 'sdr')
            ORDER BY LOWER(name), id
        """).fetchall()

    def owner_exists(self, owner_id):
        if type(owner_id) is not int:
            return False
        return self.connection.execute(
            "SELECT 1 FROM users WHERE id = ? AND active = 1 AND role IN ('admin', 'manager', 'sdr')",
            (owner_id,),
        ).fetchone() is not None

    def person(self, person_id):
        return self.connection.execute("SELECT * FROM people WHERE id = ? AND deleted_at IS NULL", (person_id,)).fetchone()

    def create_view(self, name, account_type, platform, actor_id, occurred_at,
                    *, is_play=False, description="", message_angle="", min_members=None, event_window="",
                    filters_json="{}"):
        cursor = self.connection.execute("""
            INSERT INTO sales_views(
                name, organization_type, platform, created_by, created_at,
                is_play, description, message_angle, min_members, event_window, filters_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (name) DO NOTHING
        """, (
            name, account_type, platform, actor_id, timestamp(occurred_at),
            int(bool(is_play)), description, message_angle, min_members, event_window, filters_json or "{}",
        ))
        return cursor.lastrowid if cursor.rowcount == 1 else None

    def update_play(self, view_id, *, name, description, message_angle, is_play):
        conflict = self.connection.execute(
            "SELECT 1 FROM sales_views WHERE LOWER(name) = LOWER(?) AND id <> ?",
            (name, view_id),
        ).fetchone()
        if conflict is not None:
            return False
        cursor = self.connection.execute("""
            UPDATE sales_views
            SET name = ?, description = ?, message_angle = ?, is_play = ?
            WHERE id = ?
        """, (name, description, message_angle, int(bool(is_play)), view_id))
        return cursor.rowcount == 1

    def create_campaign(self, name, view_id, actor_id, occurred_at,
                        *, channel="email", sequencer_sequence_id="", owner_id=None, status="draft"):
        cursor = self.connection.execute("""
            INSERT INTO campaigns(
                name, view_id, created_by, created_at, channel, sequencer_sequence_id, owner_id, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (name) DO NOTHING
        """, (
            name, view_id, actor_id, timestamp(occurred_at),
            channel, sequencer_sequence_id, actor_id if owner_id is None else owner_id, status,
        ))
        return cursor.lastrowid if cursor.rowcount == 1 else None

    def update_campaign(self, campaign_id, *, channel, sequencer_sequence_id, owner_id, status):
        self.connection.execute("""
            UPDATE campaigns
            SET channel = ?, sequencer_sequence_id = ?, owner_id = ?, status = ?
            WHERE id = ?
        """, (channel, sequencer_sequence_id, owner_id, status, campaign_id))

    def has_cvent_evidence(self, account_id):
        return self.connection.execute("""
            SELECT 1 FROM source_records WHERE account_id = ? AND source = 'cvent' LIMIT 1
        """, (account_id,)).fetchone() is not None

    def qualification_signals(self, account_id):
        row = self.connection.execute("SELECT signals FROM qualifications WHERE account_id = ?", (account_id,)).fetchone()
        return json.loads(row["signals"]) if row else []

    def is_blocked(self, account_id, person_id):
        return is_blocked(self.connection, account_id, person_id)

    def members(self, campaign_id):
        return self.connection.execute("""
            SELECT m.*, p.name AS person_name, p.persona AS person_persona,
                   a.id AS account_id, a.name AS account_name,
                   COUNT(CASE WHEN event.event_type = 'sent' THEN 1 END) AS sent,
                   COUNT(CASE WHEN event.event_type = 'replied' THEN 1 END) AS replies,
                   COUNT(CASE WHEN event.event_type IN ('bounced', 'unsubscribed') THEN 1 END) AS blocked
            FROM campaign_members m
            JOIN people p ON p.id = m.person_id
            JOIN accounts a ON a.id = p.account_id
            LEFT JOIN sequence_events event ON event.member_id = m.id
            WHERE m.campaign_id = ? AND a.deleted_at IS NULL AND p.deleted_at IS NULL
            GROUP BY m.id, p.name, p.persona, a.id, a.name
        """, (campaign_id,)).fetchall()

    def member_by_id(self, campaign_id, member_id):
        return self.connection.execute("""
            SELECT m.*, p.account_id
            FROM campaign_members m
            JOIN people p ON p.id = m.person_id
            WHERE m.campaign_id = ? AND m.id = ? AND p.deleted_at IS NULL
        """, (campaign_id, member_id)).fetchone()

    def member_row(self, campaign_id, person_id):
        return self.connection.execute("""
            SELECT * FROM campaign_members WHERE campaign_id = ? AND person_id = ?
        """, (campaign_id, person_id)).fetchone()

    def active_in_other_campaign(self, campaign_id, person_id):
        return self.connection.execute("""
            SELECT 1 FROM campaign_members
            WHERE person_id = ? AND status = 'active' AND campaign_id <> ?
        """, (person_id, campaign_id)).fetchone() is not None

    def memberships_for_person(self, person_id):
        return self.connection.execute("""
            SELECT m.*, c.name AS campaign_name, c.status AS campaign_status, c.channel,
                   c.sequencer_sequence_id
            FROM campaign_members m
            JOIN campaigns c ON c.id = m.campaign_id
            WHERE m.person_id = ?
            ORDER BY CASE m.status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, m.id DESC
        """, (person_id,)).fetchall()

    def memberships_for_account(self, account_id):
        return self.connection.execute("""
            SELECT m.*, c.name AS campaign_name
            FROM campaign_members m
            JOIN campaigns c ON c.id = m.campaign_id
            JOIN people p ON p.id = m.person_id
            WHERE p.account_id = ? AND p.deleted_at IS NULL
            ORDER BY CASE m.status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, m.id DESC
        """, (account_id,)).fetchall()

    def available_people(self, campaign_id):
        return self.connection.execute("""
            SELECT p.* FROM people p
            WHERE p.deleted_at IS NULL AND p.unlocked = 1 AND p.email_verified = 1 AND NOT EXISTS (
                SELECT 1 FROM campaign_members m
                WHERE m.person_id = p.id
                  AND ((m.campaign_id = ? AND m.status IN ('active', 'paused')) OR m.status = 'active')
            )
            ORDER BY p.name
        """, (campaign_id,)).fetchall()

    def insert_member(self, campaign_id, person_id, actor_id, occurred_at):
        cursor = self.connection.execute("""
            INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at)
            VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING
        """, (campaign_id, person_id, actor_id, timestamp(occurred_at)))
        return cursor.rowcount == 1

    def reactivate_member(self, member_id, actor_id, occurred_at):
        try:
            cursor = self.connection.execute("""
                UPDATE campaign_members
                SET status = 'active', removed_reason = '', added_by = ?, added_at = ?
                WHERE id = ? AND status IN ('finished', 'removed')
            """, (actor_id, timestamp(occurred_at), member_id))
            return cursor.rowcount == 1
        except sqlite3.IntegrityError:
            return False

    def update_member_status(self, member_id, status, removed_reason):
        try:
            cursor = self.connection.execute("""
                UPDATE campaign_members SET status = ?, removed_reason = ? WHERE id = ?
            """, (status, removed_reason, member_id))
            return cursor.rowcount == 1
        except sqlite3.IntegrityError:
            return False

    def mark_in_sequence(self, person_id):
        self.connection.execute("""
            UPDATE people SET outreach_status = 'in_sequence', status = 'in_sequence' WHERE id = ?
        """, (person_id,))

    def membership_exists(self, campaign_id, person_id):
        return self.connection.execute("""
            SELECT 1 FROM campaign_members WHERE campaign_id = ? AND person_id = ?
        """, (campaign_id, person_id)).fetchone() is not None

    def event_hash(self, event_id):
        row = self.connection.execute("SELECT payload_hash FROM sequence_events WHERE id = ?", (event_id,)).fetchone()
        return row["payload_hash"] if row is not None else None

    def event_member(self, member_id):
        return self.connection.execute("""
            SELECT p.id, p.account_id, p.email, p.status, p.outreach_status, p.do_not_contact, w.stage
            FROM campaign_members m JOIN people p ON p.id = m.person_id
            LEFT JOIN account_work w ON w.account_id = p.account_id WHERE m.id = ?
        """, (member_id,)).fetchone()

    def system_actor(self):
        self.connection.execute("""
            INSERT INTO users(name, email, role, timezone, password_hash, active)
            VALUES ('Sequencer integration', ?, 'sdr', 'UTC', '', 0) ON CONFLICT (email) DO NOTHING
        """, (SYSTEM_EMAIL,))
        return self.connection.execute("SELECT id, active FROM users WHERE email = ?", (SYSTEM_EMAIL,)).fetchone()

    def _enqueue_stop_intents(self, paused_members, *, event_member_id, external_contact_id, reason, observed_at):
        if not paused_members or not table_exists(self.connection, "sequencer_stop_intents"):
            return
        now_ts = timestamp(observed_at)
        seen = set()
        for row in paused_members:
            mid = row["id"]
            if mid in seen:
                continue
            seen.add(mid)
            ext_contact = external_contact_id if mid == event_member_id else ""
            ext_seq = (row["sequencer_sequence_id"] or "").strip()
            self.connection.execute("""
                INSERT INTO sequencer_stop_intents(
                    member_id, person_id, external_contact_id, external_sequence_id,
                    reason, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                ON CONFLICT (member_id, reason) DO NOTHING
            """, (mid, row["person_id"], ext_contact, ext_seq, reason, now_ts, now_ts))

    def save_event(self, event_id, member_id, event_type, note, content_hash,
                   occurred_at, received_at, member, actor_id, plan, *, external_contact_id=""):
        activity_id = None
        if plan.outcome:
            activity_id = self.connection.execute("""
                INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note,
                                       occurred_at, source)
                VALUES (?, ?, ?, 'email', ?, ?, ?, ?, 'webhook')
            """, (member["account_id"], member["id"], actor_id, plan.outcome,
                  plan.direction, note, timestamp(occurred_at))).lastrowid
        paused_members = []
        if plan.pause:
            paused_members.extend(self.connection.execute("""
                SELECT m.id, m.person_id, c.sequencer_sequence_id
                FROM campaign_members m
                JOIN campaigns c ON c.id = m.campaign_id
                WHERE m.person_id = ? AND m.status = 'active'
            """, (member["id"],)).fetchall())
            self.connection.execute(
                "UPDATE campaign_members SET status = 'paused' WHERE person_id = ? AND status = 'active'",
                (member["id"],),
            )
        if plan.person_status is not None or plan.suppression:
            self.connection.execute("""
                UPDATE people SET outreach_status = COALESCE(?, outreach_status), status = COALESCE(?, status),
                    do_not_contact = CASE WHEN ? = 1 THEN 1 ELSE do_not_contact END WHERE id = ?
            """, (plan.person_status, plan.person_status, int(bool(plan.suppression)), member["id"]))
        if plan.stage is not None:
            self.connection.execute("UPDATE account_work SET stage = ? WHERE account_id = ?", (plan.stage, member["account_id"]))
        if plan.suppression and member["email"]:
            paused_members.extend(self.connection.execute("""
                SELECT m.id, m.person_id, c.sequencer_sequence_id
                FROM campaign_members m
                JOIN campaigns c ON c.id = m.campaign_id
                WHERE m.person_id IN (SELECT id FROM people WHERE email = ?) AND m.status = 'active'
            """, (member["email"],)).fetchall())
            self.connection.execute("""
                UPDATE campaign_members SET status = 'paused'
                WHERE person_id IN (SELECT id FROM people WHERE email = ?) AND status = 'active'
            """, (member["email"],))
            save_suppression_rule(self.connection, "email", member["email"], plan.suppression, actor_id,
                                     received_at, source="sequencer")
        self._enqueue_stop_intents(
            paused_members,
            event_member_id=member_id,
            external_contact_id=external_contact_id,
            reason=event_type,
            observed_at=received_at,
        )
        self.connection.execute("""
            INSERT INTO sequence_events(id, member_id, event_type, payload_hash, activity_id, occurred_at, received_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (event_id, member_id, event_type, content_hash, activity_id,
              timestamp(occurred_at), timestamp(received_at)))
        counter_column = EVENT_COUNTER_FIELDS.get(event_type)
        if counter_column is not None:
            self.connection.execute(
                f"UPDATE campaign_members SET {counter_column} = {counter_column} + 1 WHERE id = ?",
                (member_id,),
            )

    def audit(self, actor_id, account_id, action, details, occurred_at):
        audit(self.connection, actor_id, account_id, action, details, now=occurred_at)

    def steps_for_campaign(self, campaign_id):
        return self.connection.execute("""
            SELECT * FROM campaign_steps WHERE campaign_id = ? ORDER BY step_order ASC
        """, (campaign_id,)).fetchall()

    def create_campaign_step(self, campaign_id, *, day_offset, step_type, instruction_text):
        next_order = self.connection.execute(
            "SELECT COALESCE(MAX(step_order), 0) + 1 FROM campaign_steps WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchone()[0]
        step_id = self.connection.execute("""
            INSERT INTO campaign_steps(campaign_id, step_order, day_offset, step_type, instruction_text)
            VALUES (?, ?, ?, ?, ?)
        """, (campaign_id, next_order, day_offset, step_type, instruction_text)).lastrowid
        return step_id, next_order

    def active_step_members(self):
        return self.connection.execute("""
            SELECT m.id, m.campaign_id, m.person_id, m.added_at,
                   p.name AS person_name, p.account_id,
                   w.owner_id, u.timezone AS owner_timezone
            FROM campaign_members m
            JOIN campaigns c ON c.id = m.campaign_id
            JOIN people p ON p.id = m.person_id
            JOIN accounts a ON a.id = p.account_id
            JOIN account_work w ON w.account_id = a.id
            JOIN users u ON u.id = w.owner_id
            WHERE m.status = 'active' AND c.status = 'active'
              AND a.deleted_at IS NULL AND p.deleted_at IS NULL AND w.owner_id IS NOT NULL
            ORDER BY m.id ASC
        """).fetchall()

    def next_incomplete_step(self, campaign_id, member_id):
        return self.connection.execute("""
            SELECT cs.* FROM campaign_steps cs
            LEFT JOIN tasks t
                ON t.campaign_step_id = cs.id
               AND t.campaign_member_id = ?
               AND t.status = 'done'
            WHERE cs.campaign_id = ? AND t.id IS NULL
            ORDER BY cs.step_order ASC
            LIMIT 1
        """, (member_id, campaign_id)).fetchone()

    def previous_step_completion(self, campaign_id, member_id, before_step_order):
        return self.connection.execute("""
            SELECT t.completed_at FROM tasks t
            JOIN campaign_steps cs ON cs.id = t.campaign_step_id
            WHERE t.campaign_member_id = ?
              AND cs.campaign_id = ?
              AND cs.step_order < ?
              AND t.status = 'done'
            ORDER BY cs.step_order DESC
            LIMIT 1
        """, (member_id, campaign_id, before_step_order)).fetchone()

    def step_task_exists(self, member_id, step_id):
        return self.connection.execute("""
            SELECT 1 FROM tasks WHERE campaign_member_id = ? AND campaign_step_id = ?
        """, (member_id, step_id)).fetchone() is not None

    def create_step_task(self, *, account_id, person_id, owner_id, campaign_member_id, campaign_step_id,
                         title, kind, note, due_on, due_at, created_at):
        cursor = self.connection.execute("""
            INSERT INTO tasks(
                account_id, person_id, owner_id, title, kind, note, due_on, due_at,
                created_at, status, campaign_member_id, campaign_step_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)
            ON CONFLICT DO NOTHING
        """, (
            account_id, person_id, owner_id, title, kind, note, due_on, due_at,
            timestamp(created_at), campaign_member_id, campaign_step_id,
        ))
        return cursor.rowcount == 1
