"""SQLite and PostgreSQL persistence for HubSpot deal outcome snapshots."""

from assignment_history_store import end_assignment
from crm_core.hubspot_delivery import SafeHubSpotFailure
from hubspot_store import SqlHubSpotStore
from workflow_store import suppression_reason, timestamp, transaction


def migrate_outcome_sync(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS handoff_deal_outcomes (
            handoff_id INTEGER PRIMARY KEY REFERENCES handoffs(id),
            portal_id TEXT NOT NULL,
            deal_id TEXT NOT NULL,
            deal_stage TEXT NOT NULL,
            amount TEXT,
            currency TEXT,
            close_date TEXT,
            outcome TEXT NOT NULL CHECK (outcome IN ('open', 'won', 'lost')),
            synced_at TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS hubspot_outcome_sync (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            status TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('idle', 'running', 'ok', 'failed')),
            lease_token TEXT,
            lease_until TEXT,
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            last_sync_at TEXT,
            last_success_at TEXT,
            next_run_at TEXT,
            last_error TEXT,
            updated INTEGER NOT NULL DEFAULT 0,
            recycled INTEGER NOT NULL DEFAULT 0,
            missing INTEGER NOT NULL DEFAULT 0
        )
    """)
    db.execute("INSERT OR IGNORE INTO hubspot_outcome_sync(singleton) VALUES (1)")


def initialize(db):
    with transaction(db):
        migrate_outcome_sync(db)


class SqlHubSpotOutcomeStore:
    def __init__(self, db):
        self.db = db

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
        return dict(self.db.execute("SELECT * FROM hubspot_outcome_sync WHERE singleton=1").fetchone())

    def claim_sync(self, token, at, lease_until):
        claimed = self.db.execute("""
            UPDATE hubspot_outcome_sync SET status='running', lease_token=?, lease_until=?
            WHERE singleton=1 AND (lease_token IS NULL OR lease_until <= ?)
        """, (token, timestamp(lease_until), timestamp(at)))
        return self.sync_state() if claimed.rowcount == 1 else None

    def owns_sync(self, token, at):
        # Fence the subsequent outcome and assignment updates in the same transaction.
        return self.db.execute("""
            UPDATE hubspot_outcome_sync SET lease_token=lease_token
            WHERE singleton=1 AND lease_token=? AND lease_until > ?
        """, (token, timestamp(at))).rowcount == 1

    def finish_sync(self, token, at, *, updated, recycled, missing, next_run_at):
        now = timestamp(at)
        self.db.execute("""
            UPDATE hubspot_outcome_sync
            SET status='ok', lease_token=NULL, lease_until=NULL, attempts=0,
                last_sync_at=?, last_success_at=?, next_run_at=?, last_error=NULL,
                updated=?, recycled=?, missing=?
            WHERE singleton=1 AND lease_token=? AND lease_until > ?
        """, (now, now, timestamp(next_run_at), updated, recycled, missing, token, now))

    def fail_sync(self, token, at, message, *, attempts, next_run_at):
        now = timestamp(at)
        self.db.execute("""
            UPDATE hubspot_outcome_sync
            SET status='failed', lease_token=NULL, lease_until=NULL, attempts=?,
                last_sync_at=?, next_run_at=?, last_error=?
            WHERE singleton=1 AND lease_token=? AND lease_until > ?
        """, (attempts, now, timestamp(next_run_at), message, token, now))

    def linked_handoffs(self, portal):
        return [dict(row) for row in self.db.execute("""
            SELECT h.id, h.account_id, d.deal_id, s.outcome AS previous_outcome
            FROM handoffs h
            LEFT JOIN hubspot_deliveries d ON d.handoff_id=h.id AND d.portal=?
                AND d.deal_id=h.hubspot_deal_id AND TRIM(d.deal_id) <> ''
            LEFT JOIN handoff_deal_outcomes s ON s.handoff_id=h.id AND s.portal_id=d.portal AND s.deal_id=d.deal_id
            WHERE h.hubspot_status='pushed' ORDER BY h.id
        """, (portal,))]

    def save_outcome(self, handoff_id, portal, deal_id, outcome, at):
        return self.db.execute("""
            INSERT INTO handoff_deal_outcomes(handoff_id, portal_id, deal_id, deal_stage, amount,
                                              currency, close_date, outcome, synced_at)
            SELECT h.id, d.portal, d.deal_id, ?, ?, ?, ?, ?, ?
            FROM handoffs h JOIN hubspot_deliveries d ON d.handoff_id=h.id
            WHERE h.id=? AND h.hubspot_status='pushed' AND d.portal=? AND h.hubspot_deal_id=?
              AND d.deal_id=h.hubspot_deal_id AND TRIM(d.deal_id) <> ''
            ON CONFLICT (handoff_id) DO UPDATE SET
                portal_id=excluded.portal_id, deal_id=excluded.deal_id, deal_stage=excluded.deal_stage,
                amount=excluded.amount, currency=excluded.currency, close_date=excluded.close_date,
                outcome=excluded.outcome, synced_at=excluded.synced_at
        """, (outcome.deal_stage, str(outcome.amount) if outcome.amount is not None else None,
              outcome.currency, str(outcome.close_date) if outcome.close_date is not None else None,
              outcome.outcome, timestamp(at), handoff_id, portal, deal_id)).rowcount == 1

    def account_state(self, account_id):
        row = self.db.execute("""
            SELECT a.id, a.suppressed, w.stage, w.owner_id, w.revision,
                   (SELECT h.hubspot_status FROM handoffs h
                    JOIN hubspot_deliveries d ON d.handoff_id=h.id
                    WHERE h.account_id=a.id ORDER BY h.created_at DESC, h.id DESC
                    LIMIT 1) AS latest_delivery_status
            FROM accounts a JOIN account_work w ON w.account_id=a.id
            WHERE a.id=? AND a.deleted_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM account_merges m WHERE m.from_id=a.id)
        """, (account_id,)).fetchone()
        return dict(row) if row is not None else None

    def apply_account_stage(self, account, stage, at, *, release=False):
        account_id = account["id"]
        if release and suppression_reason(self.db, account_id):
            return False
        now = timestamp(at)
        changed = self.db.execute("""
            UPDATE account_work SET stage=?, revision=revision+1,
                owner_id=CASE WHEN ? THEN NULL ELSE owner_id END,
                assigned_at=CASE WHEN ? THEN NULL ELSE assigned_at END
            WHERE account_id=? AND revision=? AND (stage <> ? OR (? AND owner_id IS NOT NULL))
              AND EXISTS (SELECT 1 FROM accounts a WHERE a.id=account_work.account_id AND a.deleted_at IS NULL
                            AND (NOT ? OR NOT a.suppressed))
              AND NOT EXISTS (SELECT 1 FROM account_merges m WHERE m.from_id=account_work.account_id)
              AND (NOT ? OR NOT EXISTS (
                  SELECT 1 FROM handoffs h JOIN hubspot_deliveries d ON d.handoff_id=h.id
                  WHERE h.account_id=account_work.account_id AND h.hubspot_status <> 'pushed'
                    AND d.lease_token IS NOT NULL AND d.lease_until > ?
              ))
        """, (stage, release, release, account_id, account["revision"], stage, release, release, release, now))
        if changed.rowcount != 1:
            return False
        if release:
            end_assignment(self.db, account_id, now)
            self.db.execute("""
                UPDATE coverages SET cancelled_at=?
                WHERE account_id=? AND cancelled_at IS NULL AND ends_at > ?
            """, (now, account_id, now))
            # Open tasks retain their records and transfer through normal reassignment.
        return True
