"""SQL persistence for the source promotion use case."""

import hashlib
import json

from account_classification_store import SqlAccountClassificationStore, has_classification_columns
from account_facts_store import refresh_account_facts
from crm_store import table_exists
from account_redirects import account_identity_rows
from crm_core.account_profile import organization_type_or_unknown
from crm_core.contacts import canonical_uploaded_linkedin, match_uploaded_contact
from crm_core.suppression import matches_organization_domain, matching_rule
from organization_identity import root_domain
from suppression_projection import refresh_account_suppression
from workflow_store import is_blocked, suppression_rules, timestamp


class SourceStore:
    def __init__(self, connection):
        self.connection = connection
        self._pending_upload_recalc = {}

    def _apply_classification(self, account_id, source, *, apollo_industry=""):
        if account_id is None or not has_classification_columns(self.connection):
            return False
        classifier = SqlAccountClassificationStore(self.connection)
        previous = classifier.account(account_id)
        previous_type = previous["organization_type"] if previous is not None else None
        classifier.finalize_initial_source(account_id, source)
        if apollo_industry:
            updated = classifier.update_apollo_industry(account_id, apollo_industry, recalculate_fit=False)
        else:
            updated = classifier.classify_and_store_account(account_id, recalculate_fit=False)
        return bool(updated is not None and previous_type is not None and updated["organization_type"] != previous_type)

    def account_candidates(self, root):
        return account_identity_rows(self.connection, root)

    def directory_accounts(self):
        rows = self.connection.execute("""
            SELECT DISTINCT a.id, a.name, a.domain FROM accounts a
            JOIN source_records r ON r.account_id = a.id AND r.source = 'directory'
        """).fetchall()
        return [dict(row) for row in rows]

    def saved_record(self, source, source_id):
        row = self.connection.execute("""
            SELECT r.account_id, r.review_reason, r.details_json, a.domain FROM source_records r
            LEFT JOIN accounts a ON a.id = r.account_id WHERE r.source = ? AND r.source_id = ?
        """, (source, source_id)).fetchone()
        if row is None:
            return None
        return dict(account_id=row["account_id"], review_reason=row["review_reason"],
                    details=json.loads(row["details_json"]), domain=row["domain"])

    def imported_record(self, source, source_id):
        row = self.connection.execute("""
            SELECT e.account_id, e.payload_json AS raw, a.domain FROM imported_source_evidence e
            JOIN accounts a ON a.id = e.account_id WHERE e.source_slug = ? AND e.external_id = ?
        """, (source, source_id)).fetchone()
        return dict(row) if row is not None else None

    def organization_blocked(self, domain):
        return any(rule["kind"] == "domain" and matches_organization_domain(domain, rule["value"])
                   for rule in suppression_rules(self.connection))

    def account_blocked(self, account_id):
        return is_blocked(self.connection, account_id)

    def address_blocked(self, address):
        rules = (rule for rule in suppression_rules(self.connection) if rule["kind"] != "account")
        return matching_rule(rules, None, None, (address,)) is not None

    def create_account(self, name, domain, organization_type):
        root = root_domain(domain)
        if not root or account_identity_rows(self.connection, root):
            return None
        identity = "ingested:" + hashlib.sha256(root.encode()).hexdigest()
        result = self.connection.execute("""
            INSERT INTO accounts (identity_key, name, domain, organization_type, root_domain)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
        """, (identity, name, domain, organization_type_or_unknown(organization_type), root))
        if result.rowcount:
            account_id = result.lastrowid
            if has_classification_columns(self.connection):
                if organization_type_or_unknown(organization_type) != "Unknown":
                    self.connection.execute("""
                        UPDATE accounts
                        SET type_rule = 'source:imported', type_confidence = 'high', type_review_status = 'confirmed'
                        WHERE id = ? AND type_rule = ''
                    """, (account_id,))
                else:
                    SqlAccountClassificationStore(self.connection).classify_and_store_account(account_id)
            refresh_account_suppression(self.connection, (account_id,))
            return account_id
        return None

    def save_record(self, source, row, account_id, details):
        observed_at = timestamp() if account_id is not None else None
        changed = self.connection.execute("""
            INSERT INTO source_records
              (source, source_id, source_url, source_file, account_id, review_reason,
               details_json, raw_json, first_seen_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
            ON CONFLICT (source, source_id) DO UPDATE SET
                source_url = excluded.source_url, source_file = excluded.source_file,
                details_json = excluded.details_json, raw_json = excluded.raw_json,
                last_seen_at = excluded.last_seen_at
            WHERE source_records.source_url <> excluded.source_url
               OR source_records.source_file <> excluded.source_file
               OR source_records.details_json <> excluded.details_json
               OR source_records.raw_json <> excluded.raw_json
        """, (source, row["source_id"], row["source_url"], row["source_file"], account_id,
              json.dumps(details, sort_keys=True, ensure_ascii=False),
              json.dumps(row["raw"], sort_keys=True, ensure_ascii=False), observed_at, observed_at))
        if not changed.rowcount and observed_at is not None:
            self.connection.execute("""
                UPDATE source_records SET last_seen_at = ? WHERE source = ? AND source_id = ?
                  AND (last_seen_at IS NULL OR last_seen_at < ?)
            """, (observed_at, source, row["source_id"], observed_at))
        if account_id is not None:
            type_changed = self._apply_classification(account_id, source)
            if changed.rowcount or type_changed:
                refresh_account_facts(self.connection, (account_id,))
        return bool(changed.rowcount)

    def save_imported_record(self, source, source_id, source_url, account_id, raw):
        had_source = False
        if account_id is not None:
            had_source = self.connection.execute("""
                SELECT 1 FROM imported_source_evidence WHERE account_id = ? AND source_slug = ? LIMIT 1
            """, (account_id, source)).fetchone() is not None
        observed = timestamp()
        self.connection.execute("""
            INSERT INTO imported_source_evidence (source_slug, external_id, account_id, source_url, observed_at, first_seen_at, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (source_slug, external_id) DO UPDATE SET
                source_url = excluded.source_url, observed_at = excluded.observed_at, payload_json = excluded.payload_json
        """, (source, source_id, account_id, source_url, observed, observed, raw))
        try:
            decoded = json.loads(raw) if isinstance(raw, str) else {}
        except ValueError:
            decoded = {}
        industry = decoded.get("apollo_industry") or decoded.get("industry") if isinstance(decoded, dict) else ""
        clean_industry = industry.strip() if isinstance(industry, str) else ""
        type_changed = self._apply_classification(account_id, source, apollo_industry=clean_industry)
        is_upload = isinstance(decoded, dict) and decoded.get("_file_upload") is True
        if is_upload:
            if account_id is not None:
                self._pending_upload_recalc[(account_id, source, source_id)] = {
                    "new_source": not had_source,
                    "type_changed": type_changed,
                }
            return
        if account_id is not None and ((source == "cvent" and source_id.startswith("company:")) or type_changed or not had_source):
            refresh_account_facts(self.connection, (account_id,))

    def save_contact(self, account_id, contact):
        self.connection.execute("""
            INSERT INTO people (account_id, name, title, email, origin)
            VALUES (?, ?, ?, ?, 'source') ON CONFLICT DO NOTHING
        """, (account_id, *contact))

    def save_uploaded_contact(self, account_id, contact):
        existing = self.connection.execute("""
            SELECT id, name, title, email, phone, linkedin_url, origin, unlocked, email_verified
            FROM people
            WHERE account_id = ? AND deleted_at IS NULL
            ORDER BY id
        """, (account_id,)).fetchall()
        matched_id, updates = match_uploaded_contact(existing, contact)
        normalized_linkedin = canonical_uploaded_linkedin(contact.get("linkedin_url", ""))
        if matched_id is not None:
            if updates:
                assignments = ", ".join(f"{field} = ?" for field in updates)
                self.connection.execute(
                    f"UPDATE people SET {assignments}, details_revision = details_revision + 1 WHERE id = ? AND deleted_at IS NULL",
                    (*updates.values(), matched_id),
                )
            return
        self.connection.execute("""
            INSERT INTO people (account_id, name, title, email, phone, linkedin_url, origin, email_verified)
            VALUES (?, ?, ?, ?, ?, ?, 'upload', 0) ON CONFLICT DO NOTHING
        """, (account_id, contact["name"], contact["title"], contact["email"],
              contact["phone"], normalized_linkedin))

    def save_file_upload(self, account_id, payload):
        from file_upload_store import compact

        run_id = payload.get("_upload_run_id")
        row_number = payload.get("_upload_row_number")
        source_slug = payload.get("_upload_source_slug") or "upload"
        source_id = payload.get("source_id")
        if type(run_id) is not int or type(row_number) is not int or not source_id:
            raise ValueError("The file row is missing its source provenance.")
        pending = self._pending_upload_recalc.pop((account_id, source_slug, source_id), None)
        if pending is not None:
            new_source = pending["new_source"]
            type_changed = pending["type_changed"]
        else:
            new_source = self.connection.execute("""
                SELECT 1 FROM account_sources WHERE account_id = ? AND source_slug = ? LIMIT 1
            """, (account_id, source_slug)).fetchone() is None
            type_changed = False

        sheet_name = payload.get("_upload_sheet_name") or ""
        source_record_url = str(payload.get("source_url") or payload.get("url") or "").strip()[:500]
        observed = timestamp()
        self.connection.execute("""
            INSERT INTO account_sources(
                account_id, source_slug, source_id, run_id, row_number, sheet_name, observed_at,
                source_record_url, last_seen
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_slug, run_id, row_number) DO UPDATE SET
                account_id = excluded.account_id, source_id = excluded.source_id,
                sheet_name = excluded.sheet_name,
                source_record_url = COALESCE(NULLIF(excluded.source_record_url, ''), account_sources.source_record_url),
                last_seen = excluded.last_seen
        """, (account_id, source_slug, source_id, run_id, row_number, sheet_name, observed, source_record_url, observed))

        mapping = payload.get("_upload_mapping", {})
        attributes = dict(payload.get("_upload_attributes") or {})
        for field in ("organization_type", "country", "region", "city", "members", "account_phone",
                      "linkedin_company_url", "platform"):
            header = mapping.get(field)
            value = payload.get(field)
            if value not in (None, "") and (header or field in {"region", "platform"}):
                attributes[header or field] = value
        if payload.get("tags"):
            tag_header = mapping.get("tags")
            attributes[tag_header or "tags"] = payload["tags"]

        prev_attrs = {
            row["header"]: row["value_json"]
            for row in self.connection.execute("""
                SELECT header, value_json FROM account_attributes
                WHERE account_id = ? AND source_slug = ? AND source_id = ?
            """, (account_id, source_slug, source_id))
        }
        scoring_headers = {mapping.get(field) or field for field in ("organization_type", "members", "platform")} | {
            "members", "platform",
        }
        relevant_attr_changed = False
        attr_changed = False
        for header, value in attributes.items():
            key = str(header)
            encoded = compact(value)
            if prev_attrs.get(key) != encoded:
                attr_changed = True
                if key in scoring_headers:
                    relevant_attr_changed = True
            self.connection.execute("""
                INSERT INTO account_attributes(account_id, source_slug, source_id, run_id, row_number,
                                               header, value_json, observed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, source_slug, source_id, header) DO UPDATE SET
                    run_id = excluded.run_id, row_number = excluded.row_number,
                    value_json = excluded.value_json, observed_at = excluded.observed_at
            """, (account_id, source_slug, source_id, run_id, row_number, key, encoded, observed))

        if pending is None and not new_source and not attr_changed:
            return
        facts_changed = refresh_account_facts(self.connection, (account_id,), recalculate_scores=False)
        if (new_source or type_changed or facts_changed > 0 or relevant_attr_changed) and table_exists(
            self.connection, "qualifications"
        ):
            from growth_store import recalculate_scored_accounts

            recalculate_scored_accounts(self.connection, (account_id,))


class FileUploadPreviewStore(SourceStore):
    """Read adapter that uses one suppression snapshot for a large preview."""

    def __init__(self, connection):
        super().__init__(connection)
        self._preview_suppression_rules = suppression_rules(connection)

    def organization_blocked(self, domain):
        return any(rule["kind"] == "domain" and matches_organization_domain(domain, rule["value"])
                   for rule in self._preview_suppression_rules)

    def address_blocked(self, address):
        rules = (rule for rule in self._preview_suppression_rules if rule["kind"] != "account")
        return matching_rule(rules, None, None, (address,)) is not None


def account_sources(connection, account_ids=None):
    """Return registered sources with recorded first and latest observations per account."""
    account_filter = ""
    parameters = ()
    if account_ids is not None:
        parameters = tuple(account_ids)
        if not parameters:
            return {}
        placeholders = ", ".join("?" for _ in parameters)
        account_filter = f"WHERE evidence.account_id IN ({placeholders})"
    rows = connection.execute(f"""
        WITH linked_sources AS (
            SELECT account_id, source AS slug, first_seen_at, COALESCE(last_seen_at, first_seen_at) AS last_seen_at
            FROM source_records WHERE account_id IS NOT NULL
            UNION ALL
            SELECT account_id, source_slug AS slug, first_seen_at, observed_at AS last_seen_at FROM imported_source_evidence
            UNION ALL
            SELECT account_id, source_slug AS slug, observed_at AS first_seen_at, observed_at AS last_seen_at FROM account_sources
        )
        SELECT evidence.account_id, source.slug, source.name,
               MIN(evidence.first_seen_at) AS first_seen_at, MAX(evidence.last_seen_at) AS last_seen_at
        FROM linked_sources evidence
        JOIN ingest_sources source ON source.slug = evidence.slug
        {account_filter}
        GROUP BY evidence.account_id, source.slug, source.name
        ORDER BY evidence.account_id, source.name COLLATE NOCASE, source.slug
    """, parameters)
    sources = {}
    for row in rows:
        sources.setdefault(row["account_id"], []).append(row)
    return sources


def evidence_for_account(connection, account_id):
    rows = connection.execute("""
        SELECT e.*, s.name AS source_name FROM imported_source_evidence e
        JOIN ingest_sources s ON s.slug = e.source_slug
        WHERE e.account_id = ? AND e.source_slug <> 'directory'
        ORDER BY e.observed_at DESC, e.id DESC
    """, (account_id,)).fetchall()
    return [dict(row, raw=json.loads(row["payload_json"])) for row in rows]
