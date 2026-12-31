"""SQL snapshot and transactional persistence for account merges."""

import json

from account_facts_store import refresh_account_facts
from account_identity_schema import refresh_account_roots
from assignment_history_store import add_assignment, end_assignment
from crm_store import table_exists
from suppression_projection import account_projection_available, refresh_account_suppression
from workflow_store import audit, timestamp


REPOINT_TABLES = (
    "source_records", "imported_source_evidence", "source_review_decisions", "people", "activities", "tasks",
    "audit_events", "coverages", "handoffs", "credit_jobs", "credit_ledger",
    "account_sources", "account_attributes", "account_signals", "event_orgs",
)
HISTORY_TABLES = (*REPOINT_TABLES, "account_work", "qualifications", "qualification_job_accounts")


class SqlAccountMergeStore:
    def __init__(self, connection):
        self.connection = connection
        self._columns_cache = {}
        self._tables_cache = {}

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

    def accounts(self, ids=None):
        conditions = ["a.deleted_at IS NULL"]
        parameters = ()
        if table_exists(self.connection, "account_merges"):
            conditions.append("NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)")
        if ids is not None:
            conditions.append("a.id IN (SELECT value FROM json_each(?))")
            parameters = (json.dumps(ids),)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        return [dict(row) for row in self.connection.execute(
            "SELECT a.id, a.identity_key, a.name, a.domain, a.organization_type FROM accounts a" + where + " ORDER BY a.id",
            parameters,
        )]

    def history(self, ids):
        parameters = (json.dumps(ids),)
        history = {}
        for table in HISTORY_TABLES:
            if not table_exists(self.connection, table):
                history[table] = []
                continue
            source = table + " r"
            fields = "r.*"
            if table == "qualification_job_accounts":
                source += " JOIN qualification_jobs j ON j.id = r.job_id"
                fields += ", j.state"
            rows = self.connection.execute(
                f"SELECT {fields} FROM {source} WHERE r.account_id IN (SELECT value FROM json_each(?))", parameters,
            )
            records = [dict(row) for row in rows]
            if table == "credit_ledger":
                for row in records:
                    row["credits"] = str(row["credits"])
            history[table] = sorted(records, key=lambda row: json.dumps(row, sort_keys=True))
        return history

    def actor(self, actor_id):
        return self.connection.execute("SELECT role, active FROM users WHERE id = ?", (actor_id,)).fetchone()

    def merge(self, plan, *, actor_id, observed):
        winner = plan["survivor"]["id"]
        losers = [row["id"] for row in plan["duplicates"]]
        witness = self.history([winner, *losers])
        for table in REPOINT_TABLES:
            if plan["counts"][table]:
                if table in {"account_sources", "account_attributes", "account_signals", "event_orgs"}:
                    continue
                self.connection.execute(
                    f"UPDATE {table} SET account_id = ? WHERE account_id IN (SELECT value FROM json_each(?))",
                    (winner, json.dumps(losers)),
                )
        self._repoint_upload_history(winner, losers)
        self._repoint_crawl_evidence(winner, losers)
        self._merge_allocations(winner, plan["allocation"])
        if table_exists(self.connection, "assignments"):
            at = timestamp(observed)
            for loser in losers:
                end_assignment(self.connection, loser, at)
            owner = plan["allocation"]["owner_id"] if plan["allocation"] else None
            active = self.connection.execute("""SELECT user_id FROM assignments
                WHERE account_id = ? AND ended_at IS NULL""", (winner,)).fetchone()
            if owner != (active[0] if active else None):
                end_assignment(self.connection, winner, at)
                if owner is not None:
                    add_assignment(self.connection, winner, owner, actor_id, at)
        self._merge_qualifications(winner, plan["qualification"])
        if plan["counts"]["qualification_job_accounts"]:
            self._repoint_completed_batches(winner, losers)
        if losers and self._has_table("qualification_jobs") and "target_account_id" in self._table_columns("qualification_jobs"):
            self.connection.execute(
                "UPDATE qualification_jobs SET target_account_id = ? WHERE target_account_id IN (SELECT value FROM json_each(?))",
                (winner, json.dumps(losers)),
            )
        self.connection.executemany(
            "INSERT INTO account_merges(from_id, to_id, merged_at) VALUES (?, ?, ?)",
            [(loser, winner, timestamp(observed)) for loser in losers],
        )
        refresh_account_roots(self.connection)
        if account_projection_available(self.connection):
            refresh_account_suppression(self.connection, (winner,))
        refresh_account_facts(self.connection, (winner,), observed=observed)
        audit(self.connection, actor_id, winner, "account_merge", {
            "from_ids": losers, "to_id": winner, "counts": plan["counts"],
            "allocations_before": witness["account_work"], "qualifications_before": witness["qualifications"],
        }, observed)
        return winner

    def _repoint_upload_history(self, winner, losers):
        ids = json.dumps(losers)
        if not losers:
            return
        if table_exists(self.connection, "account_sources"):
            self.connection.execute("""
                INSERT INTO account_sources(
                    account_id, source_slug, source_id, run_id, row_number, sheet_name, observed_at,
                    source_record_url, last_seen
                )
                SELECT ?, source_slug, source_id, run_id, row_number, sheet_name, observed_at,
                       source_record_url, last_seen
                FROM account_sources WHERE account_id IN (SELECT value FROM json_each(?))
                ON CONFLICT DO NOTHING
            """, (winner, ids))
            self.connection.execute("DELETE FROM account_sources WHERE account_id IN (SELECT value FROM json_each(?))",
                                   (ids,))
        if table_exists(self.connection, "account_attributes"):
            self.connection.execute("""
                INSERT INTO account_attributes(account_id, source_slug, source_id, run_id, row_number,
                                               header, value_json, observed_at)
                SELECT ?, source_slug, source_id, run_id, row_number, header, value_json, observed_at
                FROM account_attributes WHERE account_id IN (SELECT value FROM json_each(?))
                ON CONFLICT DO NOTHING
            """, (winner, ids))
            self.connection.execute("DELETE FROM account_attributes WHERE account_id IN (SELECT value FROM json_each(?))",
                                   (ids,))

    def _repoint_crawl_evidence(self, winner, losers):
        ids = json.dumps(losers)
        if not losers:
            return
        if table_exists(self.connection, "account_signals"):
            self.connection.execute("""
                INSERT INTO account_signals(
                    account_id, signal_type, signal_value, detail_json, evidence_url, observed_at, confidence, source
                )
                SELECT ?, signal_type, signal_value, detail_json, evidence_url, observed_at, confidence, source
                FROM account_signals WHERE account_id IN (SELECT value FROM json_each(?))
                ON CONFLICT DO NOTHING
            """, (winner, ids))
            self.connection.execute("DELETE FROM account_signals WHERE account_id IN (SELECT value FROM json_each(?))",
                                   (ids,))
        if table_exists(self.connection, "event_orgs"):
            self.connection.execute("""
                INSERT INTO event_orgs(event_id, account_id, role)
                SELECT event_id, ?, role
                FROM event_orgs WHERE account_id IN (SELECT value FROM json_each(?))
                ON CONFLICT DO NOTHING
            """, (winner, ids))
            self.connection.execute("DELETE FROM event_orgs WHERE account_id IN (SELECT value FROM json_each(?))",
                                   (ids,))
        account_cols = self._table_columns("accounts")
        if "website_crawled_at" in account_cols:
            latest = self.connection.execute(f"""
                SELECT MAX(website_crawled_at) AS crawled_at
                FROM accounts
                WHERE id = ? OR id IN (SELECT value FROM json_each(?))
            """, (winner, ids)).fetchone()
            if latest and latest["crawled_at"]:
                self.connection.execute("""
                    UPDATE accounts
                    SET website_crawled_at = ?,
                        website_crawl_status = CASE WHEN website_crawl_status = '' THEN 'ok' ELSE website_crawl_status END
                    WHERE id = ? AND (website_crawled_at IS NULL OR website_crawled_at < ?)
                """, (latest["crawled_at"], winner, latest["crawled_at"]))

    def _merge_allocations(self, winner, allocation):
        if allocation is None:
            return
        columns = self._table_columns("account_work")
        if "disqualification_reason" in columns:
            reason = allocation.get("disqualification_reason") if allocation["stage"] == "disqualified" else None
            self.connection.execute("""
                INSERT INTO account_work (account_id, owner_id, stage, assigned_at, revision, disqualification_reason)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (account_id) DO UPDATE SET owner_id = excluded.owner_id, stage = excluded.stage,
                    assigned_at = excluded.assigned_at, revision = excluded.revision,
                    disqualification_reason = excluded.disqualification_reason
            """, (winner, allocation["owner_id"], allocation["stage"], allocation["assigned_at"],
                  allocation["revision"], reason))
        else:
            self.connection.execute("""
                INSERT INTO account_work (account_id, owner_id, stage, assigned_at, revision)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (account_id) DO UPDATE SET owner_id = excluded.owner_id, stage = excluded.stage,
                    assigned_at = excluded.assigned_at, revision = excluded.revision
            """, (winner, allocation["owner_id"], allocation["stage"], allocation["assigned_at"], allocation["revision"]))

    def _merge_qualifications(self, winner, qualification):
        if qualification is None:
            return
        columns = self._table_columns("qualifications")
        if "breakdown_json" in columns and "rules_version" in columns:
            self.connection.execute("""
                INSERT INTO qualifications (account_id, score, signals, breakdown_json, rules_version, observed_at, override)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (account_id) DO UPDATE SET score = excluded.score, signals = excluded.signals,
                    breakdown_json = excluded.breakdown_json, rules_version = excluded.rules_version,
                    observed_at = excluded.observed_at, override = excluded.override
            """, (winner, qualification["score"], qualification["signals"],
                  qualification.get("breakdown_json", "[]"), qualification.get("rules_version", 1),
                  qualification["observed_at"], qualification["override"]))
        else:
            self.connection.execute("""
                INSERT INTO qualifications (account_id, score, signals, observed_at, override)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (account_id) DO UPDATE SET score = excluded.score, signals = excluded.signals,
                    observed_at = excluded.observed_at, override = excluded.override
            """, (winner, qualification["score"], qualification["signals"], qualification["observed_at"],
                  qualification["override"]))

    def _repoint_completed_batches(self, winner, losers):
        # Keep duplicate historical targets on their retired rows when the batch already has a survivor target.
        for loser in losers:
            self.connection.execute("""
                UPDATE qualification_job_accounts AS target SET account_id = ? WHERE target.account_id = ?
                AND NOT EXISTS (SELECT 1 FROM qualification_job_accounts saved
                                WHERE saved.job_id = target.job_id AND saved.account_id = ?)
            """, (winner, loser, winner))
