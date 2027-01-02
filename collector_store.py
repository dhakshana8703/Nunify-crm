"""SQL persistence adapter for R1-13 collector cycles, cursors, listing presence, and event tasks."""

import json

from crm_core.ingest import evaluate_intake
from ingest_store import SourceStore
from source_run_store import SqlSourceRuns
from workflow_store import timestamp


SYSTEM_ACTOR_EMAIL = "source-collector@nunify.invalid"


class SqlCollectorStore:
    def __init__(self, connection):
        self.connection = connection
        self.runs = SqlSourceRuns(connection)
        self.intake = SourceStore(connection)

    def collector_state(self, source_slug):
        row = self.connection.execute(
            "SELECT enabled, delay_min_seconds, delay_max_seconds, cursor_json FROM source_collector_state WHERE source_slug = ?",
            (source_slug,),
        ).fetchone()
        if row is None:
            return {"enabled": False, "delay_min_seconds": 2.0, "delay_max_seconds": 5.0, "cursor": {}}
        return {
            "enabled": bool(row["enabled"]),
            "delay_min_seconds": float(row["delay_min_seconds"]),
            "delay_max_seconds": float(row["delay_max_seconds"]),
            "cursor": json.loads(row["cursor_json"] or "{}"),
        }

    def set_enabled(self, source_slug, enabled, observed_at):
        at = timestamp(observed_at)
        self.connection.execute(
            """INSERT INTO source_collector_state(source_slug, enabled, cursor_json, updated_at)
               VALUES (?, ?, '{}', ?)
               ON CONFLICT(source_slug) DO UPDATE SET enabled = excluded.enabled, updated_at = excluded.updated_at""",
            (source_slug, 1 if enabled else 0, at),
        )

    def save_delay_bounds(self, source_slug, delay_min, delay_max, observed_at):
        from crm_core.directory_collector import validate_delay_range

        low, high = validate_delay_range(delay_min, delay_max)
        at = timestamp(observed_at)
        self.connection.execute(
            """INSERT INTO source_collector_state
               (source_slug, enabled, delay_min_seconds, delay_max_seconds, cursor_json, updated_at)
               VALUES (?, 0, ?, ?, '{}', ?)
               ON CONFLICT(source_slug) DO UPDATE SET
                   delay_min_seconds = excluded.delay_min_seconds,
                   delay_max_seconds = excluded.delay_max_seconds,
                   updated_at = excluded.updated_at""",
            (source_slug, low, high, at),
        )
        return low, high

    def listing_summary(self, source_slug):
        counts = {"active": 0, "gone": 0, "US": 0, "Canada": 0, "International": 0, "total": 0}
        rows = self.connection.execute(
            "SELECT status, collection_region, COUNT(*) AS cnt FROM source_listing_state "
            "WHERE source_slug = ? GROUP BY status, collection_region",
            (source_slug,),
        ).fetchall()
        for row in rows:
            cnt = int(row["cnt"] or 0)
            counts["total"] += cnt
            if row["status"] in ("active", "gone"):
                counts[row["status"]] += cnt
            if row["collection_region"] in ("US", "Canada", "International"):
                counts[row["collection_region"]] += cnt
        return counts

    def save_collector_cursor(self, source_slug, cursor, observed_at):
        at = timestamp(observed_at)
        self.connection.execute(
            """INSERT INTO source_collector_state(source_slug, enabled, cursor_json, updated_at)
               VALUES (?, 0, ?, ?)
               ON CONFLICT(source_slug) DO UPDATE SET cursor_json = excluded.cursor_json, updated_at = excluded.updated_at""",
            (source_slug, json.dumps(cursor, sort_keys=True), at),
        )

    def listing_states(self, source_slug):
        return {
            row["source_id"]: dict(row)
            for row in self.connection.execute(
                "SELECT source_id, content_hash, missing_runs, status, collection_region "
                "FROM source_listing_state WHERE source_slug = ?",
                (source_slug,),
            ).fetchall()
        }

    def upsert_listing_state(self, *, source_slug, source_id, content_hash, last_updated_text, run_id, collection_region):
        self.connection.execute(
            """INSERT INTO source_listing_state
               (source_slug, source_id, content_hash, last_updated_text, last_seen_run_id, missing_runs, status, collection_region)
               VALUES (?, ?, ?, ?, ?, 0, 'active', ?)
               ON CONFLICT(source_slug, source_id) DO UPDATE SET
                   content_hash = excluded.content_hash,
                   last_updated_text = excluded.last_updated_text,
                   last_seen_run_id = excluded.last_seen_run_id,
                   missing_runs = 0,
                   status = 'active',
                   collection_region = excluded.collection_region""",
            (source_slug, source_id, content_hash, last_updated_text, run_id, collection_region),
        )

    def update_listing_presence(self, source_slug, source_id, missing_runs, status):
        self.connection.execute(
            "UPDATE source_listing_state SET missing_runs = ?, status = ? WHERE source_slug = ? AND source_id = ?",
            (missing_runs, status, source_slug, source_id),
        )

    def save_raw_page(self, run_id, url, content, fetched_at, *, content_kind="payload_json"):
        return self.runs.save_raw_page(run_id, url, content, fetched_at, content_kind=content_kind)

    def record_health_event(self, source_slug, run_id, kind, message, occurred_at):
        self.connection.execute(
            "INSERT INTO source_health_events(source_slug, run_id, kind, message, occurred_at) VALUES (?, ?, ?, ?, ?)",
            (source_slug, run_id, kind, message, timestamp(occurred_at)),
        )

    def record_run_metrics(self, run_id, *, pages_fetched=None, accounts_new=None, accounts_merged=None, errors=None):
        self.runs.record_run_metrics(
            run_id, pages_fetched=pages_fetched, accounts_new=accounts_new,
            accounts_merged=accounts_merged, errors=errors,
        )

    def recent_completed_counts(self, source_slug, exclude_run_id):
        rows = self.connection.execute(
            """SELECT (SELECT COUNT(*) FROM source_run_rows WHERE run_id = r.id) AS total
               FROM source_runs r
               WHERE r.source_slug = ? AND r.id != ? AND r.state IN ('complete', 'partial')
               ORDER BY r.id DESC LIMIT 5""",
            (source_slug, exclude_run_id),
        ).fetchall()
        return [int(r["total"] or 0) for r in rows]

    def finish_run(self, run_id, state, observed_at, *, error=None):
        self.connection.execute(
            "UPDATE source_runs SET state = ?, finished_at = ?, lease_until = NULL, error = ? WHERE id = ?",
            (state, timestamp(observed_at), error, run_id),
        )

    def promote_or_stage_record(self, source_slug, run_id, row_number, record, *,
                                promotion_mode="preview", policy=None):
        from crm_core.account_facts import business_day
        from crm_core.directory_fields import DEFAULT_DIRECTORY_POLICY, directory_upload_policy_reason
        from crm_core.extraction_validation import event_extraction_flags
        from organization_identity import is_platform_domain, organization_host, root_domain
        from workflow_store import utcnow

        normalized = dict(record)
        domain_text = str(normalized.get("domain") or normalized.get("website") or "").strip()
        if domain_text and not normalized.get("domain"):
            normalized["domain"] = domain_text
        if source_slug == "directory" and not normalized.get("organization_type"):
            normalized["organization_type"] = "Association"

        payload = json.dumps(normalized, sort_keys=True)
        flags_json = "[]"
        host = organization_host(domain_text)
        if host and self.intake.organization_blocked(host):
            result, detail = "suppressed", "Domain is on the suppression list."
        else:
            active_policy = policy if isinstance(policy, dict) and policy else (
                (self.runs.saved_policy(source_slug) or DEFAULT_DIRECTORY_POLICY)
                if source_slug == "directory" and hasattr(self.runs, "saved_policy")
                else (DEFAULT_DIRECTORY_POLICY if source_slug == "directory" else None)
            )
            policy_detail = (
                directory_upload_policy_reason(normalized, normalized, active_policy)
                if source_slug == "directory" and active_policy else ""
            )
            if policy_detail:
                result, detail = "staged", policy_detail
            elif any(k in normalized for k in ("start_date", "start_date_iso", "end_date", "organizer_company")):
                details = {
                    "start_date": normalized.get("start_date", ""),
                    "start_date_iso": normalized.get("start_date_iso", ""),
                    "end_date": normalized.get("end_date", ""),
                    "organizer_company": normalized.get("organizer_company") or normalized.get("name", ""),
                    "organizer_email": normalized.get("organizer_email") or normalized.get("contact_email", ""),
                }
                flags = event_extraction_flags(details, domain_text, business_day(utcnow(), "UTC"))
                if flags:
                    flags_json = json.dumps(flags, ensure_ascii=False)
                    summary = ", ".join(flag["rule"] for flag in flags)
                    result, detail = "review", f"Correct or verify flagged extraction fields before promotion: {summary}."
                else:
                    preview = (promotion_mode != "automatic")
                    result, detail = evaluate_intake(self.intake, source_slug, normalized, preview=preview)
            else:
                preview = (promotion_mode != "automatic")
                result, detail = evaluate_intake(self.intake, source_slug, normalized, preview=preview)

        self.connection.execute(
            """INSERT INTO source_run_rows(run_id, row_number, payload_json, validation_flags, result, detail)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(run_id, row_number) DO UPDATE SET
                   payload_json = excluded.payload_json,
                   validation_flags = excluded.validation_flags,
                   result = excluded.result,
                   detail = excluded.detail""",
            (run_id, row_number, payload, flags_json, result, detail),
        )
        status = "created" if (result == "imported" and str(detail or "").startswith("Created")) else (
            "merged" if result == "imported" else result
        )
        account_id = owner_id = None
        owner_tz = "UTC"
        suppressed = (result == "suppressed")
        eligible_for_crawl = False
        if result in {"imported", "unchanged"} and domain_text:
            rd = root_domain(domain_text)
            if rd:
                acct = self.connection.execute(
                    """SELECT a.id, COALESCE(a.suppressed, FALSE) AS suppressed, w.owner_id, u.timezone,
                              a.website_crawled_at
                       FROM accounts a
                       LEFT JOIN account_work w ON w.account_id = a.id
                       LEFT JOIN users u ON u.id = w.owner_id
                       WHERE a.root_domain = ? AND a.deleted_at IS NULL
                       AND NOT EXISTS (SELECT 1 FROM account_merges WHERE from_id = a.id)""",
                    (rd,),
                ).fetchone()
                if acct:
                    account_id = acct["id"]
                    suppressed = suppressed or bool(acct["suppressed"])
                    owner_id = acct["owner_id"]
                    owner_tz = acct["timezone"] or "UTC"
                    eligible_for_crawl = (not suppressed and not is_platform_domain(rd))
        return {
            "status": status,
            "account_id": account_id,
            "owner_id": owner_id,
            "owner_timezone": owner_tz,
            "suppressed": suppressed,
            "eligible_for_crawl": eligible_for_crawl,
        }

    def queue_website_crawls(self, account_ids, observed_at, *, planning=(4, 9)):
        """Queue one R4-03 website crawl batch for newly promoted eligible accounts."""
        from crm_core.growth import WEBSITE_CRAWL_KIND, local_day, merged_crawl_config
        from crm_core.website_crawl import is_crawl_fresh
        from growth_store import SqlGrowthStore
        from organization_identity import is_platform_domain

        unique_ids = sorted({int(aid) for aid in account_ids if aid is not None})
        if not unique_ids:
            return None
        growth = SqlGrowthStore(self.connection)
        if growth.any_active_qualification_job():
            return None
        eligible = []
        for aid in unique_ids:
            if growth.restriction_for(aid):
                continue
            row = self.connection.execute(
                "SELECT domain, root_domain, website_crawled_at FROM accounts WHERE id = ? AND deleted_at IS NULL",
                (aid,),
            ).fetchone()
            if row is None:
                continue
            domain = (row["domain"] or row["root_domain"] or "").strip()
            if not domain or is_platform_domain(domain):
                continue
            if is_crawl_fresh(row["website_crawled_at"], observed_at, force=False):
                continue
            eligible.append(aid)
        if not eligible:
            return None
        actor_id = self._system_actor_id()
        actor = {"id": actor_id, "role": "admin", "timezone": "UTC"}
        crawl_cfg = merged_crawl_config(growth.rules())
        job_id = growth.create_qualification_job(
            actor_id,
            "all",
            crawl_cfg,
            observed_at,
            local_day(actor, observed_at),
            planning,
            job_kind=WEBSITE_CRAWL_KIND,
            force_recrawl=False,
        )
        growth.save_qualification_targets(job_id, eligible)
        growth.audit(
            actor_id,
            None,
            "website_crawl_queued",
            {"job_id": job_id, "accounts": len(eligible), "origin": "source_collector"},
            observed_at,
        )
        return job_id

    def _system_actor_id(self):
        row = self.connection.execute("SELECT id FROM users WHERE email = ?", (SYSTEM_ACTOR_EMAIL,)).fetchone()
        if row:
            return row["id"]
        cur = self.connection.execute(
            "INSERT INTO users(name, email, role, active, timezone, password_hash, daily_unlock_quota) "
            "VALUES ('Source Collector', ?, 'admin', 0, 'UTC', '', 0)",
            (SYSTEM_ACTOR_EMAIL,),
        )
        return cur.lastrowid

    def task_exists(self, request_key):
        return self.connection.execute(
            "SELECT 1 FROM tasks WHERE request_key = ? LIMIT 1", (request_key,),
        ).fetchone() is not None

    def create_event_task(self, *, account_id, owner_id, request_key, title, due_on, due_at, created_at):
        actor_id = self._system_actor_id()
        self.connection.execute(
            """INSERT INTO tasks(account_id, owner_id, created_by, title, kind, due_on, due_at, created_at, status, request_key, note)
               VALUES (?, ?, ?, ?, 'research', ?, ?, ?, 'open', ?, 'Created by scheduled source event trigger.')""",
            (account_id, owner_id, actor_id, title, due_on, due_at, timestamp(created_at), request_key),
        )
