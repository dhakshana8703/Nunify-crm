"""SQL adapter for the follow-up, contact and work-queue ports."""

import json
import sqlite3

from crm_core.contacts import DUPLICATE_CONTACT_MESSAGE, ContactConflict
from legacy_contact_store import evidence_for_account
from workflow_store import (
    active_coverage, audit, pause_restricted_campaign_members, save_suppression_rule, suppression_reason, timestamp,
)


class SqlWorkStore:
    def __init__(self, connection):
        self.connection = connection
        self._columns_cache = {}

    def _table_columns(self, name):
        cols = self._columns_cache.get(name)
        if cols is None:
            cols = frozenset(row[1] for row in self.connection.execute(f"PRAGMA table_info({name})"))
            self._columns_cache[name] = cols
        return cols

    def previous_task(self, actor_id, key):
        return self.connection.execute("""
            SELECT person_id, request_hash FROM tasks WHERE created_by = ? AND request_key = ?
        """, (actor_id, key)).fetchone()

    def person_for(self, account_id, person_id):
        return self.connection.execute(
            "SELECT * FROM people WHERE account_id = ? AND id = ? AND deleted_at IS NULL", (account_id, person_id),
        ).fetchone()

    def contact_identity_candidates(self, account_id, *, exclude_person_id=None):
        # Archived contacts reserve their identity through the same unique indexes.
        return self.connection.execute("""
            SELECT email, linkedin_url FROM people
            WHERE account_id = :account_id AND (email != '' OR linkedin_url != '')
              AND (:exclude_person_id IS NULL OR id != :exclude_person_id)
        """, {"account_id": account_id, "exclude_person_id": exclude_person_id}).fetchall()

    def restriction_for(self, account_id, person_id=None, *, candidate_email=None):
        return suppression_reason(self.connection, account_id, person_id, candidate_email=candidate_email)

    def save_task(self, task, occurred_at):
        task_id = self.connection.execute("""
            INSERT INTO tasks(account_id, person_id, owner_id, title, kind, note, due_on, due_at,
                              created_at, created_by, request_key, request_hash)
            VALUES (:account_id, :person_id, :owner_id, :title, :kind, :note, :due_on, :due_at,
                    :created_at, :actor_id, :key, :request_hash)
        """, dict(task, created_at=timestamp(occurred_at))).lastrowid
        audit(self.connection, task["actor_id"], task["account_id"], "task_created", {
            "task_id": task_id, "person_id": task["person_id"], "owner_id": task["owner_id"], "due_on": task["due_on"],
        }, occurred_at)

    def task(self, task_id):
        return self.connection.execute("""
            SELECT t.*, m.status AS campaign_member_status FROM tasks t
            LEFT JOIN people p ON p.id = t.person_id
            LEFT JOIN campaign_members m ON m.id = t.campaign_member_id
            WHERE t.id = ? AND p.deleted_at IS NULL
        """, (task_id,)).fetchone()

    def complete_task(self, task_id, occurred_at):
        self.connection.execute("""
            UPDATE tasks SET status = 'done', completed_at = ? WHERE id = ? AND status != 'done'
        """, (timestamp(occurred_at), task_id))

    def snooze_task(self, task_id, due_on, due_at):
        self.connection.execute("""
            UPDATE tasks SET status = 'snoozed', due_on = ?, due_at = ? WHERE id = ? AND status != 'done'
        """, (due_on, due_at, task_id))

    def task_assignee(self, user_id):
        return self.connection.execute("""
            SELECT id, name, role, active, timezone FROM users WHERE id = ? AND role = 'sdr' AND active = 1
        """, (user_id,)).fetchone()

    def reassign_task(self, task, owner_id, actor_id, occurred_at):
        previous_owner_id = task["owner_id"]
        self.connection.execute("UPDATE tasks SET owner_id = ? WHERE id = ?", (owner_id, task["id"]))
        audit(self.connection, actor_id, task["account_id"], "task_reassigned", {
            "task_id": task["id"], "previous_owner_id": previous_owner_id, "owner_id": owner_id,
        }, occurred_at)

    def activity(self, activity_id):
        return self.connection.execute("""
            SELECT a.* FROM activities a LEFT JOIN people p ON p.id = a.person_id
            WHERE a.id = ? AND p.deleted_at IS NULL
        """, (activity_id,)).fetchone()

    def acknowledge_reply(self, activity_id, actor_id, occurred_at):
        self.connection.execute("""
            UPDATE activities SET acknowledged_at = ?, acknowledged_by = ?
            WHERE id = ? AND acknowledged_at IS NULL
        """, (timestamp(occurred_at), actor_id, activity_id))

    def _contact_write(self, sql, params):
        try:
            return self.connection.execute(sql, params)
        except sqlite3.IntegrityError as error:
            if getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise ContactConflict(DUPLICATE_CONTACT_MESSAGE) from error
            raise

    def add_contact(self, account_id, fields, actor_id, occurred_at):
        person_id = self._contact_write("""
            INSERT INTO people(account_id, name, title, email, phone, linkedin_url, persona)
            VALUES (:account_id, :name, :title, :email, :phone, :linkedin_url, :persona)
        """, dict(fields, account_id=account_id)).lastrowid
        audit(self.connection, actor_id, account_id, "contact_add", {"person_id": person_id}, occurred_at)
        return person_id

    def edit_contact(self, account_id, person_id, fields, changed, actor_id, occurred_at):
        self._contact_write("""
            UPDATE people SET name = :name, title = :title, email = :email, phone = :phone,
                              linkedin_url = :linkedin_url, persona = :persona, details_revision = details_revision + 1
            WHERE account_id = :account_id AND id = :person_id
        """, dict(fields, account_id=account_id, person_id=person_id))
        audit(self.connection, actor_id, account_id, "contact_edit", {"person_id": person_id, "fields": changed}, occurred_at)

    def save_status(self, account_id, contact, status, blocked, actor_id, occurred_at):
        person_id = contact["id"]
        previous = contact["outreach_status"]
        outreach_status = previous if status == "do_not_contact" else status
        self.connection.execute("""
            UPDATE people SET outreach_status = ?, status = ?, do_not_contact = ?, details_revision = details_revision + 1
            WHERE account_id = ? AND id = ?
        """, (outreach_status, status, int(blocked), account_id, person_id))
        if blocked and contact["email"]:
            reason = "bounced" if status == "bounced" else "opt_out"
            note = "Marked do not contact" if status == "do_not_contact" else ""
            save_suppression_rule(self.connection, "email", contact["email"], reason, actor_id, occurred_at,
                                  source="outreach", reason_note=note)
        if blocked:
            pause_restricted_campaign_members(self.connection, occurred_at, actor_id=actor_id, person_id=person_id)
        details = {"person_id": person_id, "previous_status": previous, "status": outreach_status}
        if status == "do_not_contact":
            details["operation"] = "do_not_contact"
        audit(self.connection, actor_id, account_id, "contact_status", details, occurred_at)

    def due_tasks(self, account_id, cutoff):
        return self.connection.execute("""
            SELECT t.*, p.name AS contact_name, m.status AS campaign_member_status FROM tasks t
            LEFT JOIN people p ON p.id = t.person_id AND p.account_id = t.account_id AND p.deleted_at IS NULL
            LEFT JOIN campaign_members m ON m.id = t.campaign_member_id
            WHERE t.account_id = ? AND t.status IN ('open', 'snoozed') AND t.due_on <= ?
        """, (account_id, cutoff.isoformat())).fetchall()

    def open_tasks(self, owner_id):
        owner_filter = " AND t.owner_id = ?" if owner_id is not None else ""
        parameters = (owner_id,) if owner_id is not None else ()
        return self.connection.execute(f"""
            SELECT t.id, t.account_id, t.person_id, t.owner_id, t.activity_id, t.title, t.kind, t.note, t.due_on, t.status,
                   u.name AS owner_name, m.status AS campaign_member_status
            FROM tasks t JOIN users u ON u.id = t.owner_id
            LEFT JOIN campaign_members m ON m.id = t.campaign_member_id
            WHERE u.role = 'sdr' AND t.status IN ('open', 'snoozed'){owner_filter}
            ORDER BY t.due_on, t.id
        """, parameters).fetchall()

    def sdr_queue_options(self):
        return self.connection.execute("""
            SELECT id, name, active FROM users WHERE role = 'sdr' ORDER BY name COLLATE NOCASE, id
        """).fetchall()

    def coverage_for(self, account, current_time):
        return active_coverage(self.connection, account, current_time)

    def pending_replies(self, account_id, outcomes, *, contact_status=None, observed_through=None):
        values = {f"outcome_{index}": outcome for index, outcome in enumerate(sorted(outcomes))}
        if not values:
            return []
        placeholders = ", ".join(f":{key}" for key in values)
        observed_at = timestamp(observed_through) if observed_through is not None else None
        return self.connection.execute(f"""
            SELECT a.id, a.person_id, a.outcome, p.name FROM activities a
            LEFT JOIN people p ON p.id = a.person_id AND p.account_id = a.account_id
            WHERE a.account_id = :account_id AND a.direction = 'inbound' AND a.acknowledged_at IS NULL
              AND a.outcome IN ({placeholders})
              AND (:contact_status IS NULL OR a.person_id IS NULL
                   OR (p.deleted_at IS NULL AND p.outreach_status = :contact_status))
              AND (:observed_at IS NULL OR a.occurred_at <= :observed_at)
              AND NOT EXISTS (
                  SELECT 1 FROM activities response
                  WHERE response.account_id = a.account_id AND response.person_id = a.person_id
                    AND response.direction = 'outbound'
                    AND (response.occurred_at, response.id) > (a.occurred_at, a.id)
                    AND (:observed_at IS NULL OR response.occurred_at <= :observed_at)
              )
        """, dict(values, account_id=account_id, contact_status=contact_status, observed_at=observed_at)).fetchall()

    def activity_since(self, account_id, since, *, observed_through=None):
        since_at = since if isinstance(since, str) else timestamp(since)
        observed_at = timestamp(observed_through) if observed_through is not None else None
        return self.connection.execute("""
            SELECT 1 FROM activities WHERE account_id = :account_id AND occurred_at >= :since_at
              AND (:observed_at IS NULL OR occurred_at <= :observed_at) LIMIT 1
        """, {"account_id": account_id, "since_at": since_at, "observed_at": observed_at}).fetchone() is not None

    def people_on_account(self, account_id):
        return self.connection.execute("""
            SELECT * FROM people WHERE account_id = ? AND deleted_at IS NULL ORDER BY name COLLATE NOCASE
        """,
                                       (account_id,)).fetchall()

    def people_on_accounts(self, account_ids):
        return self.connection.execute("""
            SELECT id, account_id, name, title, email, persona, outreach_status, origin, email_verified,
                   unlocked, linkedin_url FROM people
            WHERE deleted_at IS NULL AND account_id IN (SELECT value FROM json_each(?))
        """, (json.dumps(list(account_ids)),)).fetchall()

    def manual_disqualification_reason(self, account_id):
        if "disqualification_reason" in self._table_columns("account_work"):
            work = self.connection.execute(
                "SELECT stage, disqualification_reason FROM account_work WHERE account_id = ?",
                (account_id,),
            ).fetchone()
            if work is not None and work["stage"] == "disqualified" and work["disqualification_reason"]:
                return work["disqualification_reason"]
        event = self.connection.execute("""
            SELECT details FROM audit_events WHERE account_id = ? AND action = 'account_stage_changed'
            ORDER BY id DESC LIMIT 1
        """, (account_id,)).fetchone()
        if event is None:
            return None
        details = json.loads(event["details"])
        return details.get("reason") if details.get("stage") == "disqualified" else None

    def save_account_stage(self, account, actor_id, stage, reason, occurred_at):
        stored_reason = reason if stage == "disqualified" else None
        if "disqualification_reason" in self._table_columns("account_work"):
            self.connection.execute("""
                UPDATE account_work
                SET stage = ?, disqualification_reason = ?, revision = revision + 1
                WHERE account_id = ?
            """, (stage, stored_reason, account["id"]))
        else:
            self.connection.execute("""
                UPDATE account_work SET stage = ?, revision = revision + 1 WHERE account_id = ?
            """, (stage, account["id"]))
        audit(self.connection, actor_id, account["id"], "account_stage_changed", {
            "previous_stage": account["stage"], "stage": stage, "reason": reason,
        }, occurred_at)

    def account_timeline(self, account_id):
        return self.connection.execute("""
            SELECT a.*, u.name AS actor_name, p.name AS contact_name
            FROM activities a JOIN users u ON u.id = a.actor_id LEFT JOIN people p ON p.id = a.person_id
            WHERE a.account_id = ? ORDER BY a.occurred_at DESC, a.id DESC
        """, (account_id,)).fetchall()

    def contact_timeline(self, account_id, person_id):
        return self.connection.execute("""
            SELECT a.*, u.name AS actor_name FROM activities a JOIN users u ON u.id = a.actor_id
            WHERE a.account_id = ? AND a.person_id = ?
            ORDER BY a.occurred_at DESC, a.id DESC
        """, (account_id, person_id)).fetchall()

    def account_tasks(self, account_id):
        return self.connection.execute("""
            SELECT t.*, u.name AS owner_name, p.name AS contact_name
            FROM tasks t JOIN users u ON u.id = t.owner_id
            LEFT JOIN people p ON p.id = t.person_id
            LEFT JOIN campaign_members m ON m.id = t.campaign_member_id
            WHERE t.account_id = ? AND (p.deleted_at IS NULL OR t.status = 'done')
              AND (t.campaign_member_id IS NULL OR m.status = 'active' OR t.status = 'done')
            ORDER BY t.due_on, t.id
        """, (account_id,)).fetchall()

    def contact_tasks(self, account_id, person_id):
        return self.connection.execute("""
            SELECT t.*, u.name AS owner_name FROM tasks t JOIN users u ON u.id = t.owner_id
            LEFT JOIN campaign_members m ON m.id = t.campaign_member_id
            WHERE t.account_id = ? AND t.person_id = ? AND t.status IN ('open', 'snoozed')
              AND (t.campaign_member_id IS NULL OR m.status = 'active')
            ORDER BY t.due_on, t.id
        """, (account_id, person_id)).fetchall()

    def active_ae_exists(self):
        return self.connection.execute("SELECT 1 FROM users WHERE role = 'ae' AND active = 1 LIMIT 1").fetchone() is not None

    def contact_evidence(self, account_id, person_id):
        return [item for item in evidence_for_account(self.connection, account_id) if item["person_id"] == person_id]

    def qualification_scores(self):
        return dict(self.connection.execute("SELECT account_id, score FROM qualifications").fetchall())

    def count_outbound_touches(self, user_id, start, observed):
        return self.connection.execute("""
            SELECT COUNT(*) FROM activities
            WHERE actor_id = ? AND direction = 'outbound' AND occurred_at BETWEEN ? AND ?
        """, (user_id, timestamp(start), timestamp(observed))).fetchone()[0]

    def count_inbound_replies(self, user_id, start, observed, outcomes):
        placeholders = ", ".join("?" for _ in outcomes)
        return self.connection.execute(f"""
            SELECT COUNT(*) FROM activities a
            LEFT JOIN account_work w ON w.account_id = a.account_id
            WHERE a.direction = 'inbound' AND a.outcome IN ({placeholders})
              AND a.occurred_at BETWEEN ? AND ?
              AND ((a.source = 'manual' AND a.actor_id = ?) OR (a.source = 'webhook' AND w.owner_id = ?))
        """, (*outcomes, timestamp(start), timestamp(observed), user_id, user_id)).fetchone()[0]

    def count_requested_handoffs(self, user_id, start, observed):
        return self.connection.execute("""
            SELECT COUNT(*) FROM handoffs
            WHERE requested_by = ? AND created_at BETWEEN ? AND ?
        """, (user_id, timestamp(start), timestamp(observed))).fetchone()[0]
