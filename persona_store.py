"""Additive R1-12 named persona persistence (SQLite and PostgreSQL portable)."""

import json

from crm_core.personas import SEEDED_PERSONAS, validate_persona


PERSONAS_SCHEMA = """
CREATE TABLE IF NOT EXISTS personas (
    id INTEGER PRIMARY KEY,
    org_type TEXT NOT NULL,
    tier TEXT NOT NULL CHECK (tier IN ('P1', 'P2')),
    name TEXT NOT NULL,
    title_keywords_json TEXT NOT NULL,
    seniorities_json TEXT NOT NULL DEFAULT '[]',
    departments_json TEXT NOT NULL DEFAULT '[]',
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    UNIQUE (org_type, tier, name)
);
"""


def initialize_personas(connection):
    from workflow_store import transaction

    with transaction(connection):
        _initialize_personas(connection)


def _initialize_personas(connection):
    connection.execute(PERSONAS_SCHEMA)
    people_cols = {row[1] for row in connection.execute("PRAGMA table_info(people)")}
    if people_cols and "persona_id" not in people_cols:
        connection.execute("ALTER TABLE people ADD COLUMN persona_id INTEGER REFERENCES personas(id)")
    existing = connection.execute("SELECT COUNT(*) FROM personas").fetchone()[0]
    if not existing:
        for item in SEEDED_PERSONAS:
            connection.execute(
                """INSERT OR IGNORE INTO personas
                   (org_type, tier, name, title_keywords_json, seniorities_json, departments_json, active)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    item["org_type"], item["tier"], item["name"],
                    json.dumps(list(item["title_keywords"])),
                    json.dumps(list(item["seniorities"])),
                    json.dumps(list(item["departments"])),
                    1 if item["active"] else 0,
                ),
            )
    else:
        # Preserve customized personas; only add Exhibitor Sales Manager to the exact prior Organizer P2 seed.
        org_p2 = connection.execute(
            "SELECT id, title_keywords_json FROM personas WHERE org_type = 'Organizer' AND tier = 'P2' AND name = 'Organizer Show Operations'"
        ).fetchone()
        if org_p2 is not None:
            prior_titles = json.loads(org_p2["title_keywords_json"] or "[]")
            if prior_titles == ["Conference Producer", "Registration Lead", "Operations Manager"]:
                connection.execute(
                    "UPDATE personas SET title_keywords_json = ? WHERE id = ?",
                    (json.dumps([*prior_titles, "Exhibitor Sales Manager"]), org_p2["id"]),
                )
    # Map obvious legacy people.persona tags ('P1'/'P2') only when exactly one active persona matches.
    if people_cols:
        rows = connection.execute("""
            SELECT p.id, p.persona, a.organization_type
            FROM people p JOIN accounts a ON a.id = p.account_id
            WHERE p.persona_id IS NULL AND UPPER(COALESCE(p.persona, '')) IN ('P1', 'P2')
        """).fetchall()
        if rows:
            grouped = {}
            for r in connection.execute("SELECT id, org_type, tier FROM personas WHERE active = 1 ORDER BY id"):
                grouped.setdefault((r["org_type"].casefold(), r["tier"]), []).append(r["id"])
            for row in rows:
                org_key = (row["organization_type"] or "").strip().casefold()
                if org_key in {"", "unknown"}:
                    org_key = "corporate"
                matches = (
                    grouped.get((org_key, row["persona"].upper()))
                    or grouped.get(("corporate", row["persona"].upper()))
                    or []
                )
                if len(matches) == 1:
                    connection.execute("UPDATE people SET persona_id = ? WHERE id = ?", (matches[0], row["id"]))


def _row_to_persona(row):
    return {
        "id": row["id"],
        "org_type": row["org_type"],
        "tier": row["tier"],
        "name": row["name"],
        "title_keywords": json.loads(row["title_keywords_json"] or "[]"),
        "seniorities": json.loads(row["seniorities_json"] or "[]"),
        "departments": json.loads(row["departments_json"] or "[]"),
        "active": bool(row["active"]),
    }


class SqlPersonaStore:
    def __init__(self, connection):
        self.connection = connection

    def list_personas(self, *, active_only=False):
        where = "WHERE active = 1" if active_only else ""
        rows = self.connection.execute(
            f"SELECT * FROM personas {where} ORDER BY org_type, tier, id",
        ).fetchall()
        return [_row_to_persona(row) for row in rows]

    def get(self, persona_id):
        row = self.connection.execute("SELECT * FROM personas WHERE id = ?", (persona_id,)).fetchone()
        return _row_to_persona(row) if row is not None else None

    def create(self, **raw):
        clean = validate_persona(**raw)
        cur = self.connection.execute(
            """INSERT INTO personas
               (org_type, tier, name, title_keywords_json, seniorities_json, departments_json, active)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                clean["org_type"], clean["tier"], clean["name"],
                json.dumps(clean["title_keywords"]),
                json.dumps(clean["seniorities"]),
                json.dumps(clean["departments"]),
                1 if clean["active"] else 0,
            ),
        )
        return cur.lastrowid

    def update(self, persona_id, **raw):
        if self.get(persona_id) is None:
            raise LookupError("Persona not found.")
        clean = validate_persona(**raw)
        self.connection.execute(
            """UPDATE personas
               SET org_type = ?, tier = ?, name = ?, title_keywords_json = ?,
                   seniorities_json = ?, departments_json = ?, active = ?
               WHERE id = ?""",
            (
                clean["org_type"], clean["tier"], clean["name"],
                json.dumps(clean["title_keywords"]),
                json.dumps(clean["seniorities"]),
                json.dumps(clean["departments"]),
                1 if clean["active"] else 0,
                persona_id,
            ),
        )

    def set_active(self, persona_id, active):
        cur = self.connection.execute(
            "UPDATE personas SET active = ? WHERE id = ?",
            (1 if active else 0, persona_id),
        )
        if cur.rowcount != 1:
            raise LookupError("Persona not found.")
