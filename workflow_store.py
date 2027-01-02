"""Sales records, account scope, and transaction helpers."""

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from werkzeug.security import generate_password_hash

from crm_core.access import account_relation as relation_for_account
from crm_core.account_facts import verified_event_date
from crm_core.contacts import normalized_linkedin_profile
from crm_core.growth import ACCOUNT_STAGES, EMAIL
from crm_core.outreach_status import BLOCKED_OUTREACH_STATUSES, OUTREACH_STATUSES, normalize_legacy_outreach_status
from crm_core.suppression import contact_has_restriction, matching_rule
from crm_core.suppression_metadata import REASON_CODES, legacy_reason_metadata, rule_reason_text
from crm_core.task_fields import TASK_KINDS, activity_task_kind, task_due_at
from organization_identity import matches_domain
from account_identity_schema import initialize_account_identity
from account_redirects import account_aliases
from assignment_history_store import initialize_assignment_history
from audit_log_store import append_audit_log, initialize_audit_log
from suppression_projection import ensure_account_projection, refresh_account_suppression, suppression_rules


SUPPRESSION_SEED_DOMAINS = (
    "cvent.com", "cventevents.com", "cvent-production.com", "*.cventevents.com",
)
SUPPRESSION_REASON_CHECK = "CONSTRAINT suppression_reason_valid CHECK (reason IN (" + ", ".join(
    f"'{code}'" for code in REASON_CODES
) + "))"
SUPPRESSION_METADATA_COLUMNS = {
    "source": "TEXT NOT NULL DEFAULT 'manual'",
    "reason_note": "TEXT NOT NULL DEFAULT ''",
    "removed_at": "TEXT",
}
OUTREACH_STATUS_COLUMN = "TEXT NOT NULL DEFAULT 'not_contacted' CHECK (outreach_status IN (" + ", ".join(
    f"'{state}'" for state in OUTREACH_STATUSES
) + "))"
ACTIVITY_SOURCE_COLUMN = "TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual', 'webhook'))"
TASK_KIND_COLUMN = "TEXT NOT NULL DEFAULT 'other' CHECK (kind IN (" + ", ".join(
    f"'{kind}'" for kind in TASK_KINDS
) + "))"
TASK_METADATA_COLUMNS = {
    "kind": TASK_KIND_COLUMN, "note": "TEXT NOT NULL DEFAULT ''", "due_at": "TEXT",
    "created_at": "TEXT", "completed_at": "TEXT",
}
SUPPRESSION_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS suppression (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('domain', 'email', 'account')),
    value TEXT NOT NULL COLLATE NOCASE,
    reason TEXT NOT NULL,
    source {SUPPRESSION_METADATA_COLUMNS["source"]},
    reason_note {SUPPRESSION_METADATA_COLUMNS["reason_note"]},
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL,
    removed_at {SUPPRESSION_METADATA_COLUMNS["removed_at"]},
    protection_owner TEXT GENERATED ALWAYS AS (
        CASE WHEN source = 'hubspot' THEN 'hubspot' ELSE 'local' END
    ) STORED,
    {SUPPRESSION_REASON_CHECK},
    UNIQUE (kind, value, protection_owner)
);
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    role TEXT NOT NULL CHECK (role IN ('admin', 'manager', 'sdr', 'ae')),
    timezone TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    daily_unlock_quota INTEGER NOT NULL DEFAULT 25 CHECK (daily_unlock_quota >= 0)
);
CREATE TABLE IF NOT EXISTS account_work (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id),
    owner_id INTEGER REFERENCES users(id),
    stage TEXT NOT NULL DEFAULT 'discovered',
    revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
    assigned_at TEXT,
    disqualification_reason TEXT
);
CREATE INDEX IF NOT EXISTS account_work_owner ON account_work(owner_id);
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    name TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    email TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'not_contacted',
    outreach_status {OUTREACH_STATUS_COLUMN},
    do_not_contact INTEGER NOT NULL DEFAULT 0 CHECK (do_not_contact IN (0, 1)),
    persona TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT 'manual',
    unlocked INTEGER NOT NULL DEFAULT 0 CHECK (unlocked IN (0, 1)),
    email_verified INTEGER NOT NULL DEFAULT 0 CHECK (email_verified IN (0, 1)),
    phone TEXT NOT NULL DEFAULT '',
    linkedin_url TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
    details_revision INTEGER NOT NULL DEFAULT 0 CHECK (details_revision >= 0),
    deleted_at TEXT,
    deleted_by INTEGER REFERENCES users(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS people_account_email ON people(account_id, email) WHERE email != '';
CREATE TABLE IF NOT EXISTS activities (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    person_id INTEGER REFERENCES people(id),
    actor_id INTEGER NOT NULL REFERENCES users(id),
    channel TEXT NOT NULL,
    outcome TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound', 'internal')),
    note TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL,
    request_key TEXT,
    request_hash TEXT,
    acknowledged_at TEXT,
    acknowledged_by INTEGER REFERENCES users(id),
    source {ACTIVITY_SOURCE_COLUMN},
    UNIQUE (actor_id, request_key)
);
CREATE INDEX IF NOT EXISTS activities_account ON activities(account_id, occurred_at);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    person_id INTEGER REFERENCES people(id),
    owner_id INTEGER NOT NULL REFERENCES users(id),
    activity_id INTEGER UNIQUE REFERENCES activities(id),
    title TEXT NOT NULL,
    due_on TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'snoozed')),
    kind {TASK_METADATA_COLUMNS["kind"]},
    note {TASK_METADATA_COLUMNS["note"]},
    due_at {TASK_METADATA_COLUMNS["due_at"]},
    created_at {TASK_METADATA_COLUMNS["created_at"]},
    completed_at {TASK_METADATA_COLUMNS["completed_at"]},
    created_by INTEGER REFERENCES users(id),
    request_key TEXT,
    request_hash TEXT
);
CREATE INDEX IF NOT EXISTS tasks_owner_due ON tasks(owner_id, due_on);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY,
    actor_id INTEGER NOT NULL REFERENCES users(id),
    account_id INTEGER REFERENCES accounts(id),
    action TEXT NOT NULL,
    details TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_events_account_name_change ON audit_events(account_id)
    WHERE action = 'account_name_changed';
{SUPPRESSION_SCHEMA}
CREATE TABLE IF NOT EXISTS workflow_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

SAVED_CVENT_EVENT = "TRIM(e.source_id) <> '' AND SUBSTR(e.source_id, 1, 8) <> 'company:'"

ACCOUNT_QUERY = f"""
    SELECT a.*, COALESCE(w.stage, 'discovered') AS stage, w.owner_id,
           w.assigned_at, COALESCE(w.revision, 0) AS revision,
           u.name AS owner_name, u.timezone AS owner_timezone,
           (SELECT MIN(start_date_iso) FROM cvent_read e
            WHERE e.company_id = a.id AND e.start_date_iso >= ? AND {SAVED_CVENT_EVENT}) AS next_event
    FROM accounts a
    LEFT JOIN account_work w ON w.account_id = a.id
    LEFT JOIN users u ON u.id = w.owner_id
    WHERE a.deleted_at IS NULL AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)
"""

DEMO_PASSWORD = "nunify-demo"
DEMO_USERS = (
    ("Morgan Manager", "manager@example.test", "manager", "Asia/Kolkata"),
    ("Riya Rao", "riya@example.test", "sdr", "Asia/Kolkata"),
    ("Jordan Lee", "jordan@example.test", "sdr", "America/New_York"),
    ("Alex AE", "ae@example.test", "ae", "America/New_York"),
    ("Avery Admin", "admin@example.test", "admin", "Asia/Kolkata"),
)


def utcnow():
    return datetime.now(timezone.utc)


def timestamp(now=None):
    return (now or utcnow()).astimezone(timezone.utc).isoformat(timespec="microseconds")


def local_date(user, now=None):
    return (now or utcnow()).astimezone(ZoneInfo(user["timezone"])).date()


@contextmanager
def transaction(connection):
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        yield


def _legacy_suppression_row(rule, columns):
    reason, original = legacy_reason_metadata(rule["reason"])
    note = (rule["reason_note"] if "reason_note" in columns else "") or original
    is_seed = (
        rule["created_by"] is None and rule["kind"] == "domain" and reason == "competitor"
        and rule["value"].lower() in SUPPRESSION_SEED_DOMAINS
    )
    source = (rule["source"] if "source" in columns else "") or ("seed" if is_seed else "legacy")
    removed_at = rule["removed_at"] if "removed_at" in columns else None
    return (rule["id"], rule["kind"], rule["value"], reason, source, note,
            rule["created_by"], rule["created_at"], removed_at)


def _migrate_suppression_metadata(connection):
    postgres = getattr(connection, "dialect", "sqlite") == "postgresql"
    schema_query = "PRAGMA table_info(suppression)" if postgres else "PRAGMA table_xinfo(suppression)"
    columns = {row[1] for row in connection.execute(schema_query)}
    missing = SUPPRESSION_METADATA_COLUMNS.keys() - columns
    owner_missing = "protection_owner" not in columns
    if not missing and not owner_missing:
        return False

    rows = [_legacy_suppression_row(rule, columns) for rule in connection.execute("SELECT * FROM suppression")]
    if postgres:
        for column, definition in SUPPRESSION_METADATA_COLUMNS.items():
            if column in missing:
                connection.execute(f"ALTER TABLE suppression ADD COLUMN {column} {definition}")
        if missing:
            connection.executemany("""
                UPDATE suppression SET reason = ?, source = ?, reason_note = ? WHERE id = ?
            """, [(row[3], row[4], row[5], row[0]) for row in rows])
            connection.execute(f"ALTER TABLE suppression ADD {SUPPRESSION_REASON_CHECK}")
        if owner_missing:
            connection.execute("""
                ALTER TABLE suppression ADD COLUMN protection_owner TEXT GENERATED ALWAYS AS (
                    CASE WHEN source = 'hubspot' THEN 'hubspot' ELSE 'local' END
                ) STORED
            """)
            connection.execute("ALTER TABLE suppression DROP CONSTRAINT IF EXISTS suppression_kind_value_key")
            connection.execute("ALTER TABLE suppression ADD UNIQUE (kind, value, protection_owner)")
    else:
        connection.execute("ALTER TABLE suppression RENAME TO suppression_pre_r101")
        connection.execute(SUPPRESSION_SCHEMA)
        connection.executemany("""
            INSERT INTO suppression(id, kind, value, reason, source, reason_note, created_by, created_at, removed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, rows)
        connection.execute("DROP TABLE suppression_pre_r101")
    return True


def _install_account_stage_guards(connection):
    installed = connection.execute("""
        INSERT INTO workflow_settings(key, value) VALUES ('account_stage_guards_v1', '2')
        ON CONFLICT (key) DO UPDATE SET value=excluded.value
        WHERE workflow_settings.value != excluded.value
    """)
    if not installed.rowcount:
        return
    stages = ", ".join(f"'{stage}'" for stage in ACCOUNT_STAGES)
    # Allow an existing legacy stage to follow its work record through a merge or reassignment.
    recognized = f"""NEW.stage IN ({stages})
        OR EXISTS (SELECT 1 FROM account_work WHERE stage = NEW.stage)"""
    if getattr(connection, "dialect", "sqlite") == "postgresql":
        connection.execute(f"""
            CREATE OR REPLACE FUNCTION check_account_work_stage() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NOT ({recognized}) THEN
                    RAISE EXCEPTION 'Unsupported account stage' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
        """)
        connection.execute("DROP TRIGGER IF EXISTS account_work_stage_guard ON account_work")
        connection.execute("""
            CREATE TRIGGER account_work_stage_guard
            BEFORE INSERT OR UPDATE OF stage ON account_work
            FOR EACH ROW EXECUTE FUNCTION check_account_work_stage()
        """)
    else:
        for name, event in (("insert", "INSERT"), ("update", "UPDATE OF stage")):
            connection.execute(f"DROP TRIGGER IF EXISTS account_work_stage_guard_{name}")
            connection.execute(f"""
                CREATE TRIGGER account_work_stage_guard_{name} BEFORE {event} ON account_work
                WHEN NOT ({recognized})
                BEGIN SELECT RAISE(ABORT, 'Unsupported account stage'); END
            """)


def _migrate_outreach_status(connection):
    if "outreach_status" in {column[1] for column in connection.execute("PRAGMA table_info(people)")}:
        return
    connection.execute(f"ALTER TABLE people ADD COLUMN outreach_status {OUTREACH_STATUS_COLUMN}")
    people = [(row, normalize_legacy_outreach_status(row["status"]), row["email"].strip().lower().rstrip("."))
              for row in connection.execute("SELECT id, account_id, status, email, do_not_contact FROM people")]
    # Restore address-level opt-outs before using campaign membership to infer outreach state.
    opt_outs = {email for _, status, email in people
                if status == "opted_out" and len(email) <= 254 and EMAIL.fullmatch(email)}
    suppressed_emails = {rule["value"].casefold() for rule in suppression_rules(connection) if rule["kind"] == "email"}
    observed = utcnow()
    for email in sorted(opt_outs):
        if email.casefold() not in suppressed_emails:
            save_suppression_rule(connection, "email", email, "opt_out", None, observed, source="outreach")
            suppressed_emails.add(email.casefold())

    enrolled = set()
    if connection.execute("PRAGMA table_info(campaign_members)").fetchone():
        enrolled = {row[0] for row in connection.execute("SELECT person_id FROM campaign_members WHERE status = 'active'")}

    updates = []
    for person, status, _ in people:
        legacy_status = person["status"].strip().casefold()
        blocked = int(bool(person["do_not_contact"] or status in BLOCKED_OUTREACH_STATUSES
                           or legacy_status == "do_not_contact"))
        if (legacy_status == "not_contacted" and not blocked and person["id"] in enrolled
                and not suppression_reason(connection, person["account_id"], person["id"])):
            status = "in_sequence"
        if status != "not_contacted" or blocked != person["do_not_contact"]:
            updates.append((status, blocked, person["id"]))
    if updates:
        connection.executemany("UPDATE people SET outreach_status = ?, do_not_contact = ? WHERE id = ?", updates)


def _migrate_activity_source(connection):
    if "source" in {column[1] for column in connection.execute("PRAGMA table_info(activities)")}:
        return
    connection.execute(f"ALTER TABLE activities ADD COLUMN source {ACTIVITY_SOURCE_COLUMN}")
    if connection.execute("PRAGMA table_info(sequence_events)").fetchone():
        connection.execute("""
            UPDATE activities SET source = 'webhook'
            WHERE id IN (SELECT activity_id FROM sequence_events WHERE activity_id IS NOT NULL)
        """)


def _recorded_task_time(value):
    try:
        observed = datetime.fromisoformat(value)
        return timestamp(observed) if observed.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _task_creation_audit(connection):
    observed = {}
    for event in connection.execute("""
        SELECT actor_id, details, created_at FROM audit_events WHERE action = 'task_created' ORDER BY id
    """):
        try:
            task_id = json.loads(event["details"])["task_id"]
        except (TypeError, ValueError, KeyError):
            continue
        created_at = _recorded_task_time(event["created_at"])
        if type(task_id) is int and created_at:
            observed.setdefault((task_id, event["actor_id"]), created_at)
    return observed


def _backfill_task_due_at(due_on, timezone_name):
    if timezone_name:
        try:
            return task_due_at(due_on, timezone_name)
        except (ValueError, ZoneInfoNotFoundError):
            # Legacy rows keep their original date when the date or timezone cannot be verified.
            return None
    return None


def _migrate_task_metadata(connection):
    existing = {column[1] for column in connection.execute("PRAGMA table_info(tasks)")}
    added = [column for column in TASK_METADATA_COLUMNS if column not in existing]
    for column in added:
        connection.execute(f"ALTER TABLE tasks ADD COLUMN {column} {TASK_METADATA_COLUMNS[column]}")

    # Old completion dates are unknown. Backfill only fields this transaction added.
    fields = [column for column in added if column != "completed_at"]
    if not fields:
        return
    observed = _task_creation_audit(connection) if "created_at" in fields else {}
    rows = connection.execute("""
        SELECT t.id, t.created_by, t.due_on, a.channel, a.note, a.occurred_at,
               COALESCE(u.timezone, assignee.timezone) AS due_timezone
        FROM tasks t
        LEFT JOIN activities a ON a.id = t.activity_id
        LEFT JOIN account_work w ON w.account_id = t.account_id
        LEFT JOIN users u ON u.id = w.owner_id
        JOIN users assignee ON assignee.id = t.owner_id
    """)
    updates = []
    for row in rows:
        values = {
            "kind": activity_task_kind(row["channel"]), "note": row["note"] or "",
            "due_at": _backfill_task_due_at(row["due_on"], row["due_timezone"]),
            "created_at": _recorded_task_time(row["occurred_at"]) or observed.get((row["id"], row["created_by"])),
        }
        updates.append((*[values[field] for field in fields], row["id"]))
    if updates:
        assignments = ", ".join(f"{field} = ?" for field in fields)
        connection.executemany(f"UPDATE tasks SET {assignments} WHERE id = ?", updates)


def initialize(connection):
    connection.executescript(SCHEMA)
    with transaction(connection):
        if any(row[1] == "daily_credit_quota" for row in connection.execute("PRAGMA table_info(users)")):
            connection.execute("ALTER TABLE users RENAME COLUMN daily_credit_quota TO daily_unlock_quota")
        _install_account_stage_guards(connection)
        if not connection.execute("PRAGMA table_info(account_merges)").fetchone():
            initialize_account_identity(connection)
        columns_to_add = {
            "people": {
                "phone": "TEXT NOT NULL DEFAULT ''",
                "linkedin_url": "TEXT NOT NULL DEFAULT '' COLLATE NOCASE",
                "details_revision": "INTEGER NOT NULL DEFAULT 0 CHECK (details_revision >= 0)",
                "deleted_at": "TEXT",
                "deleted_by": "INTEGER REFERENCES users(id)",
            },
            "accounts": {
                "deleted_by": "INTEGER REFERENCES users(id)",
            },
            "account_work": {
                "disqualification_reason": "TEXT",
            },
            "tasks": {
                "created_by": "INTEGER REFERENCES users(id)",
                "request_key": "TEXT",
                "request_hash": "TEXT",
            },
        }
        for table, columns in columns_to_add.items():
            existing = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for column, definition in columns.items():
                if column not in existing:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS people_account_linkedin
            ON people(account_id, linkedin_url) WHERE linkedin_url != ''
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS tasks_creation_request
            ON tasks(created_by, request_key) WHERE request_key IS NOT NULL
        """)
        metadata_changed = _migrate_suppression_metadata(connection)
        seeded = connection.execute("""
            INSERT OR IGNORE INTO workflow_settings(key, value) VALUES ('suppression_seed', '1')
        """)
        if seeded.rowcount:
            connection.executemany("""
                INSERT OR IGNORE INTO suppression(kind, value, reason, source, created_at)
                VALUES ('domain', ?, 'competitor', 'seed', ?)
            """, [(domain, timestamp()) for domain in SUPPRESSION_SEED_DOMAINS])
        normalized_hosts = connection.execute("""
            INSERT OR IGNORE INTO workflow_settings(key, value) VALUES ('suppression_idn_hosts', '1')
        """)
        company_domains = connection.execute("""
            INSERT OR IGNORE INTO workflow_settings(key, value) VALUES ('suppression_company_domains', '1')
        """)
        projection_changed = ensure_account_projection(connection)
        if projection_changed or metadata_changed or seeded.rowcount or normalized_hosts.rowcount or company_domains.rowcount:
            refresh_account_suppression(connection)
        _migrate_outreach_status(connection)
        _migrate_activity_source(connection)
        _migrate_task_metadata(connection)
        initialize_assignment_history(connection)
        initialize_audit_log(connection)


def seed_demo_users(connection):
    with transaction(connection):
        for name, email, role, zone in DEMO_USERS:
            if not connection.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                connection.execute(
                    "INSERT INTO users(name, email, role, timezone, password_hash) VALUES (?, ?, ?, ?, ?)",
                    (name, email, role, zone, generate_password_hash(DEMO_PASSWORD)),
                )


def account_rows(connection, today, account_id=None):
    if account_id is None:
        rows = connection.execute(ACCOUNT_QUERY + " ORDER BY a.id", (today,))
        return [_account_for_day(connection, row, today) for row in rows]
    row = connection.execute(ACCOUNT_QUERY + " AND a.id = ?", (today, account_id)).fetchone()
    return _account_for_day(connection, row, today) if row else None


def _account_for_day(connection, row, today):
    account = dict(row)
    if account.get("facts_as_of") == str(today):
        account["next_event"] = account["next_event_date"]
    elif account["next_event"] is not None and verified_event_date(account["next_event"]) is None:
        dates = connection.execute(f"""
            SELECT e.start_date_iso FROM cvent_read e
            WHERE e.company_id = ? AND e.start_date_iso >= ? AND {SAVED_CVENT_EVENT} ORDER BY e.start_date_iso
        """, (account["id"], today))
        account["next_event"] = next((item[0] for item in dates if verified_event_date(item[0])), None)
    return account


def active_coverage(connection, account, now=None):
    at = timestamp(now)
    return connection.execute("""
        SELECT c.*, u.name AS rep_name FROM coverages c JOIN users u ON u.id = c.rep_id
        WHERE c.account_id = ? AND c.owner_id = ? AND c.cancelled_at IS NULL
          AND c.starts_at <= ? AND c.ends_at > ? AND u.active = 1
        ORDER BY c.starts_at LIMIT 1
    """, (account["id"], account["owner_id"], at, at)).fetchone()


def account_relation(connection, account, user, now=None):
    return relation_for_account(account, user, lambda row: active_coverage(connection, row, now))


def save_suppression_rule(connection, kind, value, reason, actor_id, observed_at, *,
                          source="manual", reason_note="", refresh=True):
    owner = "hubspot" if source == "hubspot" else "local"
    prior = None
    if actor_id is not None:
        prior = connection.execute("""
            SELECT kind, value, reason, source, removed_at FROM suppression
            WHERE kind = ? AND value = ? AND protection_owner = ?
        """, (kind, value, owner)).fetchone()
    result = connection.execute("""
        INSERT INTO suppression(kind, value, reason, source, reason_note, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (kind, value, protection_owner) DO UPDATE SET reason = excluded.reason,
            source = excluded.source, reason_note = excluded.reason_note,
            created_by = excluded.created_by, created_at = excluded.created_at, removed_at = NULL
        WHERE suppression.removed_at IS NOT NULL
    """, (kind, value, reason, source, reason_note, actor_id, timestamp(observed_at)))
    if not result.rowcount:
        return None
    if refresh and kind in ("domain", "account"):
        refresh_account_suppression(connection)
    pause_restricted_campaign_members(connection, observed_at, actor_id=actor_id)
    rule_id = connection.execute("""
        SELECT id FROM suppression WHERE kind = ? AND value = ? AND protection_owner = ?
    """, (kind, value, owner)).fetchone()[0]
    if actor_id is not None:
        audit(connection, actor_id, int(value) if kind == "account" else None, "suppression_add", {
            "rule_id": rule_id, "before": dict(prior) if prior else None,
            "after": {"kind": kind, "value": value, "reason": reason, "source": source, "removed_at": None},
        }, observed_at)
    return rule_id


def _people_outreach_select(connection, prefix=""):
    has_col = "outreach_status" in {row[1] for row in connection.execute("PRAGMA table_info(people)")}
    return f"{prefix}outreach_status" if has_col else "NULL AS outreach_status"


def pause_restricted_campaign_members(connection, observed_at, *, actor_id=None, person_id=None):
    if not connection.execute("PRAGMA table_info(campaign_members)").fetchone():
        return
    parameters = () if person_id is None else (person_id,)
    person_filter = "" if person_id is None else " AND p.id = ?"
    outreach_col = _people_outreach_select(connection, "p.")
    members = connection.execute(f"""
        SELECT m.id, m.campaign_id, p.id AS person_id, p.account_id, p.email,
               p.status, {outreach_col}, p.do_not_contact, a.domain
        FROM campaign_members m JOIN people p ON p.id = m.person_id
        JOIN accounts a ON a.id = p.account_id
        WHERE m.status = 'active'
    """ + person_filter, parameters).fetchall()
    if not members:
        return
    aliases = account_aliases(connection, (member["account_id"] for member in members))
    rules = suppression_rules(connection)
    for member in members:
        account_id = member["account_id"]
        rule = matching_rule(rules, account_id, member["domain"], (member["email"],),
                             aliases=aliases.get(account_id, ()))
        if rule is None and not contact_has_restriction(member):
            continue
        result = connection.execute("UPDATE campaign_members SET status = 'paused' WHERE id = ? AND status = 'active'",
                                    (member["id"],))
        if result.rowcount:
            if connection.execute("PRAGMA table_info(sequencer_stop_intents)").fetchone():
                seq_row = connection.execute(
                    "SELECT sequencer_sequence_id FROM campaigns WHERE id = ?", (member["campaign_id"],),
                ).fetchone()
                ext_seq = (seq_row["sequencer_sequence_id"] or "") if seq_row else ""
                now_ts = timestamp(observed_at)
                connection.execute(
                    """INSERT OR IGNORE INTO sequencer_stop_intents
                       (member_id, person_id, external_contact_id, external_sequence_id, reason, state, created_at, updated_at)
                       VALUES (?, ?, '', ?, 'suppressed', 'pending', ?, ?)""",
                    (member["id"], member["person_id"], ext_seq, now_ts, now_ts),
                )
            audit(connection, actor_id, account_id, "campaign_member_status_changed", {
                "campaign_id": member["campaign_id"], "person_id": member["person_id"],
                "previous_status": "active", "status": "paused", "reason": "suppression",
                "rule_id": rule["id"] if rule is not None else None,
            }, observed_at)


def suppression_reason(connection, account_id, person_id=None, *, candidate_email=None):
    account = connection.execute("SELECT domain, deleted_at FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if account is None:
        return None
    if account["deleted_at"]:
        return "Company deleted"
    outreach_col = _people_outreach_select(connection)
    person = connection.execute(
        f"SELECT email, status, {outreach_col}, do_not_contact, deleted_at FROM people WHERE id = ? AND account_id = ?",
        (person_id, account_id),
    ).fetchone() if person_id is not None else None
    if person and person["deleted_at"]:
        return "Contact deleted"
    if person and contact_has_restriction(person):
        return "Contact marked do not contact"
    emails = (person["email"] if person else "", candidate_email)
    aliases = account_aliases(connection, (account_id,)).get(account_id, ())
    rule = matching_rule(suppression_rules(connection), account_id, account["domain"], emails, aliases=aliases)
    return rule_reason_text(rule) if rule is not None else None


def is_blocked(connection, account_id, person_id=None, *, candidate_email=None):
    return bool(suppression_reason(connection, account_id, person_id, candidate_email=candidate_email))


def audit(connection, user_id, account_id, action, details, now=None):
    at = timestamp(now)
    event = connection.execute("""
        INSERT INTO audit_events(actor_id, account_id, action, details, created_at) VALUES (?, ?, ?, ?, ?)
    """, (user_id, account_id, action, json.dumps(details, sort_keys=True), at))
    append_audit_log(connection, event.lastrowid, user_id, account_id, action, details, at)
