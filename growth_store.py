"""SQL adapters for qualification, outreach restrictions and enrichment."""

import hashlib
import json
import os
from datetime import datetime, timezone
from decimal import Decimal

from account_classification_store import SqlAccountClassificationStore
from account_facts_store import crm_business_day, refresh_account_facts
from credit_ledger_store import initialize_credit_ledger
from account_export_store import ACTIVE_SDR_TEAM
from credit_reporting_store import credit_sum_function
from crm_core.account_facts import parse_member_lower_bound, verified_event_date
from crm_core.credit_ledger import parse_credits
from crm_core.fit_scoring import (
    FitEvidence, matches_conference_terms, merged_scoring_weights,
)
from crm_core.growth import (
    DEFAULT_RULES, candidate_apollo_id, local_day, merged_qualification_rules, repeatable_search_id,
    score_qualification,
)
from crm_store import table_exists
from organization_identity import normalized_words
from suppression_projection import refresh_account_suppression
from workflow_store import (
    SAVED_CVENT_EVENT, account_relation, account_rows, audit, save_suppression_rule, suppression_reason,
    suppression_rules, timestamp, transaction, utcnow,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS qualifications (
    account_id INTEGER PRIMARY KEY REFERENCES accounts(id),
    score INTEGER,
    signals TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    override INTEGER CHECK (override IN (0, 1)),
    breakdown_json TEXT NOT NULL DEFAULT '[]',
    rules_version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS account_signals (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    signal_type TEXT NOT NULL,
    signal_value TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    evidence_url TEXT NOT NULL DEFAULT '',
    observed_at TEXT NOT NULL,
    confidence TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'low')),
    source TEXT NOT NULL DEFAULT 'website_crawl',
    UNIQUE (account_id, source, signal_type)
);
CREATE INDEX IF NOT EXISTS account_signals_account ON account_signals(account_id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    identity_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    location TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'website_crawl',
    observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS event_orgs (
    event_id INTEGER NOT NULL REFERENCES events(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    role TEXT NOT NULL DEFAULT 'host' CHECK (role IN ('host', 'client', 'producer', 'sponsor', 'venue')),
    PRIMARY KEY (event_id, account_id, role)
);
CREATE INDEX IF NOT EXISTS event_orgs_account ON event_orgs(account_id);
CREATE TABLE IF NOT EXISTS qualification_jobs (
    id INTEGER PRIMARY KEY,
    requested_by INTEGER NOT NULL REFERENCES users(id),
    scope TEXT NOT NULL CHECK (scope IN ('all', 'cvent', 'directory', 'both')),
    state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'failed', 'done')),
    policy_json TEXT NOT NULL,
    planning_start INTEGER NOT NULL,
    planning_end INTEGER NOT NULL,
    observed_at TEXT NOT NULL,
    observed_day TEXT NOT NULL,
    total INTEGER NOT NULL DEFAULT 0,
    last_account_id INTEGER NOT NULL DEFAULT 0,
    processed INTEGER NOT NULL DEFAULT 0,
    scored INTEGER NOT NULL DEFAULT 0,
    qualified INTEGER NOT NULL DEFAULT 0,
    suppressed INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    finished_at TEXT,
    job_kind TEXT NOT NULL DEFAULT 'qualification',
    force_recrawl INTEGER NOT NULL DEFAULT 0 CHECK (force_recrawl IN (0, 1)),
    crawled INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    failed_accounts INTEGER NOT NULL DEFAULT 0,
    target_account_id INTEGER REFERENCES accounts(id),
    lease_until TEXT,
    lease_token TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS qualification_jobs_one_active
    ON qualification_jobs((1)) WHERE state IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS qualification_job_accounts (
    job_id INTEGER NOT NULL REFERENCES qualification_jobs(id),
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    status TEXT NOT NULL DEFAULT 'pending',
    pages_fetched INTEGER NOT NULL DEFAULT 0,
    error_code TEXT NOT NULL DEFAULT '',
    error TEXT,
    retryable INTEGER NOT NULL DEFAULT 0 CHECK (retryable IN (0, 1)),
    attempts INTEGER NOT NULL DEFAULT 0,
    finished_at TEXT,
    PRIMARY KEY (job_id, account_id)
);
CREATE TABLE IF NOT EXISTS credit_jobs (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    person_id INTEGER REFERENCES people(id),
    actor_id INTEGER NOT NULL REFERENCES users(id),
    action TEXT NOT NULL CHECK (action IN ('people_search', 'email_unlock')),
    state TEXT NOT NULL CHECK (state IN ('queued', 'processing', 'failed', 'done', 'blocked')),
    on_day TEXT NOT NULL,
    budget_day TEXT NOT NULL,
    request_key TEXT NOT NULL UNIQUE,
    auto INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    lease_until TEXT,
    lease_token TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS credit_jobs_open
ON credit_jobs(account_id, action, COALESCE(person_id, 0)) WHERE state IN ('queued', 'processing', 'failed');
"""


def initialize(connection):
    connection.executescript(SCHEMA)
    with transaction(connection):
        fields = {row["name"] for row in connection.execute("PRAGMA table_info(credit_jobs)")}
        if "budget_day" not in fields:
            connection.execute("ALTER TABLE credit_jobs ADD COLUMN budget_day TEXT NOT NULL DEFAULT ''")
            connection.execute("UPDATE credit_jobs SET budget_day = substr(created_at, 1, 10)")
        if "reconciliation_required" not in fields:
            connection.execute("""
                ALTER TABLE credit_jobs ADD COLUMN reconciliation_required INTEGER NOT NULL DEFAULT 0
                CHECK (reconciliation_required IN (0, 1))
            """)
        people_fields = {row["name"] for row in connection.execute("PRAGMA table_info(people)")}
        if "apollo_person_id" not in people_fields:
            connection.execute("ALTER TABLE people ADD COLUMN apollo_person_id TEXT")
        account_fields = {row["name"] for row in connection.execute("PRAGMA table_info(accounts)")}
        for column, definition in (
            ("website_crawled_at", "TEXT"),
            ("website_crawl_status", "TEXT NOT NULL DEFAULT ''"),
            ("website_crawl_error", "TEXT NOT NULL DEFAULT ''"),
        ):
            if column not in account_fields:
                connection.execute(f"ALTER TABLE accounts ADD COLUMN {column} {definition}")
        job_fields = {row["name"] for row in connection.execute("PRAGMA table_info(qualification_jobs)")}
        for column, definition in (
            ("job_kind", "TEXT NOT NULL DEFAULT 'qualification'"),
            ("force_recrawl", "INTEGER NOT NULL DEFAULT 0 CHECK (force_recrawl IN (0, 1))"),
            ("crawled", "INTEGER NOT NULL DEFAULT 0"),
            ("skipped", "INTEGER NOT NULL DEFAULT 0"),
            ("failed_accounts", "INTEGER NOT NULL DEFAULT 0"),
            ("target_account_id", "INTEGER REFERENCES accounts(id)"),
            ("lease_until", "TEXT"),
            ("lease_token", "TEXT"),
        ):
            if column not in job_fields:
                connection.execute(f"ALTER TABLE qualification_jobs ADD COLUMN {column} {definition}")
        job_account_fields = {row["name"] for row in connection.execute("PRAGMA table_info(qualification_job_accounts)")}
        for column, definition in (
            ("status", "TEXT NOT NULL DEFAULT 'pending'"),
            ("pages_fetched", "INTEGER NOT NULL DEFAULT 0"),
            ("error_code", "TEXT NOT NULL DEFAULT ''"),
            ("error", "TEXT"),
            ("retryable", "INTEGER NOT NULL DEFAULT 0 CHECK (retryable IN (0, 1))"),
            ("attempts", "INTEGER NOT NULL DEFAULT 0"),
            ("finished_at", "TEXT"),
        ):
            if column not in job_account_fields:
                connection.execute(f"ALTER TABLE qualification_job_accounts ADD COLUMN {column} {definition}")
        qual_fields = {row["name"] for row in connection.execute("PRAGMA table_info(qualifications)")}
        for column, definition in (
            ("breakdown_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("rules_version", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if column not in qual_fields:
                connection.execute(f"ALTER TABLE qualifications ADD COLUMN {column} {definition}")
        _migrate_qualifications_nullable_score(connection)
        if table_exists(connection, "account_work"):
            work_fields = {row["name"] for row in connection.execute("PRAGMA table_info(account_work)")}
            if "disqualification_reason" not in work_fields:
                connection.execute("ALTER TABLE account_work ADD COLUMN disqualification_reason TEXT")
        initialize_credit_ledger(connection)


def _migrate_qualifications_nullable_score(connection):
    """Allow override-only rows (score IS NULL) when staff override unscored accounts while scoring is OFF."""
    dialect = getattr(connection, "dialect", "sqlite")
    if dialect == "sqlite":
        info = connection.execute("PRAGMA table_info(qualifications)").fetchall()
        score_col = next((row for row in info if row[1] == "score"), None)
        if score_col is None or not score_col[3]:
            return
        columns = {row[1] for row in info}
        breakdown_expr = "breakdown_json" if "breakdown_json" in columns else "'[]'"
        version_expr = "rules_version" if "rules_version" in columns else "1"
        connection.execute("""
            CREATE TABLE qualifications_new (
                account_id INTEGER PRIMARY KEY REFERENCES accounts(id),
                score INTEGER,
                signals TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                override INTEGER CHECK (override IN (0, 1)),
                breakdown_json TEXT NOT NULL DEFAULT '[]',
                rules_version INTEGER NOT NULL DEFAULT 1
            )
        """)
        connection.execute(f"""
            INSERT INTO qualifications_new(account_id, score, signals, observed_at, override, breakdown_json, rules_version)
            SELECT account_id, score, signals, observed_at, override, {breakdown_expr}, {version_expr}
            FROM qualifications
        """)
        connection.execute("DROP TABLE qualifications")
        connection.execute("ALTER TABLE qualifications_new RENAME TO qualifications")
    else:
        row = connection.execute("""
            SELECT is_nullable FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = 'qualifications' AND column_name = 'score'
        """).fetchone()
        if row is not None and str(row[0]).upper() == "NO":
            connection.execute("ALTER TABLE qualifications ALTER COLUMN score DROP NOT NULL")


def recalculate_scored_accounts(connection, account_ids, *, observed=None, planning=(4, 9)):
    """Recalculate fit scores only for active accounts that already have a qualification record."""
    if not account_ids or not table_exists(connection, "qualifications"):
        return 0
    ids = sorted({acc_id for acc_id in account_ids if acc_id is not None})
    if not ids:
        return 0
    rows = connection.execute("""
        SELECT q.account_id
        FROM qualifications q
        JOIN accounts a ON a.id = q.account_id
        WHERE q.account_id IN (SELECT value FROM json_each(?))
          AND q.score IS NOT NULL
          AND a.deleted_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)
        ORDER BY q.account_id
    """, (json.dumps(ids),)).fetchall()
    if not rows:
        return 0
    store = SqlGrowthStore(connection)
    obs = observed or utcnow()
    for row in rows:
        store.recalculate_account_fit(row["account_id"], observed=obs, planning=planning)
    return len(rows)


def reconcile_suppression_qualification_changes(
    connection, suppressed_ids, unsuppressed_ids, *, observed=None, planning=(4, 9),
):
    """Sync qualification overrides/stages after account suppression transitions without zeroing fit scores."""
    store = SqlGrowthStore(connection)
    obs = observed or utcnow()
    if suppressed_ids:
        suppressed_json = json.dumps(sorted(set(suppressed_ids)))
        if store._has_table("qualifications"):
            connection.execute("""
                UPDATE qualifications
                SET override = NULL
                WHERE account_id IN (SELECT value FROM json_each(?))
                  AND override IS NOT NULL
            """, (suppressed_json,))
        if store._has_table("account_work"):
            work_cols = store._table_columns("account_work")
            if "disqualification_reason" in work_cols:
                connection.execute("""
                    UPDATE account_work
                    SET stage = 'disqualified',
                        disqualification_reason = 'suppressed',
                        revision = revision + 1
                    WHERE account_id IN (SELECT value FROM json_each(?))
                      AND owner_id IS NULL
                      AND stage IN ('discovered', 'qualified', 'disqualified')
                      AND (stage <> 'disqualified' OR disqualification_reason IS NULL OR disqualification_reason <> 'suppressed')
                """, (suppressed_json,))
                if store._has_table("qualifications"):
                    merge_guard = (
                        "AND NOT EXISTS (SELECT 1 FROM account_merges m WHERE m.from_id = q.account_id)"
                        if store._has_table("account_merges")
                        else ""
                    )
                    connection.execute(f"""
                        INSERT INTO account_work(account_id, stage, disqualification_reason, revision)
                        SELECT q.account_id, 'disqualified', 'suppressed', 1
                        FROM qualifications q
                        JOIN accounts a ON a.id = q.account_id
                        WHERE q.account_id IN (SELECT value FROM json_each(?))
                          AND a.deleted_at IS NULL
                          AND NOT EXISTS (SELECT 1 FROM account_work w WHERE w.account_id = q.account_id)
                          {merge_guard}
                        ON CONFLICT(account_id) DO NOTHING
                    """, (suppressed_json,))
            else:
                connection.execute("""
                    UPDATE account_work
                    SET stage = 'disqualified', revision = revision + 1
                    WHERE account_id IN (SELECT value FROM json_each(?))
                      AND owner_id IS NULL
                      AND stage IN ('discovered', 'qualified')
                """, (suppressed_json,))
    if unsuppressed_ids:
        unsuppressed_json = json.dumps(sorted(set(unsuppressed_ids)))
        if store._has_table("account_work") and "disqualification_reason" in store._table_columns("account_work"):
            no_qual_guard = (
                "AND NOT EXISTS (SELECT 1 FROM qualifications q WHERE q.account_id = account_work.account_id)"
                if store._has_table("qualifications")
                else ""
            )
            connection.execute(f"""
                UPDATE account_work
                SET stage = 'discovered',
                    disqualification_reason = NULL,
                    revision = revision + 1
                WHERE account_id IN (SELECT value FROM json_each(?))
                  AND owner_id IS NULL
                  AND stage = 'disqualified'
                  AND disqualification_reason = 'suppressed'
                  {no_qual_guard}
            """, (unsuppressed_json,))
        recalculate_scored_accounts(connection, unsuppressed_ids, observed=obs, planning=planning)


class SqlGrowthStore:
    def __init__(self, connection, *, clock=None):
        self.connection = connection
        self._clock = clock or utcnow
        self._tables_cache = {}
        self._columns_cache = {}

    def _has_table(self, name):
        cached = self._tables_cache.get(name)
        if cached is None:
            cached = table_exists(self.connection, name)
            self._tables_cache[name] = cached
        return cached

    def _table_columns(self, name):
        cols = self._columns_cache.get(name)
        if cols is None:
            cols = frozenset(row["name"] for row in self.connection.execute(f"PRAGMA table_info({name})"))
            self._columns_cache[name] = cols
        return cols

    def atomic(self):
        return transaction(self.connection)

    def rules(self):
        row = self.connection.execute("SELECT value FROM workflow_settings WHERE key = 'qualification'").fetchone()
        return merged_qualification_rules(json.loads(row["value"]) if row else None)

    def active_personas(self):
        from persona_store import SqlPersonaStore

        return SqlPersonaStore(self.connection).list_personas(active_only=True)

    def save_rules(self, config):
        self.connection.execute("""
            INSERT INTO workflow_settings(key, value) VALUES ('qualification', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (json.dumps(config),))

    def evidence(self, account_id):
        rows = self.connection.execute("""
            SELECT source, source_url, details_json FROM source_records WHERE account_id = ? ORDER BY id
        """, (account_id,))
        return [dict(row, details=json.loads(row["details_json"])) for row in rows]

    def fit_evidence(self, account_id, *, day=None, config=None):
        cfg = merged_qualification_rules(config or self.rules())
        acct = self.connection.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if acct is None:
            return FitEvidence()
        acct_dict = dict(acct)
        eval_day = day or crm_business_day(utcnow())
        day_iso = eval_day.isoformat()

        platform = acct_dict.get("platform") or "unknown"
        platform_conf = acct_dict.get("platform_confidence") or "unknown"
        platform_detail = acct_dict.get("platform_detail")
        platform_url = None

        source_slugs = set()
        titles = []
        members_url = None
        fallback_members = None
        for row in self.connection.execute("""
            SELECT source, source_url, details_json FROM source_records WHERE account_id = ? ORDER BY id
        """, (account_id,)):
            src = row["source"]
            if src:
                source_slugs.add(src)
            try:
                details = json.loads(row["details_json"])
            except (TypeError, ValueError):
                details = {}
            if src == "cvent":
                if platform == "cvent" and not platform_url and row["source_url"]:
                    platform_url = row["source_url"]
                ev_name = details.get("event_name")
                if ev_name:
                    titles.append((str(ev_name), row["source_url"]))
            elif src == "directory":
                raw_mem = details.get("members")
                if raw_mem and not members_url:
                    members_url = row["source_url"]
                if fallback_members is None and raw_mem is not None:
                    fallback_members = parse_member_lower_bound(raw_mem)

        if self._has_table("imported_source_evidence"):
            for row in self.connection.execute("""
                SELECT source_slug, source_url, payload_json
                FROM imported_source_evidence WHERE account_id = ? ORDER BY id
            """, (account_id,)):
                slug = row["source_slug"]
                if slug:
                    source_slugs.add(slug)
                if slug == "directory" and not members_url:
                    try:
                        payload = json.loads(row["payload_json"])
                    except (TypeError, ValueError):
                        payload = {}
                    if payload.get("members") is not None:
                        members_url = row["source_url"]

        if self._has_table("account_sources"):
            for row in self.connection.execute(
                "SELECT DISTINCT source_slug FROM account_sources WHERE account_id = ?",
                (account_id,),
            ):
                if row["source_slug"]:
                    source_slugs.add(row["source_slug"])

        runs_conf = False
        conf_declined = False
        conf_label = None
        conf_url = None
        has_crawl_member_signal = False
        if self._has_table("account_signals"):
            for row in self.connection.execute("""
                SELECT signal_type, signal_value, detail_json, evidence_url
                FROM account_signals
                WHERE account_id = ? AND source = 'website_crawl'
                ORDER BY id
            """, (account_id,)):
                stype = row["signal_type"]
                try:
                    detail = json.loads(row["detail_json"] or "{}")
                except (TypeError, ValueError):
                    detail = {}
                if stype == "runs_conference":
                    if row["signal_value"] == "yes":
                        runs_conf = True
                        conf_label = (detail.get("event_name") or "").strip() or conf_label
                        conf_url = row["evidence_url"] or conf_url
                    elif row["signal_value"] == "no":
                        conf_declined = True
                        conf_url = conf_url or row["evidence_url"] or None
                elif stype == "platform" and not platform_url and platform in {"cvent", "other_detected"}:
                    platform_url = row["evidence_url"] or None
                elif stype == "member_count":
                    has_crawl_member_signal = True
                    if not members_url:
                        members_url = row["evidence_url"] or None

        if self._has_table("events") and self._has_table("event_orgs"):
            for row in self.connection.execute("""
                SELECT e.name, e.url
                FROM event_orgs eo JOIN events e ON e.id = eo.event_id
                WHERE eo.account_id = ? AND eo.role = 'host'
                ORDER BY e.id
            """, (account_id,)):
                if row["name"]:
                    titles.append((row["name"], row["url"] or None))

        matched_conf = matches_conference_terms(titles, cfg["conference_terms"])
        if matched_conf is not None:
            runs_conf = True
            conf_label = conf_label or matched_conf[0]
            conf_url = conf_url or matched_conf[1]

        next_event_date = acct_dict.get("next_event_date")
        if not next_event_date or next_event_date < day_iso:
            upcoming_candidates = []
            if self._has_table("cvent_read"):
                cvent_next = self.connection.execute(f"""
                    SELECT start_date_iso FROM cvent_read e
                    WHERE e.company_id = ? AND e.start_date_iso >= ? AND {SAVED_CVENT_EVENT}
                    ORDER BY e.start_date_iso
                """, (account_id, day_iso))
                for row in cvent_next:
                    if verified_event_date(row["start_date_iso"]) is not None:
                        upcoming_candidates.append(row["start_date_iso"])
                        break
            if self._has_table("events") and self._has_table("event_orgs"):
                crawl_next = self.connection.execute("""
                    SELECT e.start_date FROM event_orgs eo JOIN events e ON e.id = eo.event_id
                    WHERE eo.account_id = ? AND eo.role = 'host' AND e.start_date >= ?
                    ORDER BY e.start_date
                """, (account_id, day_iso))
                for row in crawl_next:
                    if verified_event_date(row["start_date"]) is not None:
                        upcoming_candidates.append(row["start_date"])
                        break
            next_event_date = min(upcoming_candidates) if upcoming_candidates else None

        members = acct_dict.get("members")
        if members is None:
            members = fallback_members

        return FitEvidence(
            platform=platform,
            platform_confidence=platform_conf,
            platform_detail=platform_detail,
            platform_url=platform_url,
            runs_conference=runs_conf,
            conference_declined=conf_declined and not runs_conf,
            conference_label=conf_label,
            conference_url=conf_url,
            next_event_date=next_event_date,
            events_per_year=acct_dict.get("events_per_year"),
            organization_type=acct_dict.get("organization_type") or "Unknown",
            members=members,
            members_url=members_url,
            has_directory_evidence="directory" in source_slugs,
            has_crawl_member_signal=has_crawl_member_signal,
            source_count=len(source_slugs),
            suppressed=bool(self.restriction_for(account_id)),
        )

    def save_qualification(self, account_id, score, signals, observed, *, breakdown=None, rules_version=1,
                           refresh_facts=True):
        qual_fields = self._table_columns("qualifications")
        if "breakdown_json" in qual_fields and "rules_version" in qual_fields:
            self.connection.execute("""
                INSERT INTO qualifications(account_id, score, signals, breakdown_json, rules_version, observed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET
                    score = excluded.score,
                    signals = excluded.signals,
                    breakdown_json = excluded.breakdown_json,
                    rules_version = excluded.rules_version,
                    observed_at = excluded.observed_at
            """, (
                account_id, score, json.dumps(signals),
                json.dumps(breakdown if breakdown is not None else signals),
                int(rules_version or 1), timestamp(observed),
            ))
        else:
            self.connection.execute("""
                INSERT INTO qualifications(account_id, score, signals, observed_at) VALUES (?, ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET score = excluded.score,
                    signals = excluded.signals, observed_at = excluded.observed_at
            """, (account_id, score, json.dumps(signals), timestamp(observed)))
        if refresh_facts:
            refresh_account_facts(self.connection, (account_id,), recalculate_scores=False)
        SqlAccountClassificationStore(self.connection).classify_and_store_account(account_id, recalculate_fit=False)

    def set_qualification_override(self, account_id, override):
        self.connection.execute(
            "UPDATE qualifications SET override = ? WHERE account_id = ?",
            (override, account_id),
        )

    def save_qualification_override(self, account_id, override, observed, *, rules_version=1):
        qual_fields = self._table_columns("qualifications")
        if "breakdown_json" in qual_fields and "rules_version" in qual_fields:
            self.connection.execute("""
                INSERT INTO qualifications(account_id, score, signals, breakdown_json, rules_version, observed_at, override)
                VALUES (?, NULL, '[]', '[]', ?, ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET override = excluded.override
            """, (account_id, int(rules_version or 1), timestamp(observed), override))
        else:
            self.connection.execute("""
                INSERT INTO qualifications(account_id, score, signals, observed_at, override)
                VALUES (?, NULL, '[]', ?, ?)
                ON CONFLICT(account_id) DO UPDATE SET override = excluded.override
            """, (account_id, timestamp(observed), override))

    def work_state(self, account_id):
        return self.connection.execute("SELECT owner_id, stage, revision FROM account_work WHERE account_id = ?",
                                       (account_id,)).fetchone()

    def existing_disqualification_reason(self, account_id):
        columns = self._table_columns("account_work")
        if "disqualification_reason" in columns:
            work = self.connection.execute(
                "SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?",
                (account_id,),
            ).fetchone()
            if work is not None and work["stage"] == "disqualified" and work["disqualification_reason"]:
                return work["disqualification_reason"]
        if self._has_table("audit_events"):
            event = self.connection.execute("""
                SELECT details FROM audit_events WHERE account_id = ? AND action = 'account_stage_changed'
                ORDER BY id DESC LIMIT 1
            """, (account_id,)).fetchone()
            if event is not None:
                details = json.loads(event["details"])
                return details.get("reason") if details.get("stage") == "disqualified" else None
        return None

    def apply_stage(self, account_id, stage, expected_revision, *, disqualification_reason=None):
        columns = self._table_columns("account_work")
        reason = disqualification_reason if stage == "disqualified" else None
        if "disqualification_reason" in columns:
            self.connection.execute("""
                INSERT INTO account_work(account_id, stage, disqualification_reason, revision) VALUES (?, ?, ?, 1)
                ON CONFLICT(account_id) DO UPDATE SET
                    stage = excluded.stage,
                    disqualification_reason = excluded.disqualification_reason,
                    revision = account_work.revision + 1
                WHERE account_work.revision = ?
            """, (account_id, stage, reason, expected_revision))
        else:
            self.connection.execute("""
                INSERT INTO account_work(account_id, stage, revision) VALUES (?, ?, 1)
                ON CONFLICT(account_id) DO UPDATE SET stage = excluded.stage, revision = account_work.revision + 1
                WHERE account_work.revision = ?
            """, (account_id, stage, expected_revision))

    def qualification(self, account_id):
        return self.connection.execute("SELECT * FROM qualifications WHERE account_id = ?", (account_id,)).fetchone()

    def recalculate_account_fit(self, account_id, *, observed=None, planning=(4, 9), config=None):
        obs = observed or utcnow()
        cfg = merged_qualification_rules(config or self.rules())
        eval_day = crm_business_day(obs)
        return score_qualification(
            self, {"id": account_id}, observed=obs, day=eval_day, config=cfg,
            planning=planning, update_stage=True, refresh_facts=False,
        )

    def recalculate_all_scored(self, config, observed, *, planning=(4, 9)):
        rows = self.connection.execute("""
            SELECT q.account_id
            FROM qualifications q
            JOIN accounts a ON a.id = q.account_id
            WHERE q.score IS NOT NULL
              AND a.deleted_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)
            ORDER BY q.account_id
        """).fetchall()
        for row in rows:
            self.recalculate_account_fit(row["account_id"], observed=observed, planning=planning, config=config)
        return len(rows)

    def nightly_recalculation_state(self):
        row = self.connection.execute(
            "SELECT value FROM workflow_settings WHERE key = 'fit_scoring_nightly'",
        ).fetchone()
        if row is None:
            return {}
        try:
            decoded = json.loads(row["value"])
        except (TypeError, ValueError):
            return {}
        return decoded if isinstance(decoded, dict) else {}

    def save_nightly_recalculation_state(self, state):
        self.connection.execute("""
            INSERT INTO workflow_settings(key, value) VALUES ('fit_scoring_nightly', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """, (json.dumps(state),))

    def nightly_recalculation_targets(self, cursor, limit):
        return [row["account_id"] for row in self.connection.execute("""
            SELECT q.account_id
            FROM qualifications q
            JOIN accounts a ON a.id = q.account_id
            WHERE q.score IS NOT NULL
              AND a.deleted_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)
              AND q.account_id > ?
            ORDER BY q.account_id
            LIMIT ?
        """, (cursor, limit))]

    def active_qualification_job(self, *, job_kind="qualification"):
        job = self.connection.execute(
            "SELECT * FROM qualification_jobs WHERE state IN ('queued', 'running') AND job_kind = ?",
            (job_kind,),
        ).fetchone()
        return dict(job, config=json.loads(job["policy_json"])) if job is not None else None

    def any_active_qualification_job(self):
        return self.connection.execute(
            "SELECT 1 FROM qualification_jobs WHERE state IN ('queued', 'running')",
        ).fetchone() is not None

    def active_crawl_job(self):
        return self.active_qualification_job(job_kind="website_crawl")

    def claim_crawl_job(self, token, observed_at, lease_until):
        observed_iso = timestamp(observed_at)
        lease_iso = timestamp(lease_until)
        job = self.connection.execute("""
            SELECT * FROM qualification_jobs
            WHERE job_kind = 'website_crawl'
              AND (
                  state = 'queued'
                  OR (state = 'running' AND (lease_until IS NULL OR lease_until <= ?))
              )
            ORDER BY id
            LIMIT 1
        """, (observed_iso,)).fetchone()
        if job is None:
            return None
        changed = self.connection.execute("""
            UPDATE qualification_jobs
            SET state = 'running', lease_until = ?, lease_token = ?
            WHERE id = ?
              AND (
                  state = 'queued'
                  OR (state = 'running' AND (lease_until IS NULL OR lease_until <= ?))
              )
        """, (lease_iso, token, job["id"], observed_iso))
        if not changed.rowcount:
            return None
        return dict(job, state="running", lease_until=lease_iso, lease_token=token,
                    config=json.loads(job["policy_json"]))

    def renew_crawl_job(self, job_id, token, observed_at, lease_until):
        observed_iso = timestamp(observed_at)
        lease_iso = timestamp(lease_until)
        changed = self.connection.execute("""
            UPDATE qualification_jobs
            SET lease_until = ?
            WHERE id = ?
              AND state = 'running'
              AND lease_token = ?
              AND lease_until IS NOT NULL
              AND lease_until > ?
        """, (lease_iso, job_id, token, observed_iso))
        return bool(changed.rowcount)

    def owns_crawl_job(self, job_id, token, *, observed_at=None):
        if observed_at is None:
            return self.connection.execute(
                "SELECT 1 FROM qualification_jobs WHERE id = ? AND state = 'running' AND lease_token = ?",
                (job_id, token),
            ).fetchone() is not None
        return self.connection.execute("""
            SELECT 1 FROM qualification_jobs
            WHERE id = ? AND state = 'running' AND lease_token = ?
              AND lease_until IS NOT NULL AND lease_until > ?
        """, (job_id, token, timestamp(observed_at))).fetchone() is not None

    def fail_crawl_job(self, job_id, token, message, *, finished_at=None):
        self.connection.execute("""
            UPDATE qualification_jobs
            SET state = 'failed', error = ?, lease_until = NULL, lease_token = NULL, finished_at = ?
            WHERE id = ? AND state = 'running' AND lease_token = ?
        """, (message[:500], timestamp(finished_at) if finished_at is not None else None, job_id, token))

    def create_qualification_job(self, user_id, scope, config, observed, day, planning,
                                 *, job_kind="qualification", force_recrawl=False, target_account_id=None):
        return self.connection.execute("""
            INSERT INTO qualification_jobs(requested_by, scope, policy_json, planning_start, planning_end,
                                           observed_at, observed_day, job_kind, force_recrawl, target_account_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, scope, json.dumps(config), *planning, timestamp(observed), day.isoformat(),
              job_kind, int(bool(force_recrawl)), target_account_id)).lastrowid

    def qualification_candidates(self):
        if table_exists(self.connection, "imported_source_evidence"):
            return self.connection.execute("""
                WITH sources(account_id, source_name) AS (
                    SELECT account_id, source FROM source_records WHERE account_id IS NOT NULL
                    UNION ALL
                    SELECT account_id, source_slug FROM imported_source_evidence WHERE account_id IS NOT NULL
                )
                SELECT s.account_id, q.score, q.override, w.owner_id, COALESCE(w.stage, 'discovered') AS stage,
                       a.domain, a.root_domain, a.website_crawled_at, a.website_crawl_status,
                       COUNT(CASE WHEN s.source_name = 'cvent' THEN 1 END) AS has_cvent,
                       COUNT(CASE WHEN s.source_name = 'directory' THEN 1 END) AS has_directory
                FROM sources s
                JOIN accounts a ON a.id = s.account_id AND a.deleted_at IS NULL
                LEFT JOIN qualifications q ON q.account_id = s.account_id
                LEFT JOIN account_work w ON w.account_id = s.account_id
                WHERE NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)
                GROUP BY s.account_id, q.score, q.override, w.owner_id, w.stage,
                         a.domain, a.root_domain, a.website_crawled_at, a.website_crawl_status
            """)
        return self.connection.execute("""
            SELECT r.account_id, q.score, q.override, w.owner_id, COALESCE(w.stage, 'discovered') AS stage,
                   a.domain, a.root_domain, a.website_crawled_at, a.website_crawl_status,
                   COUNT(CASE WHEN r.source = 'cvent' THEN 1 END) AS has_cvent,
                   COUNT(CASE WHEN r.source = 'directory' THEN 1 END) AS has_directory
            FROM source_records r JOIN accounts a ON a.id = r.account_id AND a.deleted_at IS NULL
            LEFT JOIN qualifications q ON q.account_id = r.account_id
            LEFT JOIN account_work w ON w.account_id = r.account_id
            WHERE r.account_id IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)
            GROUP BY r.account_id, q.score, q.override, w.owner_id, w.stage,
                     a.domain, a.root_domain, a.website_crawled_at, a.website_crawl_status
        """)

    def account_signals(self, account_id):
        if not self._has_table("account_signals"):
            return []
        rows = self.connection.execute("""
            SELECT id, signal_type, signal_value, detail_json, evidence_url, observed_at, confidence, source
            FROM account_signals
            WHERE account_id = ?
            ORDER BY CASE confidence WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id
        """, (account_id,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["detail"] = json.loads(item.pop("detail_json") or "{}")
            except (TypeError, ValueError):
                item["detail"] = {}
            result.append(item)
        return result

    def account_events(self, account_id):
        if not (self._has_table("events") and self._has_table("event_orgs")):
            return []
        rows = self.connection.execute("""
            SELECT e.id, e.identity_key, e.name, e.start_date, e.end_date, e.location,
                   e.url, e.platform, e.source, e.observed_at, eo.role
            FROM event_orgs eo
            JOIN events e ON e.id = eo.event_id
            WHERE eo.account_id = ?
            ORDER BY CASE WHEN e.start_date IS NULL THEN 1 ELSE 0 END, e.start_date, e.id
        """, (account_id,)).fetchall()
        return [dict(row) for row in rows]

    def _upsert_discovered_event(self, account_id, event_data, observed_at):
        name = (event_data.get("name") or "").strip()
        if not name:
            return None
        name_key = normalized_words(name)
        start_date = event_data.get("start_date") or None
        end_date = event_data.get("end_date") or None
        location = (event_data.get("location") or "").strip()
        url = (event_data.get("url") or "").strip()
        platform = (event_data.get("platform") or "").strip()
        observed_iso = timestamp(observed_at)

        existing_rows = self.connection.execute("""
            SELECT e.* FROM events e
            JOIN event_orgs eo ON eo.event_id = e.id
            WHERE eo.account_id = ? AND eo.role = 'host'
            ORDER BY e.id
        """, (account_id,)).fetchall()
        matched_id = None
        for row in existing_rows:
            if normalized_words(row["name"]) == name_key:
                # Match same edition (both blank, same date, or upgrading a previously dateless event).
                if not row["start_date"] or not start_date or row["start_date"] == start_date:
                    matched_id = row["id"]
                    break
            if start_date and row["start_date"] == start_date:
                matched_id = row["id"]
                break

        if matched_id is not None:
            self.connection.execute("""
                UPDATE events
                SET name = ?,
                    start_date = COALESCE(?, start_date),
                    end_date = COALESCE(?, end_date),
                    location = CASE WHEN ? <> '' THEN ? ELSE location END,
                    url = CASE WHEN ? <> '' THEN ? ELSE url END,
                    platform = CASE WHEN ? <> '' THEN ? ELSE platform END,
                    observed_at = ?
                WHERE id = ?
            """, (name, start_date, end_date, location, location, url, url, platform, platform, observed_iso, matched_id))
            return matched_id

        identity_seed = f"crawl:{account_id}:{name_key}:{start_date or 'nodate'}"
        identity_key = "crawl:" + hashlib.sha256(identity_seed.encode("utf-8")).hexdigest()[:32]
        self.connection.execute("""
            INSERT INTO events(identity_key, name, start_date, end_date, location, url, platform, source, observed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (identity_key) DO UPDATE SET
                name = excluded.name,
                start_date = COALESCE(excluded.start_date, events.start_date),
                end_date = COALESCE(excluded.end_date, events.end_date),
                location = CASE WHEN excluded.location <> '' THEN excluded.location ELSE events.location END,
                url = CASE WHEN excluded.url <> '' THEN excluded.url ELSE events.url END,
                platform = CASE WHEN excluded.platform <> '' THEN excluded.platform ELSE events.platform END,
                observed_at = excluded.observed_at
        """, (identity_key, name, start_date, end_date, location, url, platform,
              event_data.get("source") or "website_crawl", observed_iso))
        event_id = self.connection.execute(
            "SELECT id FROM events WHERE identity_key = ?", (identity_key,),
        ).fetchone()["id"]
        self._link_detected_event_roles(event_id, account_id, event_data, observed_iso)
        return event_id

    def _link_detected_event_roles(self, event_id, account_id, event_data, observed_iso):
        """Link corroborated R1-10 event roles without auto-creating speculative accounts."""
        from crm_core.event_roles import detect_event_roles
        from organization_identity import root_domain

        owner_row = self.connection.execute(
            "SELECT name, domain, root_domain FROM accounts WHERE id = ?", (account_id,),
        ).fetchone()
        agency_domains = SqlAccountClassificationStore(self.connection).config().get("agency_domains", ())
        roles = detect_event_roles(
            organizer_name=event_data.get("organizer_name") or (owner_row["name"] if owner_row else ""),
            organizer_email=event_data.get("organizer_email") or "",
            brand_domain=event_data.get("brand_domain") or (
                (owner_row["root_domain"] or owner_row["domain"]) if owner_row else ""
            ),
            page_text=event_data.get("page_text") or event_data.get("description") or "",
            venue_name=event_data.get("venue_name") or "",
            agency_domains=agency_domains,
        )
        linked_any = False
        ambiguous = []
        for entry in roles:
            if not entry["create_account"]:
                continue
            target_id = None
            if entry["domain"]:
                match = self.connection.execute(
                    "SELECT id FROM accounts WHERE root_domain = ? AND deleted_at IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = accounts.id)",
                    (root_domain(entry["domain"]),),
                ).fetchone()
                if match:
                    target_id = match["id"]
            if target_id is None and entry["name"]:
                matches = self.connection.execute(
                    "SELECT id FROM accounts WHERE LOWER(name) = LOWER(?) AND deleted_at IS NULL "
                    "AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = accounts.id)",
                    (entry["name"],),
                ).fetchall()
                if len(matches) == 1:
                    target_id = matches[0]["id"]
            if target_id is not None:
                self.connection.execute(
                    "INSERT OR IGNORE INTO event_orgs(event_id, account_id, role) VALUES (?, ?, ?)",
                    (event_id, target_id, entry["role"]),
                )
                linked_any = True
            else:
                ambiguous.append({"role": entry["role"], "name": entry["name"], "domain": entry["domain"], "reason": entry["reason"]})
        if not linked_any:
            self.connection.execute(
                "INSERT OR IGNORE INTO event_orgs(event_id, account_id, role) VALUES (?, ?, 'host')",
                (event_id, account_id),
            )
        if ambiguous:
            self.connection.execute("""
                INSERT INTO account_signals(
                    account_id, signal_type, signal_value, detail_json, evidence_url, observed_at, confidence, source
                ) VALUES (?, 'event_role_review', ?, ?, ?, ?, 'low', 'website_crawl')
                ON CONFLICT (account_id, source, signal_type) DO UPDATE SET
                    signal_value = excluded.signal_value,
                    detail_json = excluded.detail_json,
                    observed_at = excluded.observed_at
            """, (
                account_id,
                str(len(ambiguous)),
                json.dumps({"event_id": event_id, "candidates": ambiguous}, sort_keys=True),
                event_data.get("url") or "",
                observed_iso[:10],
            ))

    def save_account_crawl_outcome(self, account_id, outcome, observed_at):
        """Persist signals, discovered events, crawl timestamps, and refreshed canonical facts for one account."""
        status = outcome["status"]
        observed_iso = timestamp(observed_at)
        error_text = (outcome.get("error") or "")[:500]
        if status in {"ok", "partial"}:
            signal_types = []
            for signal in outcome.get("signals") or ():
                signal_type = signal["signal_type"]
                signal_types.append(signal_type)
                self.connection.execute("""
                    INSERT INTO account_signals(
                        account_id, signal_type, signal_value, detail_json, evidence_url, observed_at, confidence, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (account_id, source, signal_type) DO UPDATE SET
                        signal_value = excluded.signal_value,
                        detail_json = excluded.detail_json,
                        evidence_url = excluded.evidence_url,
                        observed_at = excluded.observed_at,
                        confidence = excluded.confidence
                """, (
                    account_id,
                    signal_type,
                    str(signal["value"]),
                    json.dumps(signal.get("detail") or {}, sort_keys=True),
                    signal.get("evidence_url") or "",
                    signal.get("observed_at") or observed_iso[:10],
                    signal["confidence"],
                    signal.get("source") or "website_crawl",
                ))
            if status == "ok":
                if signal_types:
                    placeholders = ", ".join("?" for _ in signal_types)
                    self.connection.execute(f"""
                        DELETE FROM account_signals
                        WHERE account_id = ? AND source = 'website_crawl' AND signal_type NOT IN ({placeholders})
                    """, (account_id, *signal_types))
                else:
                    self.connection.execute("""
                        DELETE FROM account_signals WHERE account_id = ? AND source = 'website_crawl'
                    """, (account_id,))

            if outcome.get("event"):
                self._upsert_discovered_event(account_id, outcome["event"], observed_at)

            if status == "ok":
                self.connection.execute("""
                    UPDATE accounts
                    SET website_crawled_at = ?, website_crawl_status = 'ok', website_crawl_error = ''
                    WHERE id = ?
                """, (observed_iso, account_id))
            else:
                self.connection.execute("""
                    UPDATE accounts
                    SET website_crawl_status = 'partial', website_crawl_error = ?
                    WHERE id = ?
                """, (error_text, account_id))
            refresh_account_facts(self.connection, (account_id,), observed=observed_at, recalculate_scores=False)
            obs_dt = observed_at if isinstance(observed_at, datetime) else utcnow()
            self.recalculate_account_fit(account_id, observed=obs_dt)
        else:
            self.connection.execute("""
                UPDATE accounts
                SET website_crawl_status = ?, website_crawl_error = ?
                WHERE id = ?
            """, (status, error_text, account_id))

    def record_job_account_outcome(self, job_id, account_id, outcome, observed_at):
        self.connection.execute("""
            UPDATE qualification_job_accounts
            SET status = ?,
                pages_fetched = ?,
                error_code = ?,
                error = ?,
                retryable = ?,
                attempts = attempts + 1,
                finished_at = ?
            WHERE job_id = ? AND account_id = ?
        """, (
            outcome["status"],
            int(outcome.get("pages_fetched") or 0),
            outcome.get("error_code") or "",
            (outcome.get("error") or "")[:500] or None,
            int(bool(outcome.get("retryable"))),
            timestamp(observed_at),
            job_id,
            account_id,
        ))

    def crawl_job_targets(self, job, limit):
        merged_clause = (
            "AND NOT EXISTS (SELECT 1 FROM account_merges m WHERE m.from_id = a.id)"
            if self._has_table("account_merges")
            else ""
        )
        rows = self.connection.execute(f"""
            SELECT qja.account_id, a.domain, a.root_domain
            FROM qualification_job_accounts qja
            JOIN accounts a ON a.id = qja.account_id AND a.deleted_at IS NULL
            WHERE qja.job_id = ? AND qja.status IN ('pending', 'failed') AND qja.account_id > ?
              {merged_clause}
            ORDER BY qja.account_id
            LIMIT ?
        """, (job["id"], job["last_account_id"], limit)).fetchall()
        return [dict(row) for row in rows]

    def finish_crawl_batch(self, job, *, status, processed, cursor, crawled, skipped, failed_accounts, finished_at):
        self.connection.execute("""
            UPDATE qualification_jobs
            SET state = ?, processed = ?, last_account_id = ?,
                crawled = crawled + ?, skipped = skipped + ?, failed_accounts = failed_accounts + ?,
                finished_at = ?
            WHERE id = ?
        """, (status, processed, cursor, crawled, skipped, failed_accounts,
              timestamp(finished_at) if finished_at is not None else None, job["id"]))

    def job_account_outcomes(self, job_id):
        return [dict(row) for row in self.connection.execute("""
            SELECT qja.*, a.name AS account_name, a.domain AS account_domain
            FROM qualification_job_accounts qja
            JOIN accounts a ON a.id = qja.account_id
            WHERE qja.job_id = ?
            ORDER BY qja.account_id
        """, (job_id,)).fetchall()]

    def reset_failed_crawl_targets(self, job_id):
        changed = self.connection.execute("""
            UPDATE qualification_jobs
            SET state = 'queued', error = NULL, last_account_id = 0, finished_at = NULL,
                lease_until = NULL, lease_token = NULL
            WHERE id = ? AND state IN ('failed', 'done')
        """, (job_id,))
        if not changed.rowcount:
            return False
        self.connection.execute("""
            UPDATE qualification_job_accounts
            SET status = 'pending'
            WHERE job_id = ? AND status = 'failed'
        """, (job_id,))
        return True

    def recompute_crawl_job_progress(self, job_id, *, cursor, finished_at, lease_token=None):
        if lease_token is not None and not self.owns_crawl_job(job_id, lease_token):
            return False
        unavailable_predicate = "a.deleted_at IS NOT NULL"
        if self._has_table("account_merges"):
            unavailable_predicate += " OR EXISTS (SELECT 1 FROM account_merges m WHERE m.from_id = a.id)"
        self.connection.execute(f"""
            UPDATE qualification_job_accounts
            SET status = 'skipped',
                error_code = 'account_unavailable',
                error = 'Account was deleted or merged before crawl.',
                retryable = 0,
                finished_at = ?
            WHERE job_id = ?
              AND status = 'pending'
              AND account_id IN (SELECT a.id FROM accounts a WHERE {unavailable_predicate})
        """, (timestamp(finished_at) if finished_at is not None else timestamp(), job_id))
        counts = self.connection.execute("""
            SELECT COUNT(*) AS total,
                   COUNT(CASE WHEN status = 'pending' THEN 1 END) AS pending,
                   COUNT(CASE WHEN status IN ('ok', 'partial') THEN 1 END) AS crawled,
                   COUNT(CASE WHEN status = 'skipped' THEN 1 END) AS skipped,
                   COUNT(CASE WHEN status = 'failed' THEN 1 END) AS failed_accounts
            FROM qualification_job_accounts
            WHERE job_id = ?
        """, (job_id,)).fetchone()
        done = counts["pending"] == 0
        processed = counts["total"] - counts["pending"]
        status = "done" if done else "running"
        params = [
            status, processed, cursor,
            counts["crawled"], counts["skipped"], counts["failed_accounts"],
            timestamp(finished_at) if done and finished_at is not None else None,
            job_id,
        ]
        owner_clause = ""
        if lease_token is not None:
            owner_clause = " AND state = 'running' AND lease_token = ?"
            params.append(lease_token)
        changed = self.connection.execute(f"""
            UPDATE qualification_jobs
            SET state = ?, processed = ?, last_account_id = ?,
                crawled = ?, skipped = ?, failed_accounts = ?,
                finished_at = ?, lease_until = NULL, lease_token = NULL
            WHERE id = ?{owner_clause}
        """, tuple(params))
        return bool(changed.rowcount)

    def active_crawl_for_account(self, account_id):
        if not self._has_table("qualification_job_accounts"):
            return None
        return self.connection.execute("""
            SELECT j.id, j.state
            FROM qualification_jobs j
            JOIN qualification_job_accounts qja ON qja.job_id = j.id
            WHERE j.job_kind = 'website_crawl'
              AND j.state IN ('queued', 'running')
              AND qja.account_id = ?
              AND qja.status = 'pending'
            ORDER BY j.id DESC
            LIMIT 1
        """, (account_id,)).fetchone()

    def account_crawl_summary(self, account_id):
        row = self.connection.execute("""
            SELECT website_crawled_at, website_crawl_status, website_crawl_error
            FROM accounts WHERE id = ?
        """, (account_id,)).fetchone()
        return dict(row) if row is not None else None

    def save_qualification_targets(self, job_id, account_ids):
        self.connection.execute("""
            INSERT INTO qualification_job_accounts(job_id, account_id)
            SELECT ?, value FROM (SELECT value FROM json_each(?)) AS selected
        """, (job_id, json.dumps(account_ids)))
        self.connection.execute("UPDATE qualification_jobs SET total = ? WHERE id = ?", (len(account_ids), job_id))

    def qualification_status(self, job_id):
        row = self.connection.execute(
            "SELECT id, state, job_kind, failed_accounts FROM qualification_jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def requeue_qualification_job(self, job_id):
        self.connection.execute("UPDATE qualification_jobs SET state = 'queued', error = NULL WHERE id = ?", (job_id,))

    def qualification_targets(self, job, limit):
        return [row["account_id"] for row in self.connection.execute("""
            SELECT account_id FROM qualification_job_accounts
            WHERE job_id = ? AND account_id > ? ORDER BY account_id LIMIT ?
        """, (job["id"], job["last_account_id"], limit))]

    def finish_qualification_batch(self, job, *, status, processed, cursor, scored, qualified, suppressed, finished_at):
        self.connection.execute("""
            UPDATE qualification_jobs
            SET state = ?, processed = ?, last_account_id = ?, scored = scored + ?,
                qualified = qualified + ?, suppressed = suppressed + ?, finished_at = ?
            WHERE id = ?
        """, (status, processed, cursor, scored, qualified, suppressed,
              timestamp(finished_at) if finished_at is not None else None, job["id"]))

    def fail_qualification_batch(self, job, message):
        self.connection.execute("""
            UPDATE qualification_jobs SET state = 'failed', error = ?
            WHERE id = ? AND last_account_id = ? AND state IN ('queued', 'running')
        """, (message, job["id"], job["last_account_id"]))

    def account(self, account_id, day):
        return account_rows(self.connection, day, account_id)

    def account_relation(self, account, actor, observed):
        return account_relation(self.connection, account, actor, observed)

    def restriction_for(self, account_id, person_id=None, *, candidate_email=None):
        return suppression_reason(self.connection, account_id, person_id, candidate_email=candidate_email)

    def person(self, account_id, person_id):
        return self.connection.execute("SELECT * FROM people WHERE id = ? AND account_id = ? AND deleted_at IS NULL",
                                       (person_id, account_id)).fetchone()

    def _apollo_identities(self, predicate, params):
        imported = table_exists(self.connection, "cvent_apollo_leads")
        columns = "l.apollo_id, l.company_domain" if imported else "CAST(NULL AS TEXT), CAST(NULL AS TEXT)"
        join = "LEFT JOIN cvent_apollo_leads l ON l.person_id = p.id" if imported else ""
        return self.connection.execute(f"""
            WITH identities(id, account_id, deleted_at, apollo_person_id, imported_id, imported_domain) AS (
                SELECT p.id, p.account_id, p.deleted_at, NULLIF(p.apollo_person_id, ''), {columns}
                FROM people p {join}
            )
            SELECT i.*, COALESCE(NULLIF(a.root_domain, ''), a.domain) AS account_domain,
                   EXISTS (SELECT 1 FROM identities other WHERE other.id <> i.id
                           AND COALESCE(i.apollo_person_id, i.imported_id)
                               IN (other.apollo_person_id, other.imported_id)) AS shared_id
            FROM identities i JOIN accounts a ON a.id = i.account_id WHERE {predicate}
        """, params).fetchall()

    def candidate_ids(self, account_id, person_id=None):
        predicate = "i.account_id = ? AND i.deleted_at IS NULL"
        params = (account_id,)
        if person_id is not None:
            predicate += " AND i.id = ?"
            params += (person_id,)
        return {row["id"]: candidate_apollo_id(row) for row in self._apollo_identities(predicate, params)}

    def name_was_edited(self, person_id):
        rows = self.connection.execute("""
            SELECT details FROM audit_events WHERE action = 'contact_edit'
            AND CAST(json_extract(details, '$.person_id') AS TEXT) = ?
        """, (str(person_id),))
        return any("name" in json.loads(row["details"]).get("fields", []) for row in rows)

    def bind_candidate_id(self, account_id, person_id, provider_id):
        self.connection.execute("""
            UPDATE people SET apollo_person_id = ? WHERE account_id = ? AND id = ?
            AND NULLIF(apollo_person_id, '') IS NULL AND deleted_at IS NULL
        """, (provider_id, account_id, person_id))

    def has_credit_job(self, account_id, action, person_id):
        return self.connection.execute("""
            SELECT 1 FROM credit_jobs j WHERE account_id = ? AND action = ?
              AND (person_id = ? OR (person_id IS NULL AND CAST(? AS INTEGER) IS NULL))
              AND (state IN ('queued', 'processing', 'failed', 'done')
                   OR EXISTS (SELECT 1 FROM credit_ledger l WHERE l.job_id = j.id))
        """, (account_id, action, person_id, person_id)).fetchone() is not None

    def latest_search(self, account_id):
        return self.connection.execute("""
            SELECT j.id, j.state, j.error, EXISTS (SELECT 1 FROM credit_ledger l WHERE l.job_id = j.id) AS charged
            FROM credit_jobs j
            WHERE j.account_id = ? AND j.action = 'people_search' AND j.person_id IS NULL
            ORDER BY j.id DESC LIMIT 1
        """, (account_id,)).fetchone()

    def empty_search_job_id(self, account_id):
        return repeatable_search_id(self.latest_search(account_id))

    def contact_discovery_by_account(self, account_ids):
        wanted = {int(aid) for aid in account_ids if aid is not None}
        if not wanted:
            return {}
        rows = self.connection.execute("""
            SELECT j.account_id, j.id, j.state, j.error
            FROM credit_jobs j
            JOIN (
                SELECT account_id, MAX(id) AS latest_id
                FROM credit_jobs
                WHERE action = 'people_search' AND person_id IS NULL
                GROUP BY account_id
            ) latest ON latest.latest_id = j.id
        """).fetchall()
        return {row["account_id"]: dict(row) for row in rows if row["account_id"] in wanted}

    def daily_quota(self, user_id):
        return self.connection.execute("SELECT daily_unlock_quota FROM users WHERE id = ?", (user_id,)).fetchone()[0]

    def replace_daily_quota(self, user_id, quota):
        user = self.connection.execute("SELECT daily_unlock_quota FROM users WHERE id = ? AND role = 'sdr'",
                                      (user_id,)).fetchone()
        if user is None:
            return None
        self.connection.execute("UPDATE users SET daily_unlock_quota = ? WHERE id = ?", (quota, user_id))
        return user["daily_unlock_quota"]

    def credit_usage(self, user_id, day, *, reserved_job_id=None):
        aggregate = credit_sum_function(self.connection)
        priority = ""
        parameters = (user_id, day, user_id, day, day)
        if reserved_job_id is not None:
            # A dispatch owns its place among queued reservations. Work that
            # already started still consumes capacity regardless of queue order.
            priority = "AND j.id <> ? AND (j.state <> 'queued' OR j.id < ?)"
            parameters += (reserved_job_id, reserved_job_id)
        posted, reserved = self.connection.execute(f"""
            SELECT COALESCE((SELECT {aggregate}(credits)
                             FROM credit_ledger WHERE user_id = ? AND on_day = ?), 0),
                   (SELECT COUNT(*) FROM credit_jobs j WHERE actor_id = ?
                      AND j.action = 'email_unlock'
                      AND (on_day = ? OR (on_day < ? AND state = 'processing' AND reconciliation_required = 1))
                      AND state IN ('queued', 'processing', 'failed') {priority}
                      AND NOT EXISTS (SELECT 1 FROM credit_ledger l WHERE l.job_id = j.id))
        """, parameters).fetchone()
        return Decimal(str(posted)) + reserved

    def auto_usage(self, day):
        return self.connection.execute("""
            SELECT COUNT(*) FROM credit_jobs j WHERE auto = 1 AND budget_day = ?
              AND (state != 'blocked' OR EXISTS (SELECT 1 FROM credit_ledger l WHERE l.job_id = j.id))
        """, (day,)).fetchone()[0]

    def reserve_credit_job(self, job):
        self.connection.execute("""
            INSERT INTO credit_jobs(account_id, person_id, actor_id, action, state,
                                    on_day, budget_day, request_key, auto, created_at)
            VALUES (:account_id, :person_id, :actor_id, :action, 'queued',
                    :on_day, :budget_day, :request_key, :auto, :created_at)
        """, dict(job, auto=int(job["auto"]), created_at=timestamp(job["observed"])))

    def requested_credit_job_id(self, account_id, person_id, actor_id, observed):
        row = self.connection.execute("""
            SELECT id FROM credit_jobs
            WHERE account_id = ? AND actor_id = ? AND action = ?
              AND (person_id = ? OR (person_id IS NULL AND CAST(? AS INTEGER) IS NULL))
              AND reconciliation_required = 0
              AND (state = 'queued' OR (state = 'processing' AND lease_until <= ?))
            ORDER BY id DESC LIMIT 1
        """, (account_id, actor_id, "email_unlock" if person_id else "people_search", person_id,
              person_id, timestamp(observed))).fetchone()
        return row["id"] if row else None

    def claimable_credit_jobs(self, observed, *, job_id=None):
        return self.connection.execute("""
            SELECT j.*, a.organization_type, u.role, u.timezone, u.active, u.daily_unlock_quota,
                   p.apollo_person_id, p.origin AS person_origin,
                   (a.deleted_at IS NOT NULL OR p.deleted_at IS NOT NULL) AS target_archived
            FROM credit_jobs j JOIN accounts a ON a.id = j.account_id JOIN users u ON u.id = j.actor_id
            LEFT JOIN people p ON p.id = j.person_id AND p.account_id = j.account_id
            WHERE (CAST(? AS INTEGER) IS NULL OR j.id = ?) AND j.reconciliation_required = 0 AND
                  (j.state = 'queued' OR (j.state = 'processing' AND j.lease_until <= ?))
            ORDER BY j.id
        """, (job_id, job_id, timestamp(observed))).fetchall()

    def hold_credit_job(self, job_id, reason, *, release=False):
        if release:
            self.connection.execute("""
                UPDATE credit_jobs SET state = 'blocked', error = ?, lease_token = NULL, lease_until = NULL,
                    reconciliation_required = 0 WHERE id = ?
            """, (reason, job_id))
        else:
            self.connection.execute("UPDATE credit_jobs SET state = 'blocked', error = ? WHERE id = ?", (reason, job_id))

    def claim_credit_job(self, job, token, expires_at, *, may_spend=False):
        self.connection.execute("""
            UPDATE credit_jobs SET state = 'processing', lease_token = ?, lease_until = ?,
                on_day = ?, budget_day = ?, attempts = attempts + 1, reconciliation_required = ?
            WHERE id = ?
        """, (token, timestamp(expires_at), job["on_day"], job["budget_day"], int(may_spend), job["id"]))

    def owns_credit_job(self, job_id, token):
        return self.connection.execute("""
            SELECT 1 FROM credit_jobs WHERE id = ? AND state = 'processing' AND lease_token = ?
        """, (job_id, token)).fetchone() is not None

    def charge_credit(self, job, observed, credits=1, *, confirmed=False):
        source = "apollo" if confirmed else "offline"
        day = local_day(job, observed).isoformat() if confirmed else job["on_day"]
        posting = self.connection.execute("""
            INSERT INTO credit_ledger(job_id, user_id, account_id, person_id, action, credits, on_day, at,
                                      source, reference)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO NOTHING
        """, (job["id"], job["actor_id"], job["account_id"], job["person_id"], job["action"],
              str(credits), day, timestamp(observed), source, job["request_key"]))
        if posting.rowcount == 0:
            saved = self.connection.execute("""
                SELECT source, reference, credits FROM credit_ledger WHERE job_id = ?
            """, (job["id"],)).fetchone()
            if (saved["source"] != source or saved["reference"] != job["request_key"]
                    or parse_credits(saved["credits"]) != parse_credits(credits)):
                raise ValueError("This job already has a different credit posting.")

    def save_unlocked_email(self, person_id, email, *, verified=True, name=None):
        self.connection.execute("""
            UPDATE people SET email = ?, unlocked = 1, email_verified = ?, name = COALESCE(?, name),
                              details_revision = details_revision + 1 WHERE id = ? AND deleted_at IS NULL
        """, (email, int(verified), name, person_id))

    def save_apollo_industry(self, account_id, industry):
        SqlAccountClassificationStore(self.connection).update_apollo_industry(account_id, industry)

    def default_auto_actor(self):
        row = self.connection.execute(
            "SELECT id, name, role, timezone FROM users WHERE role = 'admin' AND active = 1 ORDER BY id LIMIT 1",
        ).fetchone()
        return dict(row) if row is not None else None

    def auto_enrichment_candidates(self, config):
        merge_guard = (
            "AND NOT EXISTS (SELECT 1 FROM account_merges m WHERE m.from_id = a.id)"
            if self._has_table("account_merges")
            else ""
        )
        suppressed_guard = (
            "AND NOT a.suppressed"
            if "suppressed" in self._table_columns("accounts")
            else ""
        )
        rows = self.connection.execute(f"""
            SELECT a.id AS account_id, a.name, a.domain, a.root_domain, a.organization_type,
                   q.score, q.override, w.owner_id, COALESCE(w.stage, 'discovered') AS stage
            FROM qualifications q
            JOIN accounts a ON a.id = q.account_id AND a.deleted_at IS NULL
            LEFT JOIN account_work w ON w.account_id = a.id
            WHERE q.score >= ?
              AND (q.override IS NULL OR q.override = 1)
              AND TRIM(COALESCE(a.domain, '')) <> ''
              {merge_guard}
              {suppressed_guard}
              AND NOT EXISTS (
                  SELECT 1 FROM credit_jobs j
                  WHERE j.account_id = a.id AND j.action = 'people_search' AND j.person_id IS NULL
                    AND (j.state IN ('queued', 'processing', 'failed', 'done')
                         OR EXISTS (SELECT 1 FROM credit_ledger l WHERE l.job_id = j.id))
              )
            ORDER BY q.score DESC, a.id
        """, (int(config["auto_at"]),)).fetchall()
        return [dict(row) for row in rows]

    def enrichment_approval_candidates(self, config):
        merge_guard = (
            "AND NOT EXISTS (SELECT 1 FROM account_merges m WHERE m.from_id = a.id)"
            if self._has_table("account_merges")
            else ""
        )
        suppressed_guard = (
            "AND NOT a.suppressed"
            if "suppressed" in self._table_columns("accounts")
            else ""
        )
        rows = self.connection.execute(f"""
            SELECT a.id AS account_id, a.name, a.domain, a.root_domain, a.organization_type,
                   q.score, q.override, w.owner_id, u.name AS owner_name,
                   COALESCE(w.stage, 'discovered') AS stage
            FROM qualifications q
            JOIN accounts a ON a.id = q.account_id AND a.deleted_at IS NULL
            LEFT JOIN account_work w ON w.account_id = a.id
            LEFT JOIN users u ON u.id = w.owner_id
            WHERE ((q.score IS NOT NULL AND q.score < ?
                    AND (q.override = 1 OR (q.override IS NULL AND q.score >= ?)))
                   OR (q.override = 1 AND q.score IS NULL))
              AND TRIM(COALESCE(a.domain, '')) <> ''
              {merge_guard}
              {suppressed_guard}
              AND NOT EXISTS (
                  SELECT 1 FROM credit_jobs j
                  WHERE j.account_id = a.id AND j.action = 'people_search' AND j.person_id IS NULL
                    AND (j.state IN ('queued', 'processing', 'failed', 'done')
                         OR EXISTS (SELECT 1 FROM credit_ledger l WHERE l.job_id = j.id))
              )
            ORDER BY CASE WHEN q.score IS NULL THEN 1 ELSE 0 END, q.score DESC, a.name, a.id
        """, (int(config["auto_at"]), int(config["qualified_at"]))).fetchall()
        return [dict(row) for row in rows]

    def save_enriched_contact(self, account_id, name, title, *, apollo_person_id=None, persona="P1"):
        tier = persona if persona in {"P1", "P2"} else "P2"
        if apollo_person_id:
            matches = self._apollo_identities("? IN (i.apollo_person_id, i.imported_id)", (apollo_person_id,))
            if matches:
                saved = matches[0]
                if (len(matches) != 1 or saved["account_id"] != account_id
                        or candidate_apollo_id(saved) != apollo_person_id or self.restriction_for(account_id, saved["id"])):
                    return False
                if not saved["apollo_person_id"]:
                    self.bind_candidate_id(account_id, saved["id"], apollo_person_id)
                return True
        self.connection.execute("""
            INSERT INTO people(account_id, name, title, persona, origin, apollo_person_id)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (account_id, name, title, tier, "apollo" if apollo_person_id else "apollo_offline", apollo_person_id))
        return True

    def unlock_jobs(self, account_id):
        rows = self.connection.execute("""
            SELECT j.person_id, j.actor_id, j.state, j.error, j.reconciliation_required FROM credit_jobs j
            WHERE j.account_id = ? AND j.action = 'email_unlock'
              AND (j.state <> 'blocked' OR EXISTS (SELECT 1 FROM credit_ledger l WHERE l.job_id = j.id))
            ORDER BY j.id
        """, (account_id,))
        return {row["person_id"]: row for row in rows}

    def complete_credit_job(self, job_id, note=None):
        self.connection.execute("""
            UPDATE credit_jobs SET state = 'done', error = ?, reconciliation_required = 0,
                lease_token = NULL, lease_until = NULL WHERE id = ?
        """, (note, job_id))

    def fail_credit_job(self, job_id, token, reason):
        self.connection.execute("""
            UPDATE credit_jobs SET state = 'failed', error = ?
            WHERE id = ? AND state = 'processing' AND lease_token = ?
        """, (reason, job_id, token))

    def credit_job(self, job_id):
        return self.connection.execute("SELECT * FROM credit_jobs WHERE id = ?", (job_id,)).fetchone()

    def retry_credit_job(self, job_id):
        self.connection.execute("UPDATE credit_jobs SET state = 'queued', lease_token = NULL, lease_until = NULL WHERE id = ?",
                                (job_id,))

    def account_exists(self, account_id):
        return self.connection.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone() is not None

    def save_rule(self, kind, value, reason, actor_id, observed, *, source, reason_note):
        return save_suppression_rule(self.connection, kind, value, reason, actor_id, observed,
                                     source=source, reason_note=reason_note, refresh=False)

    def remove_rule(self, rule_id, observed):
        return self.connection.execute("""
            UPDATE suppression SET removed_at = ? WHERE id = ? AND removed_at IS NULL
            RETURNING kind, value, reason, source, reason_note, created_by, created_at
        """, (timestamp(observed), rule_id)).fetchone()

    def refresh_suppressed_accounts(self):
        suppressed_ids, unsuppressed_ids = refresh_account_suppression(self.connection)
        if suppressed_ids or unsuppressed_ids:
            reconcile_suppression_qualification_changes(
                self.connection, suppressed_ids, unsuppressed_ids, observed=self._clock(),
            )

    def rules_for_display(self):
        return suppression_rules(self.connection)

    def audit(self, actor_id, account_id, action, details, observed):
        audit(self.connection, actor_id, account_id, action, details, observed)

    def account_jobs(self, account_id):
        return self.connection.execute("SELECT * FROM credit_jobs WHERE account_id = ? ORDER BY id DESC LIMIT 10",
                                       (account_id,)).fetchall()

    def workload(self, observed):
        result = []
        for user in self.connection.execute("""
            SELECT u.id, u.name, u.timezone, u.daily_unlock_quota,
                   (SELECT COUNT(*) FROM account_work w JOIN accounts a ON a.id = w.account_id
                    WHERE w.owner_id = u.id AND a.deleted_at IS NULL
                    AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = w.account_id)) AS accounts
            FROM users u WHERE u.role = 'sdr' AND u.active = 1 ORDER BY u.name
        """):
            day = local_day(user, observed).isoformat()
            counts = self.connection.execute("""
                SELECT COUNT(*) AS open_count, COUNT(CASE WHEN due_on < ? THEN 1 END) AS overdue
                FROM tasks t JOIN accounts a ON a.id = t.account_id LEFT JOIN people p ON p.id = t.person_id
                WHERE t.owner_id = ? AND t.status != 'done' AND a.deleted_at IS NULL AND p.deleted_at IS NULL
            """, (day, user["id"])).fetchone()
            result.append(dict(user, **dict(counts)))
        return result

    def jobs_for_display(self):
        return [dict(row) for row in self.connection.execute("""
            SELECT j.*, a.name, u.name AS actor FROM credit_jobs j JOIN accounts a ON a.id = j.account_id
            JOIN users u ON u.id = j.actor_id
        """)]

    def coverage(self, day):
        return self.connection.execute("""
            SELECT (SELECT COUNT(*) FROM accounts a
                    WHERE a.deleted_at IS NULL
                    AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)) AS accounts,
                   (SELECT COUNT(*) FROM account_work w JOIN accounts a ON a.id = w.account_id
                    WHERE w.owner_id IS NOT NULL AND a.deleted_at IS NULL
                    AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = w.account_id)) AS assigned,
                   (SELECT COUNT(DISTINCT p.account_id) FROM people p JOIN accounts a ON a.id = p.account_id
                    WHERE a.deleted_at IS NULL AND p.deleted_at IS NULL
                    AND p.origin NOT IN ('demo', 'apollo_offline')) AS accounts_with_contacts,
                   (SELECT COUNT(DISTINCT e.company_id) FROM cvent_read e JOIN accounts a ON a.id = e.company_id
                    WHERE a.deleted_at IS NULL AND e.start_date_iso >= ?) AS upcoming
        """, (day,)).fetchone()

    def qualification_jobs(self):
        return self.connection.execute("""
            SELECT j.*, u.name AS requested_by_name, ta.name AS target_account_name
            FROM qualification_jobs j
            JOIN users u ON u.id = j.requested_by
            LEFT JOIN accounts ta ON ta.id = j.target_account_id
            ORDER BY j.id DESC LIMIT 20
        """).fetchall()

    def source_funnel(self, manager_id=None):
        credit_sum = credit_sum_function(self.connection)
        team_scope = f" AND l.user_id IN ({ACTIVE_SDR_TEAM})" if manager_id is not None else ""
        params = (manager_id,) if manager_id is not None else ()
        rows = self.connection.execute(f"""
            WITH evidence AS (
                SELECT source AS source_name, account_id FROM source_records WHERE account_id IS NOT NULL
                UNION
                SELECT source_slug AS source_name, account_id FROM imported_source_evidence
            ), spend AS (
                SELECT e.source_name, {credit_sum}(l.credits) AS credits FROM evidence e
                JOIN credit_ledger l ON l.account_id = e.account_id AND l.source <> 'offline' {team_scope}
                GROUP BY e.source_name
            )
            SELECT e.source_name, COUNT(*) AS discovered,
                   COUNT(CASE WHEN EXISTS(SELECT 1 FROM qualifications q WHERE q.account_id = e.account_id AND q.score IS NOT NULL)
                              THEN 1 END) AS scored,
                   COUNT(CASE WHEN EXISTS(SELECT 1 FROM account_work w
                                          WHERE w.account_id = e.account_id AND w.owner_id IS NOT NULL)
                              THEN 1 END) AS assigned,
                   COUNT(CASE WHEN EXISTS(SELECT 1 FROM activities a WHERE a.account_id = e.account_id)
                              THEN 1 END) AS worked,
                   COUNT(CASE WHEN EXISTS(SELECT 1 FROM handoffs h WHERE h.account_id = e.account_id)
                              THEN 1 END) AS positive,
                   COUNT(CASE WHEN EXISTS(SELECT 1 FROM handoffs h
                                          WHERE h.account_id = e.account_id AND h.status = 'delivered')
                              THEN 1 END) AS delivered,
                   COALESCE(s.credits, '0') AS credits
            FROM evidence e LEFT JOIN spend s ON s.source_name = e.source_name
            GROUP BY e.source_name, s.credits ORDER BY e.source_name
        """, params).fetchall()
        return [dict(row, credits=Decimal(str(row["credits"]))) for row in rows]


class OfflineApollo:
    def __call__(self, job, idempotency_key):
        if job["action"] == "email_unlock":
            return {"email": f"apollo-{job['person_id']}@example.test"}
        return {"name": "Apollo Demo Contact", "title": job["title"]}
