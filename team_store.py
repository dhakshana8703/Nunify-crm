"""Persist Team role revisions and their audit records."""

from workflow_store import audit, transaction


def initialize(connection):
    with transaction(connection):
        columns = {row[1] for row in connection.execute("PRAGMA table_info(users)")}
        if "role_revision" not in columns:
            connection.execute("""
                ALTER TABLE users ADD COLUMN role_revision INTEGER NOT NULL DEFAULT 0 CHECK (role_revision >= 0)
            """)


class SqlTeamRoles:
    def __init__(self, connection):
        self.connection = connection

    def users(self):
        return self.connection.execute("""
            SELECT id, name, email, role, active, role_revision, daily_unlock_quota
            FROM users ORDER BY LOWER(name), id
        """).fetchall()

    def user(self, user_id):
        return self.connection.execute("""
            SELECT id, role, active, role_revision FROM users WHERE id = ?
        """, (user_id,)).fetchone()

    def has_other_active_admin(self, user_id):
        return self.connection.execute("""
            SELECT 1 FROM users WHERE role = 'admin' AND active = 1 AND id <> ? LIMIT 1
        """, (user_id,)).fetchone() is not None

    def save_role(self, user, role, actor_id, observed):
        self.connection.execute("""
            UPDATE users SET role = ?, role_revision = role_revision + 1 WHERE id = ?
        """, (role, user["id"]))
        audit(self.connection, actor_id, None, "user_role_changed", {
            "user_id": user["id"], "before": {"role": user["role"]}, "after": {"role": role},
        }, observed)
