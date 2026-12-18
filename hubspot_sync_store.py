"""SQL persistence adapter for R3-04 HubSpot inbound suppression synchronization."""

from crm_core.hubspot_delivery import SafeHubSpotFailure
from growth_store import reconcile_suppression_qualification_changes
from hubspot_store import SqlHubSpotStore
from suppression_projection import refresh_account_suppression
from workflow_store import audit, timestamp, transaction, utcnow


def migrate_suppression_sync(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS hubspot_suppression_sync (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            status TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('idle', 'running', 'ok', 'failed')),
            lease_token TEXT,
            lease_until TEXT,
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            last_sync_at TEXT,
            last_success_at TEXT,
            next_run_at TEXT,
            last_error TEXT,
            added INTEGER NOT NULL DEFAULT 0,
            updated INTEGER NOT NULL DEFAULT 0,
            removed INTEGER NOT NULL DEFAULT 0
        )
    """)
    connection.execute("INSERT OR IGNORE INTO hubspot_suppression_sync(singleton) VALUES (1)")


def initialize(connection):
    with transaction(connection):
        migrate_suppression_sync(connection)


class SqlHubSpotSyncStore:
    def __init__(self, db, *, clock=None):
        self.db = db
        self._clock = clock or utcnow

    def atomic(self):
        return transaction(self.db)

    def connected(self):
        return self.db.execute(
            "SELECT 1 FROM hubspot_settings WHERE singleton=1 AND credential IS NOT NULL"
        ).fetchone() is not None

    def portal_id(self):
        row = self.db.execute("SELECT account_id FROM hubspot_settings WHERE singleton=1").fetchone()
        return row[0] if row else ""

    def credentials(self):
        try:
            return SqlHubSpotStore(self.db).stored_key()
        except ValueError:
            raise SafeHubSpotFailure("configuration") from None

    def sync_state(self):
        row = self.db.execute("SELECT * FROM hubspot_suppression_sync WHERE singleton=1").fetchone()
        return dict(row) if row else {
            "status": "idle", "attempts": 0, "last_sync_at": None, "last_success_at": None,
            "next_run_at": None, "last_error": None, "added": 0, "updated": 0, "removed": 0,
        }

    def claim_sync(self, token, at, lease_until):
        now_text = timestamp(at)
        changed = self.db.execute("""
            UPDATE hubspot_suppression_sync
            SET status='running', lease_token=?, lease_until=?
            WHERE singleton=1 AND (lease_token IS NULL OR lease_until <= ?)
        """, (token, timestamp(lease_until), now_text)).rowcount
        if changed != 1:
            return None
        return self.sync_state()

    def finish_sync(self, token, at, *, added, updated, removed, next_run_at):
        now_text = timestamp(at)
        self.db.execute("""
            UPDATE hubspot_suppression_sync
            SET status='ok', lease_token=NULL, lease_until=NULL, attempts=0,
                last_sync_at=?, last_success_at=?, next_run_at=?, last_error=NULL,
                added=?, updated=?, removed=?
            WHERE singleton=1 AND lease_token=?
        """, (now_text, now_text, timestamp(next_run_at), added, updated, removed, token))

    def fail_sync(self, token, at, message, *, attempts, next_run_at):
        self.db.execute("""
            UPDATE hubspot_suppression_sync
            SET status='failed', lease_token=NULL, lease_until=NULL, attempts=?,
                last_sync_at=?, next_run_at=?, last_error=?
            WHERE singleton=1 AND lease_token=?
        """, (attempts, timestamp(at), timestamp(next_run_at), message, token))

    def active_hubspot_rules(self):
        rows = self.db.execute("""
            SELECT id, value, reason FROM suppression
            WHERE kind='domain' AND source='hubspot' AND removed_at IS NULL
            ORDER BY id
        """).fetchall()
        return [dict(row) for row in rows]

    def existing_non_hubspot_domains(self):
        rows = self.db.execute("""
            SELECT LOWER(value) FROM suppression
            WHERE kind='domain' AND source<>'hubspot' AND removed_at IS NULL
        """).fetchall()
        return {row[0] for row in rows}

    def upsert_hubspot_rule(self, domain, reason, at):
        existing = self.db.execute("""
            SELECT id, reason, source, removed_at FROM suppression WHERE kind='domain' AND value=?
        """, (domain,)).fetchone()
        if existing is not None and existing["removed_at"] is None:
            if existing["source"] != "hubspot":
                return "unchanged"
            if existing["reason"] == reason:
                return "unchanged"
            self.db.execute("""
                UPDATE suppression SET reason=?, reason_note='', created_at=?
                WHERE id=? AND source='hubspot' AND removed_at IS NULL
            """, (reason, timestamp(at), existing["id"]))
            return "updated"
        self.db.execute("""
            INSERT INTO suppression(kind, value, reason, source, reason_note, created_by, created_at)
            VALUES ('domain', ?, ?, 'hubspot', '', NULL, ?)
            ON CONFLICT (kind, value) DO UPDATE SET
                reason=excluded.reason, source='hubspot', reason_note='',
                created_by=NULL, created_at=excluded.created_at, removed_at=NULL
            WHERE suppression.removed_at IS NOT NULL
        """, (domain, reason, timestamp(at)))
        return "added"

    def remove_hubspot_rule(self, rule_id, at):
        return self.db.execute("""
            UPDATE suppression SET removed_at=?
            WHERE id=? AND source='hubspot' AND removed_at IS NULL
        """, (timestamp(at), rule_id)).rowcount == 1

    def refresh_suppressed_accounts(self):
        suppressed_ids, unsuppressed_ids = refresh_account_suppression(self.db)
        if suppressed_ids or unsuppressed_ids:
            reconcile_suppression_qualification_changes(
                self.db, suppressed_ids, unsuppressed_ids, observed=self._clock(),
            )

    def audit(self, actor_id, account_id, action, details, at):
        audit(self.db, actor_id, account_id, action, details, at)
