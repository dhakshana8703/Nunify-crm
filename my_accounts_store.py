"""Read saved My Accounts metrics for the authorized page's account IDs."""

import json

from workflow_store import SAVED_CVENT_EVENT, timestamp


ACCOUNT_METRICS = f"""
    WITH selected(id) AS (SELECT value FROM json_each(?)),
    event_counts AS (
        SELECT e.company_id AS account_id, COUNT(*) AS event_count
        FROM cvent_read e JOIN selected s ON s.id = e.company_id
        WHERE {SAVED_CVENT_EVENT}
        GROUP BY e.company_id
    ),
    lead_counts AS (
        SELECT p.account_id, COUNT(*) AS lead_count, SUM(p.unlocked) AS unlocked_count
        FROM people p JOIN selected s ON s.id = p.account_id
        WHERE p.deleted_at IS NULL
        GROUP BY p.account_id
    ),
    task_counts AS (
        SELECT t.account_id, COUNT(*) AS open_task_count
        FROM tasks t JOIN selected s ON s.id = t.account_id
        LEFT JOIN people p ON p.id = t.person_id AND p.account_id = t.account_id AND p.deleted_at IS NULL
        WHERE t.status IN ('open', 'snoozed') AND (t.person_id IS NULL OR p.id IS NOT NULL)
        GROUP BY t.account_id
    ),
    activity_dates AS (
        SELECT a.account_id, MAX(CASE WHEN a.direction IN ('inbound', 'outbound') THEN a.occurred_at END) AS last_touch_at
        FROM activities a JOIN selected s ON s.id = a.account_id
        WHERE a.occurred_at <= ?
        GROUP BY a.account_id
    )
    SELECT s.id, COALESCE(e.event_count, 0) AS event_count, COALESCE(p.lead_count, 0) AS lead_count,
           COALESCE(p.unlocked_count, 0) AS unlocked_count, COALESCE(t.open_task_count, 0) AS open_task_count,
           a.account_id IS NOT NULL AS has_activity, a.last_touch_at, q.score AS fit_score
    FROM selected s
    LEFT JOIN event_counts e ON e.account_id = s.id
    LEFT JOIN lead_counts p ON p.account_id = s.id
    LEFT JOIN task_counts t ON t.account_id = s.id
    LEFT JOIN activity_dates a ON a.account_id = s.id
    LEFT JOIN qualifications q ON q.account_id = s.id
"""


class SqlMyAccountMetrics:
    def __init__(self, connection):
        self.connection = connection

    def for_accounts(self, account_ids, observed):
        selected = list(dict.fromkeys(account_ids))
        if not selected:
            return {}
        output = {}
        for row in self.connection.execute(ACCOUNT_METRICS, (json.dumps(selected), timestamp(observed))):
            metrics = dict(row)
            account_id = metrics.pop("id")
            metrics["has_activity"] = bool(metrics["has_activity"])
            output[account_id] = metrics
        return output
