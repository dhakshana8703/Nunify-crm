"""Store and list staff assignment notifications using the existing audit log."""

import json

from account_store import active_session_user
from workflow_store import audit


ACTION = "more_accounts_requested"


class SqlAccountRequestStore:
    def __init__(self, connection):
        self.connection = connection

    def active_user(self, actor_id):
        return active_session_user(self.connection, actor_id)

    def saved_note(self, actor_id, key):
        rows = self.connection.execute("""
            SELECT details FROM audit_events WHERE action = ? AND actor_id = ? ORDER BY id DESC
        """, (ACTION, actor_id))
        for row in rows:
            details = json.loads(row["details"])
            if details["key"] == key:
                return details["note"]
        return None

    def save(self, actor_id, key, note, observed):
        audit(self.connection, actor_id, None, ACTION, {"key": key, "note": note}, observed)

    def count(self):
        return self.connection.execute("SELECT COUNT(*) FROM audit_events WHERE action = ?", (ACTION,)).fetchone()[0]

    def inbox(self):
        rows = self.connection.execute("""
            SELECT a.id, a.created_at, a.details, u.name AS sender
            FROM audit_events a JOIN users u ON u.id = a.actor_id WHERE a.action = ?
        """, (ACTION,))
        return [dict(id=row["id"], created_at=row["created_at"], sender=row["sender"],
                     note=json.loads(row["details"])["note"]) for row in rows]
