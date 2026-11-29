"""SQL account export and manager membership adapter."""

from account_store import active_session_user
from workflow_store import audit, transaction


ACTIVE_SDR_TEAM = """
    SELECT t.sdr_id FROM manager_team_members t JOIN users u ON u.id = t.sdr_id
    WHERE t.manager_id = ? AND u.role = 'sdr' AND u.active = 1
"""


def initialize(connection):
    with transaction(connection):
        connection.execute("""
            CREATE TABLE IF NOT EXISTS manager_team_members (
                manager_id INTEGER NOT NULL REFERENCES users(id),
                sdr_id INTEGER NOT NULL REFERENCES users(id),
                PRIMARY KEY (manager_id, sdr_id),
                CHECK (manager_id <> sdr_id)
            )
        """)


class SqlAccountExportStore:
    def __init__(self, connection):
        self.connection = connection

    def active_user(self, user_id):
        return active_session_user(self.connection, user_id)

    def eligible_users(self):
        managers, sdrs = [], []
        for row in self.connection.execute("""
            SELECT id, name, role FROM users WHERE active = 1 AND role IN ('manager', 'sdr')
            ORDER BY LOWER(name), id
        """):
            (managers if row["role"] == "manager" else sdrs).append(dict(row))
        return managers, sdrs

    def membership_ids(self, manager_id):
        return [row["sdr_id"] for row in self.connection.execute("""
            SELECT sdr_id FROM manager_team_members WHERE manager_id = ? ORDER BY sdr_id
        """, (manager_id,))]

    def replace_memberships(self, manager_id, sdr_ids):
        self.connection.execute("DELETE FROM manager_team_members WHERE manager_id = ?", (manager_id,))
        self.connection.executemany(
            "INSERT INTO manager_team_members(manager_id, sdr_id) VALUES (?, ?)",
            ((manager_id, sdr_id) for sdr_id in sdr_ids),
        )

    def audit(self, actor_id, action, details, observed):
        audit(self.connection, actor_id, None, action, details, observed)

    def export_rows(self, manager_id):
        query = """
            SELECT a.id, a.name, a.root_domain, a.organization_type, a.platform, a.next_event_date,
                   COALESCE(w.stage, 'discovered') AS stage, w.owner_id, q.score
            FROM accounts a
            LEFT JOIN account_work w ON w.account_id = a.id
            LEFT JOIN qualifications q ON q.account_id = a.id
            WHERE a.deleted_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM account_merges m WHERE m.from_id = a.id)
        """
        parameters = ()
        if manager_id is not None:
            query += f" AND w.owner_id IN ({ACTIVE_SDR_TEAM})"
            parameters = (manager_id,)
        return [dict(row) for row in self.connection.execute(query + " ORDER BY LOWER(a.name), a.id", parameters)]
