"""Atomic persistence for manual receiving-AE decisions and owner synchronization."""
import json

from crm_core.handoffs import HandoffConflict
from hubspot_store import SqlHubSpotStore
from workflow_store import audit, is_blocked, timestamp, transaction


def migrate_reroutes(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS handoff_reroutes (
            handoff_id INTEGER PRIMARY KEY REFERENCES handoffs(id),
            target_ae_id INTEGER NOT NULL REFERENCES users(id),
            version INTEGER NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('local','waiting','syncing','synced','failed')),
            lease_token TEXT, lease_until TEXT, error_message TEXT
        )
    """)


class SqlHandoffRerouteStore:
    def __init__(self, db):
        self.db = db

    def atomic(self):
        return transaction(self.db)

    def staff(self, actor_id):
        return self.db.execute("""
            SELECT 1 FROM users WHERE id=? AND active=1 AND role IN ('admin','manager')
        """, (actor_id,)).fetchone() is not None

    def status(self, handoff_id):
        row = self.db.execute("""
            SELECT target_ae_id,version,state,error_message FROM handoff_reroutes WHERE handoff_id=?
        """, (handoff_id,)).fetchone()
        return dict(row) if row else None

    def record(self, handoff_id):
        row = self.db.execute("""
            SELECT h.id,h.ae_id,h.account_id,h.person_id,h.payload,h.status,
                   h.hubspot_deal_id AS final_deal, d.deal_id,d.company_id,d.portal,
                   (d.handoff_id IS NOT NULL) AS enrolled,(d.pending_create='deals') AS unknown_deal,
                   (a.deleted_at IS NOT NULL OR p.deleted_at IS NOT NULL) AS archived,
                   cfg.account_id AS configured_portal,r.state,COALESCE(r.version,0) AS version
            FROM handoffs h JOIN accounts a ON a.id=h.account_id
            JOIN people p ON p.id=h.person_id AND p.account_id=h.account_id
            LEFT JOIN hubspot_deliveries d ON d.handoff_id=h.id
            LEFT JOIN handoff_reroutes r ON r.handoff_id=h.id
            LEFT JOIN hubspot_settings cfg ON cfg.singleton=1 WHERE h.id=?
        """, (handoff_id,)).fetchone()
        return dict(row) if row else None

    def target(self, ae_id):
        return self.db.execute("""
            SELECT u.id,m.owner_id FROM users u LEFT JOIN hubspot_ae_mappings m ON m.user_id=u.id
            WHERE u.id=? AND u.role='ae' AND u.active=1
        """, (ae_id,)).fetchone()

    def blocked(self, account_id, person_id):
        return is_blocked(self.db, account_id, person_id)

    def busy(self, record, at):
        if record["status"] == "delivering":
            return True
        # A pending delivery can discover a shared deal during its provider call. Serialize
        # explicit owner changes with active pushes for this account and the exact known deal.
        return self.db.execute("""
            SELECT 1 FROM handoffs h JOIN hubspot_deliveries d ON d.handoff_id=h.id
            LEFT JOIN handoff_reroutes r ON r.handoff_id=h.id
            WHERE (h.account_id=? OR (d.portal=? AND d.deal_id=?)) AND
                  (d.lease_until>? OR r.lease_until>? OR
                   (h.id<>? AND r.state IN ('failed','syncing') AND d.portal=? AND d.deal_id=?)) LIMIT 1
        """, (record["account_id"],record["portal"],record["deal_id"],timestamp(at),timestamp(at),
              record["id"],record["portal"],record["deal_id"])).fetchone() is not None

    def decide(self, row, actor_id, ae_id, state, at):
        payload = json.loads(row["payload"])
        payload["ae_id"] = ae_id
        self.db.execute("UPDATE handoffs SET ae_id=?,payload=? WHERE id=?", (ae_id,json.dumps(payload),row["id"]))
        self.db.execute("""
            INSERT INTO handoff_reroutes(handoff_id,target_ae_id,version,state) VALUES (?,?,?,?)
            ON CONFLICT (handoff_id) DO UPDATE SET target_ae_id=excluded.target_ae_id,
                version=excluded.version,state=excluded.state,error_message=NULL,lease_token=NULL,lease_until=NULL
        """, (row["id"],ae_id,row["version"]+1,state))
        audit(self.db, actor_id, row["account_id"], "handoff_rerouted", {"handoff_id":row["id"],
              "before":{"ae_id":row["ae_id"]}, "after":{"ae_id":ae_id,"method":"manual"}}, at)

    def claim(self, handoff_id, token, until):
        self.db.execute("""
            UPDATE handoff_reroutes SET state='syncing',lease_token=?,lease_until=?,error_message=NULL
            WHERE handoff_id=?
        """, (token,timestamp(until),handoff_id))

    def settle(self, handoff_id, token, error, at):
        changed = self.db.execute("""
            UPDATE handoff_reroutes SET state=?,lease_token=NULL,lease_until=NULL,error_message=?
            WHERE handoff_id=? AND lease_token=?
        """, ("failed" if error else "synced",error,handoff_id,token)).rowcount
        if changed != 1:
            raise HandoffConflict("Another request is reconciling this owner change. Refresh the handoff.")

    def credentials(self):
        return SqlHubSpotStore(self.db).stored_key()

