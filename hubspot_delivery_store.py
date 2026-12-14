"""Transactional SQL adapter for outgoing HubSpot handoffs on SQLite and PostgreSQL."""

import json
from datetime import timedelta

from account_store import SqlAccountProfile
from crm_core.hubspot_delivery import DeliveryBusy, SafeHubSpotFailure
from crm_store import directory_listings
from cvent_reads import get_all_cvent_events
from hubspot_store import SqlHubSpotStore
from ingest_store import account_sources
from organization_identity import root_domain
from workflow_store import audit, is_blocked, timestamp, transaction


def migrate_delivery(db):
    """Called in the handoff migration transaction. Never enroll pre-existing records."""
    for table, names in (
        ("accounts", ("hubspot_company_id", "hubspot_portal_id")),
        ("people", ("hubspot_contact_id", "hubspot_portal_id")),
        ("handoffs", ("hubspot_deal_id", "pushed_at")),
    ):
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
        for name in names:
            if name not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT")
    db.execute("""
        CREATE TABLE IF NOT EXISTS hubspot_deliveries (
            handoff_id INTEGER PRIMARY KEY REFERENCES handoffs(id),
            lease_token TEXT, lease_until TEXT, attempts INTEGER NOT NULL DEFAULT 0,
            portal TEXT, identity_domain TEXT, identity_email TEXT,
            company_id TEXT, contact_id TEXT, deal_id TEXT, note_id TEXT, meeting_id TEXT,
            pending_create TEXT, existing_deal INTEGER NOT NULL DEFAULT 0,
            error_code TEXT, error_message TEXT
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS handoffs_delivery_account ON handoffs(account_id, id)")


_LEASE = timedelta(minutes=3)
_BUSY = object()
_PROGRESS = frozenset(("company_id", "contact_id", "deal_id", "note_id", "meeting_id",
                       "pending_create", "existing_deal"))


class SqlHubSpotDeliveryStore:
    def __init__(self, db, *, actor_id=None):
        self.db = db
        self.actor_id = actor_id

    def credentials(self):
        try:
            return SqlHubSpotStore(self.db).stored_key()
        except ValueError:
            raise SafeHubSpotFailure("configuration") from None

    def connected(self):
        return self.db.execute(
            "SELECT 1 FROM hubspot_settings WHERE singleton=1 AND credential IS NOT NULL"
        ).fetchone() is not None

    def _record(self, handoff_id):
        return self.db.execute("""
            SELECT d.*, h.account_id, h.person_id, h.ae_id, h.requested_by, h.outcome, h.context,
                   h.next_step, h.meeting_at, h.created_at, h.payload, h.idempotency_key AS delivery_key,
                   h.hubspot_status, a.domain, a.name AS company_name, a.organization_type AS account_type,
                   a.platform, a.platform_detail, a.deleted_at AS archived_account,
                   p.email, p.origin, p.unlocked, p.deleted_at AS archived_contact,
                   p.name AS contact_name,
                   sdr.name AS sdr_name, cfg.account_id AS portal_id, cfg.pipeline_id, cfg.stage_id,
                   cfg.deal_template, m.owner_id, r.state AS reroute_state
            FROM hubspot_deliveries d JOIN handoffs h ON h.id=d.handoff_id
            JOIN accounts a ON a.id=h.account_id
            JOIN people p ON p.id=h.person_id AND p.account_id=a.id
            JOIN users sdr ON sdr.id=h.requested_by
            LEFT JOIN users ae ON ae.id=h.ae_id AND ae.active=1 AND ae.role='ae'
            LEFT JOIN hubspot_ae_mappings m ON m.user_id=ae.id
            LEFT JOIN handoff_reroutes r ON r.handoff_id=h.id
            JOIN hubspot_settings cfg ON cfg.singleton=1 WHERE h.id=?
        """, (handoff_id,)).fetchone()

    def _evidence(self, row):
        account = row["account_id"]
        sources = account_sources(self.db, [account]).get(account, [])
        row["source"] = ", ".join(source["name"] for source in sources)
        qualification, cvent = SqlAccountProfile(self.db).evidence(account)
        signals = ["Uses Cvent - confirmed"] if cvent else []
        events = get_all_cvent_events(self.db, account_id=account, limit=3)["events"]
        for event in events:
            signals.append(" - ".join(filter(None, (event["event_name"] or "Event", event["start_date_iso"]))))
        for listing in directory_listings(self.db, account)[:1]:
            members = listing.get("members")
            signals.append("Directory of Associations" + (f" - {members} members" if members else " listing"))
        if qualification:
            signals.extend(str(s["label"]) for s in qualification["signals"] if s.get("label"))
        if row["source"]:
            signals.append(f"Sources: {row['source']}")
        row["signals"] = list(dict.fromkeys(signals))
        member = self.db.execute("""
            SELECT v.name FROM campaign_members m JOIN campaigns c ON c.id=m.campaign_id
            JOIN sales_views v ON v.id=c.view_id WHERE m.person_id=? AND m.status='active'
        """, (row["person_id"],)).fetchone()
        row["play"] = member[0] if member else ""
        row["platform"] = row["platform_detail"] if row["platform"] == "other_detected" else row["platform"]
        history = json.loads(row["payload"]).get("conversation", [])
        row["activities"] = [" - ".join(str(a[k]) for k in ("occurred_at", "actor", "channel", "outcome", "note")
                                        if a.get(k)) for a in history[:10]]

    def _prior_links(self, row):
        # A previous company/deal write can be confirmed locally while HubSpot is still indexing it.
        # Qualify every link by the identity used when writing it, including after CRM domain edits.
        prior = self.db.execute("""
            SELECT DISTINCT d.company_id, d.deal_id FROM hubspot_deliveries d
            JOIN handoffs h ON h.id=d.handoff_id
            WHERE h.account_id=? AND d.handoff_id<>? AND d.portal=? AND d.identity_domain=?
              AND d.company_id IS NOT NULL ORDER BY d.company_id, d.deal_id
        """, (row["account_id"], row["handoff_id"], row["portal_id"], row["domain"])).fetchall()
        companies = {record["company_id"] for record in prior}
        if not row["company_id"] and len(companies) == 1:
            row["company_id"] = next(iter(companies))
        row["identity_conflict"] = len(companies) > 1
        row["known_deal_ids"] = tuple(record["deal_id"] for record in prior
                                      if record["company_id"] == row["company_id"] and record["deal_id"])

    def claim(self, handoff_id, token, at, *, retry):
        result = self._claim(handoff_id, token, at, retry=retry)
        if result is _BUSY:
            raise DeliveryBusy()
        return result

    def waiting_after(self, handoff_id):
        row = self.db.execute("""
            SELECT h.id FROM handoffs h JOIN hubspot_deliveries d ON d.handoff_id=h.id
            WHERE h.account_id=(SELECT account_id FROM handoffs WHERE id=?)
              AND h.hubspot_status='pending' AND d.attempts=0 AND d.error_code='waiting_for_account'
            ORDER BY h.id LIMIT 1
        """, (handoff_id,)).fetchone()
        return row[0] if row else None

    def _claim(self, handoff_id, token, at, *, retry):
        with transaction(self.db):
            if retry and self.actor_id is not None and not self.db.execute(
                "SELECT 1 FROM users WHERE id=? AND active=1 AND role='admin'", (self.actor_id,)
            ).fetchone():
                raise PermissionError("Only an active Admin can retry a HubSpot push.")
            raw = self._record(handoff_id)
            if not raw or raw["hubspot_status"] == "pushed" or (raw["attempts"] and not retry):
                return None
            row = dict(raw)
            busy = self.db.execute("""
                SELECT 1 FROM hubspot_deliveries d JOIN handoffs h ON h.id=d.handoff_id
                LEFT JOIN handoff_reroutes r ON r.handoff_id=h.id
                WHERE h.account_id=? AND (
                    (d.lease_token IS NOT NULL AND d.lease_until>?) OR r.lease_until>? OR
                    (d.handoff_id<>? AND d.pending_create IN ('companies','deals'))) LIMIT 1
            """, (row["account_id"], timestamp(at), timestamp(at), handoff_id)).fetchone()
            if busy:
                if row["hubspot_status"] == "pending" and row["attempts"] == 0:
                    self.db.execute("UPDATE hubspot_deliveries SET error_code='waiting_for_account' "
                                    "WHERE handoff_id=?", (handoff_id,))
                return _BUSY
            row["domain"] = root_domain(row["domain"])
            row["contact_email"] = (row["email"] or "").strip().lower()
            if row["origin"] == "apollo" and not row["unlocked"]:
                row["contact_email"] = ""
            row["blocked"] = bool(row["archived_account"] or row["archived_contact"]
                                  or is_blocked(self.db, row["account_id"], row["person_id"]))
            # Keep partially delivered remote identities bound to the same portal, domain and email.
            started = any(row[key] for key in ("company_id", "contact_id", "pending_create"))
            contact_started = bool(row["contact_id"] or row["pending_create"] == "contacts")
            portal = row["portal"] if started else row["portal_id"]
            domain = row["identity_domain"] if started else row["domain"]
            email = row["identity_email"] if contact_started else row["contact_email"]
            if (portal, domain, email) != (row["portal_id"], row["domain"], row["contact_email"]):
                row["blocked"] = True
            self._prior_links(row)
            self._evidence(row)
            self.db.execute("""
                UPDATE hubspot_deliveries SET lease_token=?, lease_until=?, attempts=attempts+1,
                       error_code=CASE WHEN error_code='waiting_for_account' THEN NULL ELSE error_code END,
                       company_id=?, contact_id=?,portal=?,identity_domain=?,identity_email=? WHERE handoff_id=?
            """, (token, timestamp(at + _LEASE), row["company_id"], row["contact_id"], portal, domain, email,
                  handoff_id))
            return row

    def _held(self, handoff_id, token, at):
        row = self._record(handoff_id)
        if not row or row["lease_token"] != token or row["lease_until"] <= timestamp(at):
            raise DeliveryBusy()
        return row

    def _require_current_target(self, row):
        if is_blocked(self.db, row["account_id"], row["person_id"]):
            raise SafeHubSpotFailure("restricted")
        if (row["origin"] == "apollo" and not row["unlocked"]) or (
                row["identity_email"] != (row["email"] or "").strip().lower()
                or row["identity_domain"] != root_domain(row["domain"])
                or row["portal"] != row["portal_id"]):
            raise SafeHubSpotFailure("conflict")

    def checkpoint(self, handoff_id, token, at, **fields):
        if not fields or not fields.keys() <= _PROGRESS:
            raise ValueError("Invalid HubSpot delivery checkpoint.")
        if "existing_deal" in fields:
            fields["existing_deal"] = int(fields["existing_deal"])
        with transaction(self.db):
            row = self._held(handoff_id, token, at)
            if fields.get("pending_create"):
                self._require_current_target(row)
            fields["lease_until"] = timestamp(at + _LEASE)
            updates = ", ".join(f"{key}=?" for key in fields)
            self.db.execute(f"UPDATE hubspot_deliveries SET {updates} WHERE handoff_id=?",
                            (*fields.values(), handoff_id))

    def reroute_checkpoint(self, handoff_id, token, owner_id, at, *, confirmed):
        with transaction(self.db):
            row = self._held(handoff_id, token, at)
            self._require_current_target(row)
            if row["owner_id"] != owner_id:
                raise SafeHubSpotFailure("configuration")
            competing = self.db.execute("""
                SELECT 1 FROM hubspot_deliveries d JOIN handoff_reroutes r ON r.handoff_id=d.handoff_id
                WHERE d.handoff_id<>? AND d.portal=? AND d.deal_id=?
                AND (r.state IN ('syncing','failed') OR d.lease_until>?) LIMIT 1
            """, (handoff_id,row["portal"],row["deal_id"],timestamp(at))).fetchone()
            if competing:
                raise SafeHubSpotFailure("conflict")
            if confirmed:
                self.db.execute("""
                    UPDATE handoff_reroutes SET state='synced',lease_token=NULL,lease_until=NULL,error_message=NULL
                    WHERE handoff_id=?
                """, (handoff_id,))

    def finish(self, handoff_id, token, at):
        with transaction(self.db):
            row = self._held(handoff_id, token, at)
            self._require_current_target(row)
            if not all(row[key] for key in ("company_id", "contact_id", "deal_id", "note_id")) or (
                    row["outcome"] == "meeting_booked" and not row["meeting_id"]):
                raise SafeHubSpotFailure("unknown")
            self.db.execute("UPDATE accounts SET hubspot_company_id=?,hubspot_portal_id=? WHERE id=?",
                            (row["company_id"], row["portal"], row["account_id"]))
            self.db.execute("""
                UPDATE people SET hubspot_contact_id=?,hubspot_portal_id=?,outreach_status='handed_off',
                       status='handed_off',details_revision=details_revision+1 WHERE id=?
            """, (row["contact_id"], row["portal"], row["person_id"]))
            self.db.execute("""
                UPDATE account_work SET stage='handed_off',revision=revision+1
                WHERE account_id=? AND stage NOT IN ('won','lost','handed_off')
            """, (row["account_id"],))
            self.db.execute("UPDATE handoffs SET hubspot_status='pushed',hubspot_deal_id=?,pushed_at=? WHERE id=?",
                            (row["deal_id"], timestamp(at), handoff_id))
            self.db.execute("""UPDATE hubspot_deliveries SET error_code=NULL,error_message=NULL,
                               lease_token=NULL,lease_until=NULL WHERE handoff_id=?""", (handoff_id,))
            audit(self.db, self.actor_id or row["requested_by"], row["account_id"], "hubspot_handoff_pushed",
                  {"handoff_id": handoff_id, "existing_deal": bool(row["existing_deal"])}, at)

    def fail(self, handoff_id, token, at, code, message):
        with transaction(self.db):
            row = self._held(handoff_id, token, at)
            self.db.execute("UPDATE handoffs SET hubspot_status='failed' WHERE id=?", (handoff_id,))
            self.db.execute("""UPDATE hubspot_deliveries SET lease_token=NULL,lease_until=NULL,
                               error_code=?, error_message=? WHERE handoff_id=?""", (code, message, handoff_id))
            audit(self.db, self.actor_id or row["requested_by"], row["account_id"], "hubspot_handoff_failed",
                  {"handoff_id": handoff_id, "error_code": code}, at)
