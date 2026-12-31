"""SQLite and PostgreSQL persistence with Fernet encryption for sequencer settings."""

import json
import os

from cryptography.fernet import Fernet, InvalidToken

from crm_core.account_facts import verified_event_date
from crm_core.sequencer import CUSTOM_FIELD_KEYS, SequencerError
from workflow_store import SAVED_CVENT_EVENT, audit, timestamp, transaction


def create_schema(connection):
    """Add sequencer configuration alongside existing CRM tables in the caller's transaction."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS sequencer_settings (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
            provider TEXT NOT NULL DEFAULT '',
            credential_source TEXT NOT NULL DEFAULT '' CHECK (credential_source IN ('', 'encrypted', 'env')),
            api_key_encrypted TEXT,
            webhook_secret_encrypted TEXT,
            default_email_account_id TEXT NOT NULL DEFAULT '',
            custom_field_map_json TEXT NOT NULL DEFAULT '{}',
            sequences_json TEXT NOT NULL DEFAULT '[]',
            mailboxes_json TEXT NOT NULL DEFAULT '[]',
            custom_fields_json TEXT NOT NULL DEFAULT '[]',
            last_tested_at TEXT
        )
    """)
    connection.execute("INSERT OR IGNORE INTO sequencer_settings(singleton) VALUES (1)")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS sequencer_stop_intents (
            id INTEGER PRIMARY KEY,
            member_id INTEGER NOT NULL REFERENCES campaign_members(id),
            person_id INTEGER NOT NULL REFERENCES people(id),
            external_contact_id TEXT NOT NULL DEFAULT '',
            external_sequence_id TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT 'suppressed',
            state TEXT NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'sent', 'failed', 'skipped_no_external_id')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            last_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (member_id, reason)
        )
    """)


def initialize(connection):
    with transaction(connection):
        create_schema(connection)


def _has_table(connection, name):
    if getattr(connection, "dialect", "sqlite") == "postgresql":
        row = connection.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = current_schema() AND table_name = ?
        """, (name,)).fetchone()
        return row is not None
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


class SqlStopIntentStore:
    def __init__(self, connection):
        self.connection = connection

    def pending_stop_intents(self, *, limit=50):
        return [
            dict(row)
            for row in self.connection.execute(
                "SELECT * FROM sequencer_stop_intents WHERE state = 'pending' ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
        ]

    def mark_stop_sent(self, intent_id, observed_at):
        self.connection.execute(
            "UPDATE sequencer_stop_intents SET state = 'sent', attempts = attempts + 1, last_error = '', updated_at = ? WHERE id = ?",
            (timestamp(observed_at), intent_id),
        )

    def mark_stop_skipped(self, intent_id, reason, observed_at):
        self.connection.execute(
            "UPDATE sequencer_stop_intents SET state = 'skipped_no_external_id', last_error = ?, updated_at = ? WHERE id = ?",
            (reason, timestamp(observed_at), intent_id),
        )

    def mark_stop_retry_or_failed(self, intent_id, attempts, error, *, failed, observed_at):
        self.connection.execute(
            "UPDATE sequencer_stop_intents SET state = ?, attempts = ?, last_error = ?, updated_at = ? WHERE id = ?",
            ("failed" if failed else "pending", attempts, error, timestamp(observed_at), intent_id),
        )

    def campaign_stop_intents(self, campaign_id):
        if not _has_table(self.connection, "sequencer_stop_intents"):
            return []
        return [
            dict(row)
            for row in self.connection.execute("""
                SELECT i.id, i.member_id, i.person_id, i.external_contact_id, i.external_sequence_id,
                       i.reason, i.state, i.attempts, i.last_error, i.created_at, i.updated_at,
                       p.name AS person_name, a.id AS account_id, a.name AS account_name
                FROM sequencer_stop_intents i
                JOIN campaign_members m ON m.id = i.member_id
                JOIN people p ON p.id = i.person_id
                JOIN accounts a ON a.id = p.account_id
                WHERE m.campaign_id = ?
                  AND i.state IN ('pending', 'skipped_no_external_id', 'failed')
                ORDER BY i.id DESC
            """, (campaign_id,)).fetchall()
        ]


class SqlSequencerStore:
    def __init__(self, connection, encryption_key=None):
        self.db = connection
        self._encryption_key = encryption_key

    def _raw_encryption_key(self):
        if self._encryption_key is not None:
            return self._encryption_key
        return os.environ.get("CRM_SEQUENCER_ENCRYPTION_KEY", "")

    def has_vault(self):
        try:
            Fernet(self._raw_encryption_key())
            return True
        except (ValueError, TypeError):
            return False

    def require_vault(self):
        try:
            return Fernet(self._raw_encryption_key())
        except (ValueError, TypeError):
            raise SequencerError(
                "Configure a valid CRM_SEQUENCER_ENCRYPTION_KEY on the server to save encrypted credentials."
            ) from None

    def public_state(self):
        row = self.db.execute("""
            SELECT revision, provider, credential_source,
                   api_key_encrypted IS NOT NULL AS api_key_configured,
                   webhook_secret_encrypted IS NOT NULL AS webhook_secret_configured,
                   default_email_account_id, custom_field_map_json,
                   sequences_json, mailboxes_json, custom_fields_json, last_tested_at
            FROM sequencer_settings WHERE singleton = 1
        """).fetchone()
        api_key_configured = bool(row["api_key_configured"])
        webhook_secret_configured = bool(row["webhook_secret_configured"])
        return {
            "revision": row["revision"],
            "provider": row["provider"],
            "credential_source": row["credential_source"],
            "connected": bool(row["last_tested_at"] and row["provider"]),
            "api_key_configured": api_key_configured,
            "webhook_secret_configured": webhook_secret_configured,
            "default_email_account_id": row["default_email_account_id"],
            "custom_field_map": json.loads(row["custom_field_map_json"] or "{}"),
            "sequences": json.loads(row["sequences_json"] or "[]"),
            "mailboxes": json.loads(row["mailboxes_json"] or "[]"),
            "custom_fields": json.loads(row["custom_fields_json"] or "[]"),
            "last_tested_at": row["last_tested_at"],
            "custom_field_keys": CUSTOM_FIELD_KEYS,
        }

    def _decrypt(self, vault, ciphertext, label):
        if ciphertext is None:
            return None
        try:
            return vault.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError):
            raise SequencerError(
                f"The saved {label} could not be decrypted. Check CRM_SEQUENCER_ENCRYPTION_KEY."
            ) from None

    def stored_credentials(self):
        row = self.db.execute("""
            SELECT api_key_encrypted, webhook_secret_encrypted
            FROM sequencer_settings WHERE singleton = 1
        """).fetchone()
        if row["api_key_encrypted"] is None and row["webhook_secret_encrypted"] is None:
            return None, None
        vault = self.require_vault()
        api_key = self._decrypt(vault, row["api_key_encrypted"], "Apollo API key")
        webhook_secret = self._decrypt(vault, row["webhook_secret_encrypted"], "webhook signing secret")
        return api_key, webhook_secret

    def stored_webhook_secret(self):
        row = self.db.execute(
            "SELECT webhook_secret_encrypted FROM sequencer_settings WHERE singleton = 1"
        ).fetchone()
        if row is None or row["webhook_secret_encrypted"] is None:
            return None
        vault = self.require_vault()
        return self._decrypt(vault, row["webhook_secret_encrypted"], "webhook signing secret")

    def _advance(self, actor_id, revision):
        actor = self.db.execute(
            "SELECT 1 FROM users WHERE id = ? AND active = 1 AND role = 'admin'",
            (actor_id,),
        ).fetchone()
        if not actor:
            raise PermissionError("Only an active administrator can change sequencer settings.")
        updated = self.db.execute("""
            UPDATE sequencer_settings SET revision = revision + 1 WHERE singleton = 1 AND revision = ?
        """, (revision,))
        if updated.rowcount != 1:
            raise SequencerError("Sequencer settings changed. Reload the page and try again.", status=409)

    def save_connection(
        self,
        revision,
        provider,
        api_key,
        webhook_secret,
        snapshot,
        actor_id,
        at,
        *,
        credential_source,
        email_account_id,
        custom_field_map,
    ):
        vault = self.require_vault() if (api_key is not None or webhook_secret is not None) else None
        encrypted_api_key = (
            vault.encrypt(api_key.encode("utf-8")).decode("ascii")
            if api_key is not None
            else None
        )
        encrypted_webhook = (
            vault.encrypt(webhook_secret.encode("utf-8")).decode("ascii")
            if webhook_secret is not None
            else None
        )
        with transaction(self.db):
            self._advance(actor_id, revision)
            if credential_source == "env":
                next_api_key_sql = "NULL"
                api_params = ()
            elif encrypted_api_key is not None:
                next_api_key_sql = "?"
                api_params = (encrypted_api_key,)
            else:
                next_api_key_sql = "api_key_encrypted"
                api_params = ()
            if encrypted_webhook is not None:
                next_webhook_sql = "?"
                webhook_params = (encrypted_webhook,)
            else:
                next_webhook_sql = "webhook_secret_encrypted"
                webhook_params = ()
            custom_fields_json = (
                json.dumps(list(snapshot.custom_fields))
                if snapshot.custom_fields_available
                else "custom_fields_json"
            )
            params = (
                provider,
                credential_source,
                *api_params,
                *webhook_params,
                email_account_id,
                json.dumps(dict(custom_field_map)),
                json.dumps([item.as_dict() for item in snapshot.sequences]),
                json.dumps([item.as_dict() for item in snapshot.mailboxes]),
            )
            if snapshot.custom_fields_available:
                custom_fields_sql = "?"
                params = (*params, custom_fields_json)
            else:
                custom_fields_sql = "custom_fields_json"
            self.db.execute(f"""
                UPDATE sequencer_settings
                SET provider = ?,
                    credential_source = ?,
                    api_key_encrypted = {next_api_key_sql},
                    webhook_secret_encrypted = {next_webhook_sql},
                    default_email_account_id = ?,
                    custom_field_map_json = ?,
                    sequences_json = ?,
                    mailboxes_json = ?,
                    custom_fields_json = {custom_fields_sql},
                    last_tested_at = ?
                WHERE singleton = 1
            """, (*params, timestamp(at)))
            audit(self.db, actor_id, None, "sequencer_connection_verified", {
                "revision": revision + 1,
                "provider": provider,
                "credential_source": credential_source,
                "sequence_count": len(snapshot.sequences),
                "mailbox_count": len(snapshot.mailboxes),
            }, at)

    def save_preferences(self, revision, default_email_account_id, custom_field_map, actor_id, at):
        with transaction(self.db):
            self._advance(actor_id, revision)
            self.db.execute("""
                UPDATE sequencer_settings
                SET default_email_account_id = ?, custom_field_map_json = ?
                WHERE singleton = 1
            """, (default_email_account_id, json.dumps(dict(custom_field_map))))
            audit(self.db, actor_id, None, "sequencer_settings_saved", {
                "revision": revision + 1,
                "mapped_fields": len(custom_field_map),
                "has_default_mailbox": bool(default_email_account_id),
            }, at)

    def personalization_source(self, person_id, local_day):
        """Read-only projection supplying the raw inputs for R5-01's seven custom fields."""
        day_iso = str(local_day)
        row = self.db.execute("""
            SELECT p.id AS person_id, p.name AS person_name, p.email AS person_email, p.title AS person_title,
                   a.id AS account_id, a.name AS account_name, a.organization_type,
                   a.platform, a.platform_detail, a.next_event_date,
                   u.name AS sdr_name
            FROM people p
            JOIN accounts a ON a.id = p.account_id
            LEFT JOIN account_work w ON w.account_id = a.id
            LEFT JOIN users u ON u.id = w.owner_id
            WHERE p.id = ? AND p.deleted_at IS NULL AND a.deleted_at IS NULL
        """, (person_id,)).fetchone()
        if row is None:
            return None

        candidates = []
        if _has_table(self.db, "cvent_read"):
            cvent_rows = self.db.execute(f"""
                SELECT e.event_name, e.start_date_iso
                FROM cvent_read e
                WHERE e.company_id = ? AND e.start_date_iso >= ? AND {SAVED_CVENT_EVENT}
                ORDER BY e.start_date_iso, e.event_name
            """, (row["account_id"], day_iso)).fetchall()
            for item in cvent_rows:
                parsed = verified_event_date(item["start_date_iso"])
                if parsed is not None:
                    candidates.append((parsed.isoformat(), (item["event_name"] or "").strip()))
                    break
        if _has_table(self.db, "events") and _has_table(self.db, "event_orgs"):
            crawl_rows = self.db.execute("""
                SELECT e.name, e.start_date
                FROM event_orgs eo
                JOIN events e ON e.id = eo.event_id
                WHERE eo.account_id = ? AND eo.role = 'host' AND e.start_date >= ?
                ORDER BY e.start_date, e.name
            """, (row["account_id"], day_iso)).fetchall()
            for item in crawl_rows:
                parsed = verified_event_date(item["start_date"])
                if parsed is not None:
                    candidates.append((parsed.isoformat(), (item["name"] or "").strip()))
                    break

        if candidates:
            next_event_date, next_event_name = min(candidates, key=lambda item: (item[0], item[1].casefold()))
        else:
            stored = row["next_event_date"]
            parsed = verified_event_date(stored) if stored else None
            next_event_date = parsed.isoformat() if parsed is not None and parsed.isoformat() >= day_iso else ""
            next_event_name = ""

        return {
            "person_id": row["person_id"],
            "person_name": row["person_name"] or "",
            "person_email": row["person_email"] or "",
            "person_title": row["person_title"] or "",
            "account_id": row["account_id"],
            "account_name": row["account_name"] or "",
            "organization_type": row["organization_type"] or "Unknown",
            "platform": row["platform"] or "unknown",
            "platform_detail": row["platform_detail"] or "",
            "next_event_name": next_event_name,
            "next_event_date": next_event_date,
            "sdr_name": row["sdr_name"] or "",
        }
