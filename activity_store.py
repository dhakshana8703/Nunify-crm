"""Persist an activity and its related work on one SQL transaction."""

from crm_core.activity import ActivityChange
from crm_core.task_fields import activity_task_kind, task_due_at
from workflow_store import pause_restricted_campaign_members, save_suppression_rule, suppression_reason, timestamp


class SqlActivityStore:
    def __init__(self, connection):
        self.connection = connection

    def previous_activity(self, actor_id, key):
        return self.connection.execute(
            "SELECT request_hash FROM activities WHERE actor_id = ? AND request_key = ?", (actor_id, key),
        ).fetchone()

    def person_for(self, account_id, person_id):
        return self.connection.execute("""
            SELECT id, name, email, status, outreach_status, do_not_contact FROM people
            WHERE id = ? AND account_id = ? AND deleted_at IS NULL
        """, (person_id, account_id)).fetchone()

    def restriction_for(self, account_id, person_id):
        return suppression_reason(self.connection, account_id, person_id)

    def save(self, change: ActivityChange):
        data = change.submission
        created_at = timestamp(change.saved_at)
        activity_id = self.connection.execute("""
            INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note,
                                   occurred_at, request_key, request_hash, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual')
        """, (change.account_id, change.person_id, data.actor_id, data.channel, data.outcome, change.direction,
              data.note, created_at, data.key, change.request_hash)).lastrowid
        if change.due_on:
            owner = self.connection.execute("SELECT timezone FROM users WHERE id = ?", (change.task_owner_id,)).fetchone()
            owner_timezone = owner["timezone"] if owner else None
            due_at = task_due_at(change.due_on, owner_timezone or data.actor_timezone)
            self.connection.execute("""
                INSERT INTO tasks(account_id, person_id, owner_id, activity_id, title, kind, note, due_on, due_at,
                                  created_at, created_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (change.account_id, change.person_id, change.task_owner_id, activity_id,
                  change.task_title, activity_task_kind(data.channel), data.note, change.due_on, due_at,
                  created_at, data.actor_id))
        if change.person_status or change.do_not_contact:
            self.connection.execute("""
                UPDATE people SET outreach_status = COALESCE(?, outreach_status), status = COALESCE(?, status),
                    do_not_contact = CASE WHEN ? = 1 THEN 1 ELSE do_not_contact END
                WHERE id = ?
            """, (change.person_status, change.person_status, int(change.do_not_contact), change.person_id))
        if change.opt_out_email:
            save_suppression_rule(self.connection, "email", change.opt_out_email, "opt_out", data.actor_id,
                                     change.saved_at, source="outreach")
        if change.do_not_contact and change.person_id is not None:
            pause_restricted_campaign_members(self.connection, change.saved_at, actor_id=data.actor_id,
                                              person_id=change.person_id)
        if change.stage:
            self.connection.execute("UPDATE account_work SET stage = ? WHERE account_id = ?",
                                    (change.stage, change.account_id))
        if change.complete_task_id is not None and not self.restriction_for(change.account_id, change.person_id):
            self.connection.execute("""
                UPDATE tasks SET status = 'done', completed_at = ?
                WHERE id = ? AND account_id = ? AND status != 'done'
                  AND (person_id IS NULL OR person_id = ?)
                  AND (campaign_member_id IS NULL OR EXISTS (
                      SELECT 1 FROM campaign_members m WHERE m.id = tasks.campaign_member_id AND m.status = 'active'
                  ))
            """, (created_at, change.complete_task_id, change.account_id, change.person_id))
