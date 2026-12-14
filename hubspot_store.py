"""SQL persistence and authenticated credential encryption for HubSpot settings."""

import json
import os

from cryptography.fernet import Fernet, InvalidToken

from crm_core.hubspot import DEFAULT_DEAL_TEMPLATE
from workflow_store import audit, transaction


def create_schema(connection):
    """Add configuration alongside existing business records in the caller's transaction."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS hubspot_settings (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            revision INTEGER NOT NULL DEFAULT 0 CHECK (revision >= 0),
            credential TEXT, account_id TEXT NOT NULL DEFAULT '',
            pipelines TEXT NOT NULL DEFAULT '[]', owners TEXT NOT NULL DEFAULT '[]',
            pipeline_id TEXT NOT NULL DEFAULT '', stage_id TEXT NOT NULL DEFAULT '',
            deal_template TEXT NOT NULL, property_result TEXT
        )
    """)
    connection.execute("""INSERT OR IGNORE INTO hubspot_settings(singleton, deal_template)
                          VALUES (1, ?)""", (DEFAULT_DEAL_TEMPLATE,))
    connection.execute("""
        CREATE TABLE IF NOT EXISTS hubspot_ae_mappings (
            user_id INTEGER PRIMARY KEY REFERENCES users(id), owner_id TEXT NOT NULL,
            region TEXT NOT NULL CHECK (length(trim(region)) > 0)
        )
    """)


def initialize(connection):
    with transaction(connection):
        create_schema(connection)


def _stage_available(pipelines, pipeline_id, stage_id):
    return any(p["id"] == pipeline_id and any(s["id"] == stage_id for s in p["stages"])
               for p in pipelines)


class SqlHubSpotStore:
    def __init__(self, connection, encryption_key=None):
        self.db = connection
        self._encryption_key = encryption_key

    def require_vault(self):
        key = self._encryption_key
        if key is None:
            key = os.environ.get("CRM_HUBSPOT_ENCRYPTION_KEY", "")
        try:
            return Fernet(key)
        except (ValueError, TypeError):
            raise ValueError("Configure a valid CRM_HUBSPOT_ENCRYPTION_KEY on the server.") from None

    def public_state(self):
        row = dict(self.db.execute("""
            SELECT revision, credential IS NOT NULL AS connected, account_id, pipelines, owners,
                   pipeline_id, stage_id, deal_template, property_result
            FROM hubspot_settings WHERE singleton = 1
        """).fetchone())
        row["connected"] = bool(row["connected"])
        for name in ("pipelines", "owners", "property_result"):
            if row[name] is not None:
                row[name] = json.loads(row[name])
        row["aes"] = [dict(ae) for ae in self.db.execute("""
            SELECT u.id, u.name, COALESCE(m.owner_id, '') AS owner_id, COALESCE(m.region, '') AS region
            FROM users u LEFT JOIN hubspot_ae_mappings m ON m.user_id = u.id
            WHERE u.active = 1 AND u.role = 'ae' ORDER BY LOWER(u.name), u.id
        """)]
        return row

    def deal_stage_labels(self):
        state = self.db.execute("SELECT account_id, pipelines FROM hubspot_settings WHERE singleton=1").fetchone()
        labels = {}
        for pipeline in json.loads(state["pipelines"]):
            for stage in pipeline["stages"]:
                key = (state["account_id"], stage["id"])
                label = stage.get("label") or stage["id"]
                labels[key] = label if labels.get(key, label) == label else stage["id"]
        return labels

    def stored_key(self):
        vault = self.require_vault()
        value = self.db.execute("SELECT credential FROM hubspot_settings WHERE singleton=1").fetchone()[0]
        if value is None:
            raise ValueError("Enter the HubSpot Service Key to test the connection.")
        try:
            return vault.decrypt(value.encode("ascii")).decode("utf-8")
        except (InvalidToken, UnicodeError):
            raise ValueError("The saved Service Key could not be decrypted. Check the server encryption key.") from None

    def _advance(self, actor_id, revision):
        actor = self.db.execute("SELECT 1 FROM users WHERE id=? AND active=1 AND role='admin'",
                                (actor_id,)).fetchone()
        if not actor:
            raise PermissionError("Only an active administrator can change HubSpot settings.")
        updated = self.db.execute("""
            UPDATE hubspot_settings SET revision=revision+1 WHERE singleton=1 AND revision=?
        """, (revision,))
        if updated.rowcount != 1:
            raise ValueError("HubSpot settings changed. Reload the page and try again.")

    def save_connection(self, revision, key, catalog, actor_id, at):
        encrypted = self.require_vault().encrypt(key.encode("utf-8")).decode("ascii")
        account = str(catalog["account_id"])
        with transaction(self.db):
            self._advance(actor_id, revision)
            state = self.public_state()
            same = state["account_id"] == account
            pipeline, stage = state["pipeline_id"], state["stage_id"]
            if not same or not _stage_available(catalog["pipelines"], pipeline, stage):
                pipeline, stage = "", ""
            self.db.execute("""
                UPDATE hubspot_settings SET credential=?, account_id=?, pipelines=?, owners=?,
                    pipeline_id=?, stage_id=?,
                    property_result=CASE WHEN account_id=? THEN property_result ELSE NULL END WHERE singleton=1
            """, (encrypted, account, json.dumps(catalog["pipelines"]), json.dumps(catalog["owners"]),
                  pipeline, stage, account))
            valid_owners = {item["id"] for item in catalog["owners"]}
            for row in self.db.execute("""
                SELECT m.user_id, m.owner_id, u.role, u.active FROM hubspot_ae_mappings m
                JOIN users u ON u.id=m.user_id
            """).fetchall():
                if not same or row["owner_id"] not in valid_owners or row["role"] != "ae" or not row["active"]:
                    self.db.execute("DELETE FROM hubspot_ae_mappings WHERE user_id=?", (row["user_id"],))
            audit(self.db, actor_id, None, "hubspot_connection_verified", {"revision": revision + 1}, at)

    def save_settings(self, revision, pipeline_id, stage_id, deal_template, mappings, actor_id, at):
        with transaction(self.db):
            self._advance(actor_id, revision)
            state = self.public_state()
            if not state["connected"]:
                raise ValueError("Test the HubSpot connection first.")
            # Mapping is independently editable before selecting an initial pipeline.
            if (pipeline_id or stage_id) and not _stage_available(state["pipelines"], pipeline_id, stage_id):
                raise ValueError("Select a current pipeline and a stage from that pipeline.")
            aes = {ae["id"] for ae in state["aes"]}
            owners = {owner["id"] for owner in state["owners"]}
            for ae, (owner, region) in mappings.items():
                if ae not in aes or owner not in owners or not region.strip():
                    raise ValueError("Select an active AE, a current HubSpot owner and a region.")
            self.db.execute("""
                UPDATE hubspot_settings SET pipeline_id=?, stage_id=?, deal_template=? WHERE singleton=1
            """, (pipeline_id, stage_id, deal_template))
            self.db.execute("DELETE FROM hubspot_ae_mappings")
            self.db.executemany("INSERT INTO hubspot_ae_mappings(user_id,owner_id,region) VALUES (?,?,?)",
                                [(ae, owner, region) for ae, (owner, region) in mappings.items()])
            audit(self.db, actor_id, None, "hubspot_settings_saved", {
                "revision": revision + 1, "mapped_users": len(mappings),
            }, at)

    def record_properties(self, revision, result, actor_id, at):
        counts = {name: result[name] for name in ("created", "existing")}
        with transaction(self.db):
            self._advance(actor_id, revision)
            self.db.execute("UPDATE hubspot_settings SET property_result=? WHERE singleton=1",
                            (json.dumps(counts),))
            audit(self.db, actor_id, None, "hubspot_properties_checked", counts, at)

    def default_ae_id(self):
        row = self.db.execute("SELECT value FROM workflow_settings WHERE key='handoff_default_ae_id'").fetchone()
        return int(row[0]) if row else None

    def save_default_ae(self, revision, ae_id, actor_id, at):
        with transaction(self.db):
            self._advance(actor_id, revision)
            previous = self.default_ae_id()
            if ae_id is None:
                self.db.execute("DELETE FROM workflow_settings WHERE key='handoff_default_ae_id'")
            else:
                eligible = self.db.execute("""
                    SELECT 1 FROM users u JOIN hubspot_ae_mappings m ON m.user_id=u.id
                    WHERE u.id=? AND u.active=1 AND u.role='ae' AND m.owner_id<>''
                """, (ae_id,)).fetchone()
                if not eligible:
                    raise ValueError("Choose an active AE with a HubSpot owner mapping.")
                self.db.execute("""
                    INSERT INTO workflow_settings(key,value) VALUES ('handoff_default_ae_id',?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """, (str(ae_id),))
            audit(self.db, actor_id, None, "hubspot_default_ae_saved",
                  {"previous_ae_id": previous, "ae_id": ae_id, "revision": revision+1}, at)
