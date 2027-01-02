"""Read-only SQL projections for the R5-05 Admin Overview dashboard."""

from collections import defaultdict
from decimal import Decimal

from credit_reporting_store import credit_sum_function
from crm_store import table_exists
from crm_core.reporting import (
    FUNNEL_STAGES,
    aggregate_deal_values,
    credits_per_positive,
    safe_ratio,
    summarize_funnel_row,
)
from workflow_store import audit


def _date_clause(column_expr, start_date=None, end_date=None):
    clauses, params = [], []
    if start_date is not None:
        clauses.append(f"{column_expr} >= ?")
        params.append(start_date.isoformat())
    if end_date is not None:
        clauses.append(f"{column_expr} <= ?")
        params.append(end_date.isoformat())
    return (" AND " + " AND ".join(clauses)) if clauses else "", params


class SqlReportingStore:
    def __init__(self, connection):
        self.connection = connection

    def credit_summary(self, *, start_date=None, end_date=None):
        credit_sum = credit_sum_function(self.connection)
        clause, params = _date_clause("on_day", start_date, end_date)
        row = self.connection.execute(f"""
            SELECT COALESCE({credit_sum}(CASE WHEN source NOT IN ('offline', 'adjustment') THEN credits END), '0') AS attributed,
                   COALESCE({credit_sum}(CASE WHEN source = 'adjustment' THEN credits END), '0') AS adjustments,
                   COALESCE({credit_sum}(CASE WHEN source <> 'offline' THEN credits END), '0') AS total
            FROM credit_ledger
            WHERE 1 = 1{clause}
        """, params).fetchone()
        return {
            "attributed_total": Decimal(str(row["attributed"])),
            "adjustment_total": Decimal(str(row["adjustments"])),
            "grand_total": Decimal(str(row["total"])),
        }

    def source_overlap_rows(self, *, start_date=None, end_date=None):
        credit_sum = credit_sum_function(self.connection)
        l_clause, l_params = _date_clause("l.on_day", start_date, end_date)
        h_clause, h_params = _date_clause("SUBSTR(h.created_at, 1, 10)", start_date, end_date)
        rows = self.connection.execute(f"""
            WITH live_accounts AS (
                SELECT a.id FROM accounts a
                WHERE a.deleted_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM account_merges am WHERE am.from_id = a.id)
            ),
            evidence AS (
                SELECT r.source AS source_name, r.account_id
                FROM source_records r
                JOIN live_accounts la ON la.id = r.account_id
                UNION
                SELECT e.source_slug AS source_name, e.account_id
                FROM imported_source_evidence e
                JOIN live_accounts la ON la.id = e.account_id
            ),
            spend AS (
                SELECT e.source_name, COALESCE({credit_sum}(l.credits), '0') AS credits
                FROM evidence e
                JOIN credit_ledger l ON l.account_id = e.account_id
                  AND l.source NOT IN ('offline', 'adjustment'){l_clause}
                GROUP BY e.source_name
            )
            SELECT e.source_name,
                   COUNT(*) AS accounts,
                   COUNT(CASE WHEN EXISTS (
                       SELECT 1 FROM handoffs h
                       JOIN people p ON p.id = h.person_id
                       WHERE h.account_id = e.account_id AND p.deleted_at IS NULL{h_clause}
                   ) THEN 1 END) AS positives,
                   COALESCE(s.credits, '0') AS credits
            FROM evidence e
            LEFT JOIN spend s ON s.source_name = e.source_name
            GROUP BY e.source_name, s.credits
            ORDER BY e.source_name
        """, (*l_params, *h_params)).fetchall()
        result = []
        for row in rows:
            credits = Decimal(str(row["credits"]))
            positives = int(row["positives"])
            result.append({
                "source_name": row["source_name"],
                "accounts": int(row["accounts"]),
                "positives": positives,
                "credits": credits,
                "credits_per_positive": credits_per_positive(credits, positives),
            })
        return result

    def deal_currency_rows(self, *, start_date=None, end_date=None):
        h_clause, h_params = _date_clause("SUBSTR(h.created_at, 1, 10)", start_date, end_date)
        rows = self.connection.execute(f"""
            SELECT o.outcome, o.amount, o.currency
            FROM handoff_deal_outcomes o
            JOIN handoffs h ON h.id = o.handoff_id
            JOIN accounts a ON a.id = h.account_id
            JOIN people p ON p.id = h.person_id
            WHERE a.deleted_at IS NULL AND p.deleted_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM account_merges am WHERE am.from_id = a.id){h_clause}
        """, h_params).fetchall()
        return aggregate_deal_values(rows)

    def _account_labels_by_breakdown(self, breakdown):
        """Map live account_id -> set of breakdown labels (source/play can overlap)."""
        labels = defaultdict(set)
        live_rows = self.connection.execute("""
            SELECT a.id, a.organization_type, a.platform, a.region,
                   COALESCE(u.name, 'Unassigned') AS rep_name
            FROM accounts a
            LEFT JOIN account_work w ON w.account_id = a.id
            LEFT JOIN users u ON u.id = w.owner_id
            WHERE a.deleted_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM account_merges am WHERE am.from_id = a.id)
        """).fetchall()
        live_ids = {int(row["id"]) for row in live_rows}
        if breakdown == "source":
            src_rows = self.connection.execute("""
                SELECT r.account_id, r.source AS label
                FROM source_records r
                WHERE r.account_id IS NOT NULL
                UNION
                SELECT e.account_id, e.source_slug AS label
                FROM imported_source_evidence e
            """).fetchall()
            for row in src_rows:
                aid = int(row["account_id"])
                if aid in live_ids:
                    labels[aid].add((row["label"] or "Unknown").strip() or "Unknown")
            for aid in live_ids:
                if aid not in labels:
                    labels[aid].add("No source")
        elif breakdown == "play":
            play_rows = self.connection.execute("""
                SELECT DISTINCT p.account_id, v.name AS label
                FROM campaign_members m
                JOIN campaigns c ON c.id = m.campaign_id
                JOIN sales_views v ON v.id = c.view_id AND v.is_play = 1
                JOIN people p ON p.id = m.person_id
                WHERE p.deleted_at IS NULL
            """).fetchall()
            for row in play_rows:
                aid = int(row["account_id"])
                if aid in live_ids:
                    labels[aid].add((row["label"] or "Unknown").strip() or "Unknown")
            for aid in live_ids:
                if aid not in labels:
                    labels[aid].add("No play")
        else:
            for row in live_rows:
                aid = int(row["id"])
                if breakdown == "organization_type":
                    labels[aid].add((row["organization_type"] or "").strip() or "Unknown")
                elif breakdown == "platform":
                    labels[aid].add((row["platform"] or "").strip() or "unknown")
                elif breakdown == "region":
                    labels[aid].add((row["region"] or "").strip() or "Unknown")
                elif breakdown == "rep":
                    labels[aid].add((row["rep_name"] or "").strip() or "Unassigned")
        return labels

    def funnel_rows(self, breakdown="source", *, start_date=None, end_date=None):
        """Return 9-stage current-stage funnel rows grouped by the chosen breakdown."""
        credit_sum = credit_sum_function(self.connection)
        labels_by_account = self._account_labels_by_breakdown(breakdown)
        stage_rows = self.connection.execute("""
            SELECT a.id, COALESCE(w.stage, 'discovered') AS stage
            FROM accounts a
            LEFT JOIN account_work w ON w.account_id = a.id
            WHERE a.deleted_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM account_merges am WHERE am.from_id = a.id)
        """).fetchall()
        l_clause, l_params = _date_clause("on_day", start_date, end_date)
        credits_by_acct = {
            int(r["account_id"]): Decimal(str(r["credits"]))
            for r in self.connection.execute(f"""
                SELECT account_id, COALESCE({credit_sum}(credits), '0') AS credits
                FROM credit_ledger
                WHERE account_id IS NOT NULL AND source NOT IN ('offline', 'adjustment'){l_clause}
                GROUP BY account_id
            """, l_params).fetchall()
        }
        h_clause, h_params = _date_clause("SUBSTR(h.created_at, 1, 10)", start_date, end_date)
        positives_by_acct = {
            int(r["account_id"]): int(r["cnt"])
            for r in self.connection.execute(f"""
                SELECT h.account_id, COUNT(DISTINCT h.id) AS cnt
                FROM handoffs h
                JOIN people p ON p.id = h.person_id
                WHERE p.deleted_at IS NULL{h_clause}
                GROUP BY h.account_id
            """, h_params).fetchall()
        }
        a_clause, a_params = _date_clause("SUBSTR(act.occurred_at, 1, 10)", start_date, end_date)
        touched_by_acct = {
            int(r["account_id"]): int(r["cnt"])
            for r in self.connection.execute(f"""
                SELECT act.account_id, COUNT(DISTINCT act.person_id) AS cnt
                FROM activities act
                JOIN people p ON p.id = act.person_id
                WHERE act.person_id IS NOT NULL AND p.deleted_at IS NULL
                  AND act.channel IN ('call', 'email', 'linkedin'){a_clause}
                GROUP BY act.account_id
            """, a_params).fetchall()
        }
        deals_by_acct = defaultdict(list)
        for row in self.connection.execute(f"""
            SELECT h.account_id, o.outcome, o.amount, o.currency
            FROM handoff_deal_outcomes o
            JOIN handoffs h ON h.id = o.handoff_id
            JOIN people p ON p.id = h.person_id
            WHERE p.deleted_at IS NULL{h_clause}
        """, h_params).fetchall():
            deals_by_acct[int(row["account_id"])].append(row)

        buckets = defaultdict(lambda: {
            "stages": {s: 0 for s in FUNNEL_STAGES},
            "credits": Decimal("0"),
            "positives": 0,
            "touched": 0,
            "deals": [],
        })
        for row in stage_rows:
            aid = int(row["id"])
            stage = row["stage"]
            for label in labels_by_account.get(aid, ()):
                bucket = buckets[label]
                if stage in bucket["stages"]:
                    bucket["stages"][stage] += 1
                bucket["credits"] += credits_by_acct.get(aid, Decimal("0"))
                bucket["positives"] += positives_by_acct.get(aid, 0)
                bucket["touched"] += touched_by_acct.get(aid, 0)
                bucket["deals"].extend(deals_by_acct.get(aid, ()))

        return [
            summarize_funnel_row(
                label,
                bucket["stages"],
                credits=bucket["credits"],
                positives=bucket["positives"],
                contacts_touched=bucket["touched"],
                deal_rows=bucket["deals"],
            )
            for label, bucket in sorted(buckets.items(), key=lambda item: item[0].casefold())
        ]

    def rep_summary_rows(self, windows, *, start_date=None, end_date=None):
        """Return rep table using current account owner attribution and rolling 7d/30d touch windows."""
        credit_sum = credit_sum_function(self.connection)
        w7_start, w7_end = windows["last_7_days"]
        w30_start, w30_end = windows["last_30_days"]
        l_clause, l_params = _date_clause("on_day", start_date, end_date)
        h_clause, h_params = _date_clause("SUBSTR(h.created_at, 1, 10)", start_date, end_date)
        a_clause, a_params = _date_clause("SUBSTR(act.occurred_at, 1, 10)", start_date, end_date)

        reps = self.connection.execute("""
            SELECT id, name FROM users
            WHERE active = 1 AND role IN ('sdr', 'manager')
            ORDER BY name, id
        """).fetchall()
        owned = {
            int(r["owner_id"]): int(r["cnt"])
            for r in self.connection.execute("""
                SELECT w.owner_id, COUNT(*) AS cnt
                FROM account_work w
                JOIN accounts a ON a.id = w.account_id
                WHERE w.owner_id IS NOT NULL AND a.deleted_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM account_merges am WHERE am.from_id = a.id)
                GROUP BY w.owner_id
            """).fetchall()
        }
        touches_7 = {
            int(r["owner_id"]): int(r["cnt"])
            for r in self.connection.execute("""
                SELECT w.owner_id, COUNT(*) AS cnt
                FROM activities act
                JOIN account_work w ON w.account_id = act.account_id
                JOIN accounts a ON a.id = act.account_id
                WHERE w.owner_id IS NOT NULL AND a.deleted_at IS NULL
                  AND act.channel IN ('call', 'email', 'linkedin')
                  AND act.direction = 'outbound'
                  AND SUBSTR(act.occurred_at, 1, 10) >= ?
                  AND SUBSTR(act.occurred_at, 1, 10) <= ?
                GROUP BY w.owner_id
            """, (w7_start.isoformat(), w7_end.isoformat())).fetchall()
        }
        touches_30 = {
            int(r["owner_id"]): int(r["cnt"])
            for r in self.connection.execute("""
                SELECT w.owner_id, COUNT(*) AS cnt
                FROM activities act
                JOIN account_work w ON w.account_id = act.account_id
                JOIN accounts a ON a.id = act.account_id
                WHERE w.owner_id IS NOT NULL AND a.deleted_at IS NULL
                  AND act.channel IN ('call', 'email', 'linkedin')
                  AND act.direction = 'outbound'
                  AND SUBSTR(act.occurred_at, 1, 10) >= ?
                  AND SUBSTR(act.occurred_at, 1, 10) <= ?
                GROUP BY w.owner_id
            """, (w30_start.isoformat(), w30_end.isoformat())).fetchall()
        }
        replies = {
            int(r["owner_id"]): int(r["cnt"])
            for r in self.connection.execute(f"""
                SELECT w.owner_id, COUNT(*) AS cnt
                FROM activities act
                JOIN account_work w ON w.account_id = act.account_id
                JOIN accounts a ON a.id = act.account_id
                WHERE w.owner_id IS NOT NULL AND a.deleted_at IS NULL
                  AND act.direction = 'inbound' AND act.outcome = 'replied'{a_clause}
                GROUP BY w.owner_id
            """, a_params).fetchall()
        }
        handoffs = {
            int(r["owner_id"]): int(r["cnt"])
            for r in self.connection.execute(f"""
                SELECT w.owner_id, COUNT(DISTINCT h.id) AS cnt
                FROM handoffs h
                JOIN account_work w ON w.account_id = h.account_id
                JOIN accounts a ON a.id = h.account_id
                JOIN people p ON p.id = h.person_id
                WHERE w.owner_id IS NOT NULL AND a.deleted_at IS NULL AND p.deleted_at IS NULL{h_clause}
                GROUP BY w.owner_id
            """, h_params).fetchall()
        }
        won = {
            int(r["owner_id"]): int(r["cnt"])
            for r in self.connection.execute(f"""
                SELECT w.owner_id, COUNT(DISTINCT h.id) AS cnt
                FROM handoff_deal_outcomes o
                JOIN handoffs h ON h.id = o.handoff_id
                JOIN account_work w ON w.account_id = h.account_id
                JOIN accounts a ON a.id = h.account_id
                JOIN people p ON p.id = h.person_id
                WHERE w.owner_id IS NOT NULL AND a.deleted_at IS NULL AND p.deleted_at IS NULL
                  AND o.outcome = 'won'{h_clause}
                GROUP BY w.owner_id
            """, h_params).fetchall()
        }
        credits_by_user = {
            int(r["user_id"]): Decimal(str(r["credits"]))
            for r in self.connection.execute(f"""
                SELECT user_id, COALESCE({credit_sum}(credits), '0') AS credits
                FROM credit_ledger
                WHERE user_id IS NOT NULL AND source NOT IN ('offline', 'adjustment'){l_clause}
                GROUP BY user_id
            """, l_params).fetchall()
        }
        return [
            {
                "rep_id": int(rep["id"]),
                "rep_name": rep["name"],
                "accounts_owned": owned.get(int(rep["id"]), 0),
                "touches_7d": touches_7.get(int(rep["id"]), 0),
                "touches_30d": touches_30.get(int(rep["id"]), 0),
                "replies": replies.get(int(rep["id"]), 0),
                "positives": handoffs.get(int(rep["id"]), 0),
                "handoffs": handoffs.get(int(rep["id"]), 0),
                "won": won.get(int(rep["id"]), 0),
                "credits": credits_by_user.get(int(rep["id"]), Decimal("0")),
            }
            for rep in reps
        ]

    def campaign_member_summary(self, *, start_date=None, end_date=None):
        se_clause, se_params = _date_clause("SUBSTR(se.occurred_at, 1, 10)", start_date, end_date)
        h_clause, h_params = _date_clause("SUBSTR(h.created_at, 1, 10)", start_date, end_date)
        rows = self.connection.execute(f"""
            WITH live_members AS (
                SELECT m.id AS member_id, m.campaign_id, m.person_id, p.account_id, m.added_at
                FROM campaign_members m
                JOIN people p ON p.id = m.person_id
                JOIN accounts a ON a.id = p.account_id
                WHERE a.deleted_at IS NULL AND p.deleted_at IS NULL
                  AND NOT EXISTS (SELECT 1 FROM account_merges am WHERE am.from_id = a.id)
            )
            SELECT c.id,
                   c.name,
                   COALESCE(v.name, '') AS play_name,
                   c.channel,
                   c.status,
                   COUNT(DISTINCT lm.member_id) AS members,
                   COUNT(DISTINCT CASE WHEN EXISTS (
                       SELECT 1 FROM sequence_events se
                       WHERE se.member_id = lm.member_id AND se.event_type = 'sent'{se_clause}
                   ) THEN lm.member_id END) AS sent,
                   COUNT(DISTINCT CASE WHEN EXISTS (
                       SELECT 1 FROM sequence_events se
                       WHERE se.member_id = lm.member_id AND se.event_type = 'replied'{se_clause}
                   ) THEN lm.member_id END) AS replies,
                   COUNT(DISTINCT CASE WHEN EXISTS (
                       SELECT 1 FROM handoffs h
                       WHERE h.person_id = lm.person_id
                         AND h.account_id = lm.account_id
                         AND h.created_at >= lm.added_at{h_clause}
                   ) THEN lm.member_id END) AS positives,
                   COUNT(DISTINCT CASE WHEN EXISTS (
                       SELECT 1 FROM sequence_events se
                       WHERE se.member_id = lm.member_id AND se.event_type = 'bounced'{se_clause}
                   ) THEN lm.member_id END) AS bounces,
                   COUNT(DISTINCT CASE WHEN EXISTS (
                       SELECT 1 FROM sequence_events se
                       WHERE se.member_id = lm.member_id AND se.event_type = 'unsubscribed'{se_clause}
                   ) THEN lm.member_id END) AS unsubscribed
            FROM campaigns c
            LEFT JOIN sales_views v ON v.id = c.view_id
            LEFT JOIN live_members lm ON lm.campaign_id = c.id
            GROUP BY c.id, c.name, v.name, c.channel, c.status
            ORDER BY c.name, c.id
        """, (*se_params, *se_params, *h_params, *se_params, *se_params)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            sent = int(item["sent"])
            item["reply_rate"] = safe_ratio(int(item["replies"]), sent)
            item["positive_rate"] = safe_ratio(int(item["positives"]), sent)
            result.append(item)
        return result

    def pending_review_summary(self):
        """Return current eligible unlinked source_records backlog (never catches SQL errors)."""
        excluded_clause = ""
        if table_exists(self.connection, "source_review_decisions"):
            excluded_clause = """
              AND NOT EXISTS (
                  SELECT 1 FROM source_review_decisions d
                  WHERE d.decision_key = r.source || ':' || r.source_id
                    AND d.state IN ('excluded', 'linked')
              )"""
        if table_exists(self.connection, "ingest_sources"):
            sql = f"""
                SELECT r.source AS source_slug,
                       COALESCE(s.name, r.source) AS source_name,
                       COUNT(*) AS pending_count
                FROM source_records r
                LEFT JOIN ingest_sources s ON s.slug = r.source
                WHERE r.account_id IS NULL
                  AND r.review_reason IS NOT NULL{excluded_clause}
                GROUP BY r.source, COALESCE(s.name, r.source)
                ORDER BY COALESCE(s.name, r.source), r.source
            """
        else:
            sql = f"""
                SELECT r.source AS source_slug,
                       r.source AS source_name,
                       COUNT(*) AS pending_count
                FROM source_records r
                WHERE r.account_id IS NULL
                  AND r.review_reason IS NOT NULL{excluded_clause}
                GROUP BY r.source
                ORDER BY r.source
            """
        rows = self.connection.execute(sql).fetchall()
        by_source = [
            {
                "source_slug": row["source_slug"],
                "source_name": row["source_name"],
                "pending_count": int(row["pending_count"]),
            }
            for row in rows
        ]
        return {
            "total": sum(item["pending_count"] for item in by_source),
            "by_source": by_source,
        }

    def audit(self, actor_id, action, details, observed):
        audit(self.connection, actor_id, None, action, details, observed)
