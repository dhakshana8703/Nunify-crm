"""SQL adapter for soft deletion and its audit events."""

from assignment_history_store import end_assignment
from workflow_store import audit, timestamp


class SqlRecordDeletion:
    def __init__(self, connection):
        self.connection = connection

    def actor(self, actor_id):
        return self.connection.execute("SELECT role, active FROM users WHERE id = ?", (actor_id,)).fetchone()

    def account(self, account_id):
        return self.connection.execute("""
            SELECT deleted_at FROM accounts a WHERE a.id = ?
            AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)
        """, (account_id,)).fetchone()

    def contact(self, account_id, person_id):
        return self.connection.execute("SELECT deleted_at FROM people WHERE id = ? AND account_id = ?",
                                       (person_id, account_id)).fetchone()

    def delete_account(self, account_id, actor_id, observed):
        at = timestamp(observed)
        self.connection.execute("UPDATE accounts SET deleted_at = ?, deleted_by = ? WHERE id = ?",
                                (at, actor_id, account_id))
        end_assignment(self.connection, account_id, at)
        audit(self.connection, actor_id, account_id, "account_deleted", {}, observed)
        return True

    def delete_contact(self, account_id, person_id, actor_id, observed):
        self.connection.execute("UPDATE people SET deleted_at = ?, deleted_by = ? WHERE id = ? AND account_id = ?",
                                (timestamp(observed), actor_id, person_id, account_id))
        audit(self.connection, actor_id, account_id, "contact_deleted", {"person_id": person_id}, observed)
        return True
