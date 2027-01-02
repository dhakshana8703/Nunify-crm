"""Database persistence, schema initialization, and signals for R1-07 account classification."""

import json
from collections import defaultdict

from crm_core.account_classification import classify_account, normalized_config
from crm_core.account_profile import organization_type_or_unknown
from crm_store import table_exists
from workflow_store import audit, transaction

CLASSIFICATION_SETTINGS_KEY = "account_classification"

CLASSIFICATION_COLUMNS = {
    "type_rule": "TEXT NOT NULL DEFAULT ''",
    "type_confidence": "TEXT NOT NULL DEFAULT 'unknown' CHECK (type_confidence IN ('high', 'medium', 'low', 'unknown'))",
    "type_review_status": "TEXT NOT NULL DEFAULT 'none' CHECK (type_review_status IN ('none', 'pending', 'confirmed'))",
    "apollo_industry": "TEXT NOT NULL DEFAULT ''",
}


def _in_transaction(connection):
    return bool(getattr(connection, "_transaction", False) or getattr(connection, "in_transaction", False))


def account_classification_columns(connection):
    return {row[1] for row in connection.execute("PRAGMA table_info(accounts)")}


def has_classification_columns(connection):
    columns = account_classification_columns(connection)
    return all(column in columns for column in CLASSIFICATION_COLUMNS)


def _decode_dict(raw):
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _decode_list(raw):
    if isinstance(raw, list):
        return raw
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _extract_titles_and_industry(payload, bucket):
    for key in ("og:site_name", "og_site_name", "website_title", "page_title"):
        val = _text(payload.get(key))
        if val and val not in bucket["website_titles"]:
            bucket["website_titles"].append(val)
    if not bucket["apollo_industry"]:
        industry = _text(payload.get("apollo_industry") or payload.get("industry"))
        if not industry and isinstance(payload.get("organization"), dict):
            industry = _text(payload["organization"].get("industry"))
        if industry:
            bucket["apollo_industry"] = industry


def _active_accounts_filter(connection, alias="a"):
    clauses = [f"{alias}.deleted_at IS NULL"]
    if table_exists(connection, "account_merges"):
        clauses.append(f"NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = {alias}.id)")
    return " AND ".join(clauses)


def initialize_classification(connection):
    """Idempotently add R1-07 classification metadata columns and preserve prior manual/directory rules."""
    def _apply():
        existing = account_classification_columns(connection)
        for name, definition in CLASSIFICATION_COLUMNS.items():
            if name not in existing:
                connection.execute(f"ALTER TABLE accounts ADD COLUMN {name} {definition}")

        if table_exists(connection, "audit_events"):
            connection.execute("""
                UPDATE accounts
                SET type_rule = 'manual', type_confidence = 'high', type_review_status = 'confirmed'
                WHERE type_rule = '' AND deleted_at IS NULL
                  AND EXISTS (
                      SELECT 1 FROM audit_events e
                      WHERE e.account_id = accounts.id AND e.action = 'organization_type_changed'
                  )
            """)

        has_source_records = table_exists(connection, "source_records")
        has_evidence = table_exists(connection, "imported_source_evidence")
        if has_source_records or has_evidence:
            clauses = []
            if has_source_records:
                clauses.append(
                    "EXISTS (SELECT 1 FROM source_records r WHERE r.account_id = accounts.id AND r.source = 'directory')"
                )
            if has_evidence:
                clauses.append(
                    "EXISTS (SELECT 1 FROM imported_source_evidence e WHERE e.account_id = accounts.id AND e.source_slug = 'directory')"
                )
            connection.execute(f"""
                UPDATE accounts
                SET type_rule = 'source:directory', type_confidence = 'high', type_review_status = 'confirmed'
                WHERE type_rule = '' AND deleted_at IS NULL AND organization_type = 'Association'
                  AND ({" OR ".join(clauses)})
            """)

    if _in_transaction(connection):
        _apply()
    else:
        with transaction(connection):
            _apply()


class SqlAccountClassificationStore:
    """Outbound SQL adapter for account type classification settings, signals, and updates."""

    def __init__(self, connection):
        self.connection = connection

    def actor(self, actor_id):
        if actor_id is None:
            return None
        row = self.connection.execute("SELECT id, role, active FROM users WHERE id = ?", (actor_id,)).fetchone()
        return dict(row) if row is not None else None

    def config(self):
        if not table_exists(self.connection, "workflow_settings"):
            return normalized_config({})
        row = self.connection.execute(
            "SELECT value FROM workflow_settings WHERE key = ?",
            (CLASSIFICATION_SETTINGS_KEY,),
        ).fetchone()
        if row is None:
            return normalized_config({})
        return normalized_config(_decode_dict(row["value"]))

    def save_config(self, config):
        payload = json.dumps(normalized_config(config), sort_keys=True)
        self.connection.execute("""
            INSERT INTO workflow_settings(key, value) VALUES (?, ?)
            ON CONFLICT (key) DO UPDATE SET value = excluded.value
        """, (CLASSIFICATION_SETTINGS_KEY, payload))

    def accounts(self):
        where = _active_accounts_filter(self.connection, "a")
        rows = self.connection.execute(f"""
            SELECT a.id, a.name, a.domain, a.organization_type,
                   a.type_rule, a.type_confidence, a.type_review_status, a.apollo_industry
            FROM accounts a
            WHERE {where}
            ORDER BY a.id
        """).fetchall()
        return [dict(row) for row in rows]

    def account(self, account_id):
        where = _active_accounts_filter(self.connection, "a")
        row = self.connection.execute(f"""
            SELECT a.id, a.name, a.domain, a.organization_type,
                   a.type_rule, a.type_confidence, a.type_review_status, a.apollo_industry
            FROM accounts a
            WHERE a.id = ? AND {where}
        """, (account_id,)).fetchone()
        return dict(row) if row is not None else None

    def signals(self, account_id=None):
        buckets = defaultdict(lambda: {"website_titles": [], "has_event_listings": False, "apollo_industry": ""})
        account_filter = "AND a.id = ?" if account_id is not None else ""
        active_where = _active_accounts_filter(self.connection, "a")
        params = (account_id,) if account_id is not None else ()

        if table_exists(self.connection, "imported_source_evidence"):
            rows = self.connection.execute(f"""
                SELECT e.account_id, e.source_slug, e.payload_json
                FROM imported_source_evidence e
                JOIN accounts a ON a.id = e.account_id
                WHERE {active_where} {account_filter}
                ORDER BY e.id DESC
            """, params).fetchall()
            for row in rows:
                _extract_titles_and_industry(_decode_dict(row["payload_json"]), buckets[row["account_id"]])

        if table_exists(self.connection, "source_records"):
            rows = self.connection.execute(f"""
                SELECT r.account_id, r.source, r.details_json, r.raw_json
                FROM source_records r
                JOIN accounts a ON a.id = r.account_id
                WHERE r.account_id IS NOT NULL AND {active_where} {account_filter}
                ORDER BY r.id DESC
            """, params).fetchall()
            for row in rows:
                bucket = buckets[row["account_id"]]
                if row["source"] == "cvent":
                    bucket["has_event_listings"] = True
                _extract_titles_and_industry(_decode_dict(row["details_json"]), bucket)
                _extract_titles_and_industry(_decode_dict(row["raw_json"]), bucket)

        if table_exists(self.connection, "qualifications"):
            rows = self.connection.execute(f"""
                SELECT q.account_id, q.signals
                FROM qualifications q
                JOIN accounts a ON a.id = q.account_id
                WHERE {active_where} {account_filter}
            """, params).fetchall()
            for row in rows:
                bucket = buckets[row["account_id"]]
                for entry in _decode_list(row["signals"]):
                    if not isinstance(entry, dict):
                        continue
                    label = _text(entry.get("label"))
                    if label.startswith("Event - ") or entry.get("signal") == "runs_conference" or entry.get("runs_conference") is True:
                        bucket["has_event_listings"] = True

        if account_id is not None:
            return dict(buckets[account_id])
        return {acc_id: dict(sig) for acc_id, sig in buckets.items()}

    def apply_classifications(self, updates, actor_id, observed, summary):
        if updates:
            self.connection.executemany("""
                UPDATE accounts
                SET organization_type = ?, type_rule = ?, type_confidence = ?, type_review_status = ?
                WHERE id = ? AND deleted_at IS NULL AND type_rule <> 'manual'
            """, [
                (
                    change["organization_type"],
                    change["type_rule"],
                    change["type_confidence"],
                    change["type_review_status"],
                    change["account_id"],
                )
                for change in updates
            ])
        if actor_id is not None and table_exists(self.connection, "audit_events"):
            audit(
                self.connection,
                actor_id,
                None,
                "classification_backfill_run",
                {"updated": len(updates), "summary": summary},
                observed,
            )
        if updates and table_exists(self.connection, "qualifications"):
            from growth_store import recalculate_scored_accounts

            recalculate_scored_accounts(
                self.connection, [change["account_id"] for change in updates], observed=observed,
            )

    def confirm_classification(self, account_id, actor_id, observed):
        account = self.account(account_id)
        if account is None:
            return None
        previous_status = account["type_review_status"]
        self.connection.execute("""
            UPDATE accounts
            SET type_review_status = 'confirmed'
            WHERE id = ? AND deleted_at IS NULL
        """, (account_id,))
        if actor_id is not None and table_exists(self.connection, "audit_events"):
            audit(
                self.connection,
                actor_id,
                account_id,
                "classification_confirmed",
                {
                    "type": account["organization_type"],
                    "type_rule": account["type_rule"],
                    "previous_status": previous_status,
                },
                observed,
            )
        return self.account(account_id)

    def pending_review(self, *, include_suppressed=False):
        where = _active_accounts_filter(self.connection, "a")
        sup_cols = {row[1] for row in self.connection.execute("PRAGMA table_info(accounts)")}
        sup_clause = " AND NOT COALESCE(a.suppressed, FALSE)" if (not include_suppressed and "suppressed" in sup_cols) else ""
        rows = self.connection.execute(f"""
            SELECT a.id, a.name, a.domain, a.organization_type,
                   a.type_rule, a.type_confidence, a.type_review_status, a.apollo_industry
            FROM accounts a
            WHERE {where} AND a.type_review_status = 'pending'{sup_clause}
            ORDER BY CASE WHEN a.type_rule = 'org_tld:association' THEN 0 ELSE 1 END,
                     lower(a.name), a.id
        """).fetchall()
        return [dict(row) for row in rows]

    def counts_by_type(self):
        where = _active_accounts_filter(self.connection, "a")
        rows = self.connection.execute(f"""
            SELECT a.organization_type, COUNT(*) AS total
            FROM accounts a
            WHERE {where}
            GROUP BY a.organization_type
            ORDER BY a.organization_type
        """).fetchall()
        return {row["organization_type"]: int(row["total"]) for row in rows}

    def finalize_initial_source(self, account_id, source):
        """Upgrade newly ingested explicit source provenance from temporary marker to concrete source slug."""
        if not source or not has_classification_columns(self.connection):
            return
        self.connection.execute("""
            UPDATE accounts
            SET type_rule = ?, type_confidence = 'high', type_review_status = 'confirmed'
            WHERE id = ? AND deleted_at IS NULL AND type_rule = 'source:imported'
        """, (f"source:{source}", account_id))

    def classify_and_store_account(self, account_id, *, explicit_source="", explicit_type="Unknown",
                                   recalculate_fit=True):
        """Set source provenance or automatically classify an eligible account."""
        if not has_classification_columns(self.connection):
            return None
        account = self.account(account_id)
        if account is None:
            return None
        if account["type_rule"] == "manual":
            return account
        previous_type = account["organization_type"]

        norm_explicit = organization_type_or_unknown(explicit_type)
        if explicit_source and (norm_explicit != "Unknown" or explicit_source == "directory"):
            resolved_type = "Association" if (explicit_source == "directory" and norm_explicit == "Unknown") else norm_explicit
            self.connection.execute("""
                UPDATE accounts
                SET organization_type = ?, type_rule = ?, type_confidence = 'high', type_review_status = 'confirmed'
                WHERE id = ? AND deleted_at IS NULL AND type_rule IN ('', 'source:imported')
            """, (resolved_type, f"source:{explicit_source}", account_id))
            updated = self.account(account_id)
            if recalculate_fit and updated and updated["organization_type"] != previous_type:
                from growth_store import recalculate_scored_accounts

                recalculate_scored_accounts(self.connection, (account_id,))
            return updated

        if account["type_rule"].startswith("source:") and organization_type_or_unknown(account["organization_type"]) != "Unknown":
            return account
        if account["type_review_status"] == "confirmed" and account["type_confidence"] == "low":
            return account

        decision = classify_account(account, self.signals(account_id), self.config())
        if (
            not account["type_rule"]
            and organization_type_or_unknown(previous_type) != "Unknown"
            and decision["type_confidence"] == "low"
        ):
            return account
        self.connection.execute("""
            UPDATE accounts
            SET organization_type = ?, type_rule = ?, type_confidence = ?, type_review_status = ?
            WHERE id = ? AND deleted_at IS NULL AND type_rule <> 'manual'
        """, (
            decision["organization_type"],
            decision["type_rule"],
            decision["type_confidence"],
            decision["type_review_status"],
            account_id,
        ))
        updated = self.account(account_id)
        if recalculate_fit and updated and updated["organization_type"] != previous_type:
            from growth_store import recalculate_scored_accounts

            recalculate_scored_accounts(self.connection, (account_id,))
        return updated

    def update_apollo_industry(self, account_id, industry, *, recalculate_fit=True):
        """Persist Apollo organization industry and update unconfirmed automated classification."""
        cleaned = _text(industry)
        if not cleaned or not has_classification_columns(self.connection):
            return None
        self.connection.execute("""
            UPDATE accounts
            SET apollo_industry = ?
            WHERE id = ? AND deleted_at IS NULL
        """, (cleaned, account_id))
        return self.classify_and_store_account(account_id, recalculate_fit=recalculate_fit)
