# Consolidated R1 Implementation Tracker (`r1-consolidated-agy`)

**Frozen UAT candidate chain:** `crm-test` `d2b39eb` -> Codex snapshot `05b3d55` -> `8dfcbf3` -> Batch 1 `ab2b5c0` -> Batch 2+3 `b61cc7b` -> `ed2aa9e` -> **v2 candidate commit (HEAD: closes R1-04.4 linked editing, R1-07.4 shared queue, R1-13 scheduler-collector wiring, and 5-run low-yield test)**.  
**Isolated workspace:** `instance/r1-consolidated-agy` (branch `r1-consolidated-agy`).  
**Untouched:** `instance/r1-consolidated` (Codex original), `instance/r4-fixes-and-batch1` (`crm-test`), `crm-pilot`, `crm-demo`, root workspace, and prior `UAT_Report/` files.  
**Historical UAT baseline preserved (77 criteria):** `34 PASS`, `29 PARTIAL`, `9 FAIL`, `5 BLOCKED`, `0 NOT TESTED`.

> **Honest status rule:** Every status below reflects actual integrated runtime evidence on SQLite (`CRM_TEST_POSTGRES_URL` unset here, zero live Apollo/HubSpot/sequencer/SMTP/scraping calls). Do **not** treat isolated unit tests or SQLite-only runs as PostgreSQL or live-provider sign-off.

## Status legend
1. **Locally verified** - end-to-end SQLite/Flask/worker/double integration verified in this branch.
2. **Awaiting PG verification** - new schema/query implemented and SQLite-verified; needs disposable PostgreSQL/Neon run (`CRM_TEST_POSTGRES_URL` unset).
3. **Awaiting live provider verification** - implemented with offline provider doubles; requires authorized live credentials/portal/SMTP/scraper.
4. **Partially implemented** - local slice wired; remaining sub-requirement documented explicitly.
5. **Historical evidence required** - blocked strictly on authoritative exports/receipts/snapshots.
6. **Business approval required** - requires stakeholder decision before changing behavior/data.

---

## Resolved pre-UAT decisions
1. **R1-06 account lifecycle stages:** Preserved the established 12 `ACCOUNT_STAGES` (`discovered`, `qualified`, `disqualified`, `enriched`, `assigned`, `working`, `engaged`, `positive`, `handed_off`, `won`, `lost`, `nurture`) aligned with R2 workflows and R3-05 outcomes; DB trigger rejects invalid stages; customer suppression remains preserved. Verified in `test_r1_goal_completion`.
2. **R1-08 manager credit visibility:** Confirmed two-team isolation (`Manager A` -> `SDR A` = `5`, `Manager B` -> `SDR B` = `12.5`, unattributed = `3`, Admin org-wide = `20.5`). `#credit-operations-total`, `#team-credits`, `source_funnel`, `/api/credits/daily`, and `POST /operations/source-report` (`403` for Managers) prevent any cross-team credit leakage. Note: `Rep workload` intentionally lists active SDR account/task counts (no credit totals). Verified in `test_r1_goal_completion`.
3. **R1-04 durable rejection and soft deletion:** Added additive nullable `source_run_rows.deleted_at TEXT` (idempotent `ALTER TABLE` in `source_run_store.initialize()`). Rejecting (`decision='excluded'`) sets `deleted_at`, preserves `payload_json`, `source_review_decisions`, and `audit_events`, surfaces `"Soft-deleted at ..."` in `/source-review/<run>/<row>`, blocks replay promotion via `SourceWorkerStore.replay()`, and enforces staff-only RBAC (`SDR` -> `403`). Verified in `test_r1_goal_completion`.

---

## Release 1a and 1b - 77-Criteria Consolidated Tracker

| Story | Original Criteria | Current Status | Key Integrated Evidence & Remaining Dependency |
| --- | --- | --- | --- |
| **R1-01** (`6` ACs) | `.1`, `.2`, `.3`, `.5`, `.6` | **Locally verified** *(re-run PG after merge)* | Subdomain/IDN/CSV rollback/overlap precedence verified in R1 audit; independent manual + HubSpot suppression creation/removal order verified both ways (`test_r1_batch2_batch3`). |
| **R1-01** | `.4` | **Awaiting live provider verification** (+ **Awaiting PG**) | Local campaign pause, reactivation `403`, held task hiding, atomic `sequencer_stop_intents` enqueue + `process_stop_intents()` retry/skip/send (`test_r1_batch2_batch3`), AND visible `"Unresolved external sequence stops"` warning panel on `/campaigns/<id>` (`test_r1_goal_completion`) so missing external IDs are never silently dropped or falsely marked stopped. **Needs:** verified external contact IDs & live sequencer stop proof + activation approval. |
| **R1-02** (`7` ACs) | `.1`–`.7` | **Locally verified** | Existing identity/merge architecture preserved; `account_sources` repoint preserves `source_record_url` & `last_seen`. `test_r102_merge` + `test_r102_normalization` passed (`12/12`). Historical merge apply requires authorization. |
| **R1-03** (`4` ACs) | `.1`, `.2`, `.4` | **Locally verified** | `account_name_changed` and `account_name_source_recorded` project into `audit_log` & `/audit-log` (`test_r1_slice1`). |
| **R1-03** | `.3` | **Historical evidence required** | Authoritative historical company names & verified source IDs needed before backfill apply. |
| **R1-04** (`6` ACs) | `.1`–`.5` | **Awaiting PG verification** | Shared 6-rule `event_extraction_flags()` wired into `_process_saved`, `_process_intake`, and `_process_file_upload`. `source_run_rows.deleted_at` soft-delete wired on `excluded`. **R1-04.4 closed locally:** Admin inline editing of non-date (`event_name`, `organizer_company`, `city`, `state`, `country`, `venue_name` / Directory equivalents) and date fields on already-linked records (`POST /source-review/<run>/<row>/edit-linked`), re-validating Cvent flags, refreshing `account_facts`, preserving raw `payload_json`/`raw_json`, auditing `edited_linked`, and enforcing Admin-only `403` (`test_r1_review_and_scheduler_fixes`). |
| **R1-04** | `.6` | **Historical evidence required** | Exact two prototype records (`liachaptercommunications`, `Sep 2026 -> Sep 2031`) absent from the 542-event snapshot. |
| **R1-05** (`4` ACs) | `.1`, `.2`, `.3` | **Locally verified** | `Nunify Outbound`, `Accounts`, `Events`, `Sources`, `Event page contact`, source-neutral DB tables verified. |
| **R1-05** | `.4` | **Awaiting live provider verification** | Offline Cvent staging verified; live Cvent scraping disabled by default (`collector_state.enabled = False`). |
| **R1-06** (`7` ACs) | `.1`, `.2`, `.4`–`.7` | **Locally verified** | 12 `ACCOUNT_STAGES` (`assigned`, `nurture`, `won`, `lost` preserved), DB stage trigger, core facts, trailing-12m `events_per_year`, roster `0` events, unlinked `unknown`, Manager `403` (`test_r1_goal_completion`). |
| **R1-06** | `.3` | **Historical evidence required** | Verified legacy Cvent allocations and approved SDR crosswalk needed. |
| **R1-07** (`7` ACs) | `.1`, `.2`, `.3`, `.5`, `.7` | **Locally verified** | All 8 rules, manual lock, editable lists, `.edu` auto-classify on ingest, unmatched Apollo industry -> `low` review. |
| **R1-07** | `.4` | **Locally verified** | Low-confidence non-suppressed account classifications are now embedded **directly inside `/source-review`** (hiding suppressed accounts by default) with inline Admin `Confirm` and `Change type` actions redirecting back to `/source-review#classification-review-heading` (`test_r1_review_and_scheduler_fixes`). |
| **R1-07** | `.6` | **Historical evidence required** | Accepted historical account population needed before backfill apply. |
| **R1-08** (`5` ACs) | `.1`, `.3`, `.5` | **Locally verified** | All 5 action types, fractional decimals, offline exclusion, `/api/credits/daily`, AND two-team Manager credit isolation (`#credit-operations-total`, `#team-credits`, `source_funnel`, `source-report` `403`) verified (`test_r1_goal_completion`). |
| **R1-08** | `.2` | **Awaiting live provider verification** | Uncertain paid `email_unlock` timeout holds `reconciliation_required=1` with **1** call and **0** duplicate charges (`test_r1_batch2_batch3`). Live Apollo receipts require separate authorization. |
| **R1-08** | `.4` | **Historical evidence required** | Approved historical Apollo charge export, statement cutoff, and user crosswalk. |
| **R1-09** (`5` ACs) | `.1`, `.2`, `.4`, `.5` | **Awaiting PG verification** | `raw_pages` (SHA-256), `source_runs` metrics (`pages_fetched`, `accounts_new`, `accounts_merged`, `errors`), and `account_sources.source_record_url`/`last_seen` wired across `_process_saved`, `_process_intake`, `_process_file_upload`, `ingest_store.py`, and preserved in `account_merge_store.py` (`test_r1_batch1_integrations`, `test_r1_goal_completion`). Cvent inline yield summary live on `/sources`. **Remaining:** PG verification; legacy live console / single-URL extractor. |
| **R1-09** | `.3` | **Historical evidence required** | Live Neon backfill of existing accounts into `account_sources` not executed. |
| **R1-10** (`5` ACs) | `.1`, `.3`, `.4`, `.5` | **Locally verified** | `detect_event_roles()` wired into `growth_store.py::_link_detected_event_roles()`, venue/unknown non-account safety, `.role-pill` badges, AND visible `"Event roles needing review"` section on `/accounts/<id>` for `account_signals('event_role_review')` (`test_r1_batch1_integrations`, `test_r1_goal_completion`). |
| **R1-10** | `.2` | **Historical evidence required** | Legacy Neon event-host backfill unverified. |
| **R1-11** (`6` ACs) | `.1`–`.6` | **Awaiting PG verification** | `Platform` column, default `fit_score desc, next_event asc`, `Events/yr`, `Members`, `Leads unlocked / total`, bulk `nurture`/`disqualified`/`enrich` (respecting suppression & `PROTECTED_STAGES`), global `/events` (`upcoming`/`past`, AE `403`), and full 13-filter `sales_views.filters_json` save/restore on `/assignment?view=<id>` (`test_r1_batch1_integrations`). |
| **R1-12** (`5` ACs) | `.1`–`.5` | **Awaiting PG verification** (+ **live Apollo**) | Additive `personas` table + `people.persona_id` auto-mapping, Admin CRUD UI on `/operations`, and `SqlPersonaStore` + `persona_search_filters()` wired into `crm_core/growth.py` & `apollo_provider.py` (`person_titles[]`, `person_seniorities[]`, `person_departments[]`, `Unknown -> Corporate`) verified via offline Apollo transport double (`test_r1_batch1_integrations`). |
| **R1-13** (`10` ACs) | `.1`–`.9` | **Awaiting PG verification** (+ **live collectors/SMTP**) | `collector_store.collector_state()` defaults `enabled=False`. Weekly built-in Cvent schedule now invokes `run_collector_cycle()` directly via optional `collectors` + `collector_store` + `alert_port` in `source_worker.process_next()` / `source_worker_service.work_one()` **only when explicitly enabled** (`test_r1_review_and_scheduler_fixes`). `tests/test_source_scheduling.py:209` updated to match Goutham's exact R1-13 5-run low-yield specification (`docs/stories/04_R1b_data_foundation_rest.md:166`) — now **`6/6` passed**. |
| **R1-13** | `.10` | **Awaiting live provider verification** (+ **Business approval**) | Built-in live weekly Cvent scraping, live console, and single-URL extractor require authorization & Directory/Cvent access decisions (`R4-08 D1/D2/D6/D7`). |

## Verified test evidence in `instance/r1-consolidated-agy` (SQLite only; `CRM_TEST_POSTGRES_URL` unset)
- **v2 pre-freeze verification:** `test_r1_review_and_scheduler_fixes` (`3/3`), `test_source_scheduling` (`6/6`), `test_r1_goal_completion` (`7/7`), `test_r1_batch2_batch3` (`5/5`), `test_r201_route_permissions` (`8/8`), `test_core_boundary` (`3/3`) = **`32/32` OK (`0` failures, `0` errors)**.
- **Prior adjacent suite (`task-3181`):** `test_r1_batch1_integrations` (`5/5`), `test_r102_merge` + `test_r102_normalization` (`12/12`), `test_sources` (SQLite subset passed, 25 PG skipped).
- **External / unrun:** PostgreSQL 17/Neon automated tests (`CRM_TEST_POSTGRES_URL` unset), live Apollo, live HubSpot, live sequencer stop delivery, live SMTP Admin emails, live Cvent/Directory scraping, and historical data backfills.

---

## Final R4 Offline Development Checkpoint (`r4-completion-demo`)

- **Date:** 2027-01-02 (IST)
- **Workspace / Branch:** `instance/r4-completion-demo` (`r4-completion-demo`)
- **Final code commit:** `e05e940` (`e05e940e1c431d7330587bdf54725f4760bb3837`)
- **Commit chain:** `7c85c36` (global scoring ON/OFF baseline) -> `3c2d1cc` (R4-05 Contact discovery badge & filter) -> `bcab0ae` (R4-08 offline fixture collector, preview-first policy, R4-03 crawl chaining, full-refresh mode) -> `e05e940` (R4-08 Admin delay controls, checkpoint/listing visibility, integration tests)
- **Scope note:** Offline development only; R5 not started; no manual demo server running (port `5099` stopped, R4-05 demo fixtures/scripts preserved in conversation scratch). Sibling worktrees untouched.

### Verified 8-Module Regression Suite at `e05e940` (`task-4079`)
- **Command:** `PYTHONPATH=.;tests python -B -m unittest tests.test_r408_collector_integration tests.test_r408_directory_collector_batch1 tests.test_r201_route_permissions tests.test_core_boundary tests.test_scraper_ingest tests.test_r4_02_directory tests.test_sources tests.test_global_scoring_policy -v`
- **Result:** `Ran 109 tests in 184.716s — OK (skipped=38)` (`SUITE_EXIT=0`, **`71` passed, `0` failed, `0` errors, `38` skipped**).
- **Per-module results (SQLite + pure core):**
  - `tests.test_r408_collector_integration`: `6` passed
  - `tests.test_r408_directory_collector_batch1`: `5` passed
  - `tests.test_r201_route_permissions`: `8` passed
  - `tests.test_core_boundary`: `3` passed
  - `tests.test_scraper_ingest`: `4` passed
  - `tests.test_r4_02_directory`: `13` passed, `13` PostgreSQL skipped
  - `tests.test_sources`: `25` passed, `25` PostgreSQL skipped
  - `tests.test_global_scoring_policy`: `7` passed
- **PostgreSQL skipped (`38` total, `CRM_TEST_POSTGRES_URL` unset):**
  - `13` skipped: `Set CRM_TEST_POSTGRES_URL to run R4-02 PostgreSQL tests.`
  - `25` skipped: `Set CRM_TEST_POSTGRES_URL to run file-upload PostgreSQL regression checks.`
- **Regressions:** None. The earlier `task-4012` failure in `test_automatic_promotion_chains_r403_crawl_and_respects_scoring_toggle` is resolved at `e05e940`. No code changes were required during this checkpoint.

### Outstanding Stakeholder Decisions (Unresolved)
- **`D1` — Directory access gate:** Approved service email/session mechanism for `directoryofassociations.com`'s email gate (`results_gate_submit=1`), or keep live collection paused (do not ship fabricated emails).
- **`D2` — Directory `"recently updated"` endpoint:** Separate authorization for a read-only live-site check to confirm whether a recently-updated endpoint exists (plus current HTML layout).
- **`D6` — Admin health alert email delivery:** Outbound SMTP email helper/delivery mechanism and send timing (plus in-app badge timing) for `zero_records` / `low_yield` alerts.
- **`D7` — Formal `gone` rule sign-off:** Confirm `missing_runs` increments strictly on 3 consecutive completed full refreshes (never incremental/partial/failed) and marks `source_listing_state.status = 'gone'` without deleting CRM accounts.

### Pending Authorized Live Integration Verification
- Disposable PostgreSQL / Neon branch run for the `38` skipped PG tests (and broader PG regressions).
- Authorized live Apollo verification (keeping free people searches separate from paid contact unlocks).
- Authorized live Directory of Associations collection (blocked on `D1` and `D2`).
- Authorized live HubSpot, sequencer stop delivery, SMTP Admin email alerts (`D6`), and hosted worker checks.

### Pending Branch Integration & Consolidated Human UAT
- Branch integration decision between `crm-test` (`d2b39eb`) and `r4-completion-demo` (`e05e940`) — no merge, push, or deploy performed.
- Optional cleanup of 2 pre-existing R1-10 assertion mismatches outside R4-08 scope (`tests/test_r403_crawl_workflow_integration.py:228`, `tests/test_r403_persistence_and_facts.py:313`).
- Consolidated R4 human UAT across all R4 modules (reusing preserved R4-05 demo assets alongside R4-08 offline fixture runs).

---

## Final R5 Offline Development Checkpoint (`r5-completion-demo`)

- **Date:** 2027-01-02 (IST)
- **Workspace / Branch:** `instance/r5-completion-demo` (`r5-completion-demo`)
- **Base R4 checkpoint preserved:** `r4-completion-demo` at `ab688aa` (code `e05e940`, untouched; port `5099` stopped with `0` listeners; `r4_unified_uat` DB/samples/harness preserved)
- **R5 commit chain:**
  - `6294138` — `R5-03: enqueue durable external pause intents on webhook reply, bounce, and unsubscribe` (`crm_core/sequencer_stops.py`, `crm_core/campaign.py`, `campaign_store.py`, `tests/test_r503_webhook_activity.py`)
  - `e4a683d` — `R5-06: integrate planning-window timing triggers and Assignments badge/filter` (ported cleanly from sibling `114bee1`: `audit_log_summary.py`, `crm_core/audit_history.py`, `crm_core/timing_triggers.py`, `docs/R5-06-timing-triggers.md`, `growth_ops.py`, `templates/assignment.html`, `templates/operations.html`, `tests/test_r201_route_permissions.py`, `tests/test_r506_timing_triggers.py`, `timing_trigger_store.py`, `worker.py`, `workflow_web.py`)
  - `4bd4836` — `R5-05: port Overview shell and add funnel, breakdowns, date filter, rep table, campaign rates, and exports` (ported from sibling `0f0bfdc` and extended: `app.py`, `audit_log_summary.py`, `crm_core/audit_history.py`, `crm_core/reporting.py`, `growth_ops.py`, `reporting_store.py`, `reporting_web.py`, `templates/base.html`, `templates/overview.html`, `tests/test_r201_route_permissions.py`, `tests/test_r505_reporting.py`)
- **Sibling worktrees untouched (`DIRTY=0`):** `r4-completion-demo` (`ab688aa`), `r5-01-apollo-sequencer` (`87d7b17`), `r5-02-campaigns-plays` (`1aeaaa0`), `r5-03-webhook-activity` (`9150606`), `r5-04-campaign-steps` (`16427eb`), `r5-05-admin-funnel` (`0f0bfdc`), `r5-06-timing-triggers` (`114bee1`).

### Module Status (R5-01 through R5-06)
| Module | Status | Notes |
| --- | --- | --- |
| **R5-01** Apollo sequencer adapter | Complete offline (`8/8`, `1` PG skipped) | Reused existing adapter, Fernet encryption, 7 custom fields, HMAC verification, test connection, and error sanitization unchanged. |
| **R5-02** Campaigns & plays | Complete offline (`3/3` + `test_campaigns` `1/1`, `2` PG skipped) | Reused seeded plays, campaigns/members schema, eligibility rules, and SDR own-account enforcement (`account_required(..., write=True)`) unchanged. |
| **R5-03** Webhook activity logging | Complete offline (`5/5`, `1` PG skipped) | All 6 events, HMAC, idempotency, open/click counters, Today reply priority, bounce/unsub safeguards, **plus** durable `sequencer_stop_intents` enqueue on reply/bounce/unsubscribe, `skipped_no_external_id` visibility, and `process_stop_intents()` compatibility with `SequencerAdapter.remove_or_pause_contact` + retry/failure caps. |
| **R5-04** LinkedIn & call manual steps | Complete offline (`9/9`, `1` PG skipped) | Reused task creation, Log activity progression, and duplicate prevention unchanged. Completion-anchored offset timing preserved pending Goutham confirmation. |
| **R5-05** Admin funnel & reporting | Complete offline (`9/9`) | Ported `0f0bfdc` and completed 9-stage Funnel with 6 breakdowns (`source`, `organization_type`, `platform`, `play`, `rep`, `region`), date range filter (`400` on invalid), Rep table (`7d/30d` rolling touches), Campaign reply/positive rates (`sent` denominator, `-`/blank on 0), and Admin-only audited CSV export for all 5 tables (`funnel`, `reps`, `campaigns`, `source_overlap`, `currency_totals`). |
| **R5-06** Event timing triggers | Complete offline (`10/10`) | Ported `114bee1` cleanly alongside R4 `/assignment` & `/operations`: daily worker guard, 30-day inactivity check, idempotent owner tasks, configurable `4-9` month window (Admin-only), `In window - unassigned` badge/filter. |

### Consolidated 16-Module Regression Suite at `4bd4836` (`task-4300`)
- **Result:** `Ran 95 tests in 135.735s — OK (skipped=5)` (`CONSOLIDATED_EXIT=0`, **`90` passed, `0` failed, `0` errors, `5` PostgreSQL skipped**).
- **Zero R4 regressions** in `test_r405_contact_discovery` (`4`), `test_r408_collector_integration` (`6`), `test_r408_directory_collector_batch1` (`5`), `test_global_scoring_policy` (`7`), `test_r201_route_permissions` (`8`), `test_core_boundary` (`3`), `test_audit_log_summary` (`6`), and `test_scraper_ingest` (`4`).
- **Pre-existing non-R5 finding observed in `task-4226`:** `tests/test_r1_batch2_batch3.py::test_r113_collector_incremental_delta_gone_alerts_and_event_tasks` fails (`0 != 1` `tasks_created`) because `bcab0ae` (R4-08 `D5`) set `DEFAULT_PROMOTION_MODE="preview"` while that older R1 test omits `promotion_mode="automatic"`. Left untouched (do not weaken preview-first).
- **PostgreSQL skipped (`5` in `task-4300`; `CRM_TEST_POSTGRES_URL` unset):** R5-01 (`1`), R5-02 (`2`), R5-03 (`1`), R5-04 (`1`). Also note `test_sources` / `test_r4_02_directory` (`38` PG tests) were verified unchanged at R4 checkpoint `ab688aa`.

### Remaining Stakeholder-Dependent Blockers & Pending Live Verification
- **R5-04:** Confirm step-offset timing anchor (previous step completion vs. enrollment date).
- **R5-05:** Confirm the 5 items displayed in `PENDING_DECISIONS` on `/overview` (ever-reached vs. current stage, date range event vs. cohort, automated emails in touches, campaign rate denominator `sent` vs. `members`, rep attribution owner vs. actor).
- **R5-06:** Confirm the 7 open decisions recorded in `docs/R5-06-timing-triggers.md` §5 (window membership vs. day-over-day crossing, 30-day inactivity definition, cap `0-36`, upper-bound inclusivity, task audit rows, Admin-only role, unified window setting for fit scoring).
- **Live integration verification pending authorization:** Live Apollo sequence connection/enrollment/pause + webhook forwarding (Apollo lacks native all-6-event webhooks), live HubSpot deal outcome sync, disposable PostgreSQL / Neon branch verification across all R1–R5 PG tests, and R4-08 `D1`/`D2`/`D6`/`D7`.
- **Readiness:** Ready for combined R4 + R5 offline human UAT once the user chooses to launch a unified R4/R5 demo environment. No push, merge, deploy, or R6 work performed.

---

## R1/R2 Targeted Audit Corrections (`r1-r2-audit-fixes`)

- **Date:** 2027-01-02 (IST)
- **Docs checkpoint on `r5-completion-demo`:** `5471c4b` (`5471c4b5600bdb30e5bb24f709b7823aa3fb7297`) — six R5 specification files only (`docs/R5-01..R5-06*.md`).
- **Correction worktree / branch:** `instance/r1-r2-audit-fixes` (`r1-r2-audit-fixes`), branched from `5471c4b`.
- **Commit chain:**
  - `a3b322a` — Batch 1 (`A-1`, `A-2`, `A-3`, `A-10`): boolean-safe `NOT COALESCE(a.suppressed, FALSE)` in `account_classification_store.py`, exact relation scoping `c.conrelid = to_regclass('source_health_events')` in `source_run_store.py`, legacy `people.outreach_status` guard in `workflow_store.py` (`pause_restricted_campaign_members` + `suppression_reason`), and `failing_db.dialect` forwarding in `tests/test_r203_migration.py`.
  - `8c80ff2` — Batch 2 (`A-4`, `A-5`, `A-7`): missing-`points` guard in `templates/growth_account.html`, locked `scoring_enabled` revalidation + signed preview token check in `workflow_web.py` (`BEGIN IMMEDIATE` / `pg_advisory_xact_lock(721814336793914)`), and accurate bulk enrichment return-value counting in `workflow_web.py`.
  - `86b243b` — Batch 3 (`A-1` collector, `A-8`, `B-1`, `B-2`, `B-4`, `B-5`): `COALESCE(a.suppressed, FALSE)` + `event_extraction_flags()` validation before promotion in `collector_store.py`, `raw_pages.content_kind` (`html` vs `payload_json`) in `source_run_store.py` / `source_worker_store.py` / `collector_store.py` / `crm_core/source_worker.py` / `crm_core/collector_runner.py`, opt-in network-safe `configured_collectors()` / `configured_alert_port()` in `worker.py`, disconnected collector-control visibility in `templates/sources.html`, and D5 preview-first test alignment (`tests/test_r1_batch2_batch3.py`, `tests/test_r1_review_and_scheduler_fixes.py`).
  - `a103bf4` — Batch 4 (`A-6`, `B-3`): case-insensitive phrase prefix with case-sensitive org capture in `crm_core/event_roles.py`, bounded `page_text`/`organizer_email`/`brand_domain` output in `crm_core/website_crawl.py`, `"Exhibitor Sales Manager"` added to Organizer P2 seed in `crm_core/personas.py`, and exact-old-seed update + unambiguous-only `persona_id` backfill in `persona_store.py`.
- **Verified offline test suites (SQLite only; `CRM_TEST_POSTGRES_URL` unset):**
  - Batch 1: `test_audit_batch1_db_compat` (`4/4` OK); `task-4550` adjacent tests: `test_r203_migration` (`5/5`, `5` PG skipped), `test_r107_classification_store` (`2/2`, `2` PG skipped), `test_r101_projection` (`3/3`), `test_suppression_foundation` (`8/8`).
  - Batch 2: `test_audit_batch2_safety` (`4/4` OK, including real 2-thread SQLite lock serialization), `test_global_scoring_policy` (`7/7`), `test_r201_route_permissions` (`8/8`).
  - Batch 3: `test_audit_batch3_collector` (`5/5`), `test_r1_batch2_batch3` (`5/5`), `test_r1_review_and_scheduler_fixes` (`3/3`), `test_r408_collector_integration` (`6/6`), `test_r408_directory_collector_batch1` (`5/5`), `test_core_boundary` (`3/3`).
  - Batch 4: `test_audit_batch4_intel_personas` (`4/4`), `test_r1_batch1_integrations` (`5/5`), `test_core_boundary` (`3/3`); `test_r403_crawl_workflow_integration` (`7/8`, `1` pre-existing R1-10 assertion drift `b"Role: Host"` vs `.role-pill`, `6` PG skipped) and `test_r403_persistence_and_facts` (`6/7`, `1` pre-existing R1-10 assertion drift expecting no `'event_role_review'` signal, `6` PG skipped).
  - Cross-release smoke (`task-4718`): `test_r503_webhook_activity` (`5/5`, `1` PG skipped), `test_r505_reporting` (`9/9`), `test_r506_timing_triggers` (`10/10`), `test_r102_merge` (`8/8`), `test_r102_normalization` (`4/4`), `test_source_scheduling` (`6/6`).
- **Held / deferred / pending:**
  - **HOLD `A-9` (`DEF-R405-01`):** `growth_store.py:1438-1459` `auto_enrichment_candidates` left unchanged pending stakeholder confirmation of exact stage exclusions (`won`, `lost`, `customer`, `handed_off`, `disqualified`). Proposed options: (1) exclude `won`, `lost`, `customer`, `disqualified` (and optionally `handed_off`), (2) allow-list only `qualified` (+ `assigned`/`working`), or (3) make excluded stages Admin-configurable.
  - **Deferred `B-6`:** Single-URL Cvent extractor and live console deferred until live collection preparation phase.
  - **Already resolved prior to this branch:** `R1-13.6` full-refresh mode (`bcab0ae`).
  - **Pending PostgreSQL / Neon verification (not executed):** `A-1` (`account_classification_store.py`, `collector_store.py`), `A-2` (`source_run_store.py` `to_regclass`), `A-5` (`pg_advisory_xact_lock`), `A-10` (`test_r203_migration.py`), plus all skipped PG test classes (`20` skipped across the targeted runs above, plus `38` in `test_sources`/`test_r4_02_directory`).
  - **Historical `BLOCKED` criteria preserved (7):** `R1-03.3`, `R1-04.6`, `R1-06.3`, `R1-07.6`, `R1-08.4`, `R1-09.3`, `R1-10.2`.
  - **Minor Section C findings (no code change):** R1-05.1 surviving visible `"company"` copy in `account.html`, `assignment.html`, `operations.html` (plus intentional HubSpot terms in `hubspot_settings.html`, `suppression.html`); 2 pre-existing R1-10 assertion mismatches in `test_r403_crawl_workflow_integration.py:228` and `test_r403_persistence_and_facts.py:313`.
  - **Live integrations / deployment deferred:** live cron scheduling, live Apollo/unlocks/sequencing, live HubSpot sync, live Cvent/Directory scraping, SMTP delivery.

---

## R1-R5 Targeted Offline Closure (`r1-r2-audit-fixes`, `98d3d44`)

- **Date:** 2027-01-02 (IST)
- **Task 1 — Two R1-10 assertion mismatches resolved (`98d3d44`):**
  - `tests/test_r403_crawl_workflow_integration.py:228`: Updated outdated `b"Role: Host"` assertion to `b'class="stage-pill role-pill is-role-host">Host</span>'` matching R1-10 role-badge requirement (`docs/stories/04_R1b_data_foundation_rest.md:128`). Sequential SQLite run: **`8/8` passed, `8` PG skipped**.
  - `tests/test_r403_persistence_and_facts.py:313-321`: Verified `event_role_review` was legitimately recorded because the test inserted two unmerged `'Alpha Assoc'` accounts without `root_domain` (ambiguous name match). Updated assertion to require the 3 crawl signals plus `'event_role_review'` with candidate `('host', 'Alpha Assoc')` (`detail` dict). Sequential SQLite run: **`4/4` passed, `4` PG skipped**.
- **Tasks 2 & 3 — Targeted Edge browser closure verification (disposable SQLite, `CRM_SOURCE_CONNECTORS=none`, `0` external requests, port `5109` stopped cleanly):**
  - Report & 14 PNGs: `C:\Users\hp\Desktop\nunify-crm\UAT_Report_R1_R5_Offline_Closure\README.md` (`UAT_Report_R4_R5_Combined/` and `UAT_Report/` untouched).
  - **Passed (automated browser):** `R4-03` (both `Metro Tech Forum` & `Midwest Medical Society` crawled via real `crawl_batch_targets` + offline fetcher; stayed `Discovered` under scoring `OFF`), `R4-08` (disconnected controls visible, `Delay 3-6s` saved, preview-first `ready`/`0` accounts vs isolated automatic `complete`/`1` account/`1` crawl queued), `R5-04` (Step 1 `linkedin_connect` + Step 2 `call` completed via real browser Log activity forms, `0` duplicates, no premature Step 3 task for `day_offset=2`), `R1-01`/`A-3` (paused + `1` stop intent + warning + hidden held task), `A-4` (`200`, no fabricated `(+0)`), `A-5` (OFF manual assign retained ON, stale round-robin preview rejected `409`, ON default excludes unscored), `A-7` (`1` queued → `0` queued / `1` skipped), `A-6` (`Client` + `Producer` `event_orgs` + `.role-pill` badge), `B-2`/`B-4` (`review` + 3 flags + `content_kind='html'` + `0` bad accounts + visible in `/source-review`).
  - **Minor new cosmetic observation:** Flat collector records in `/source-review` display `"Untitled record"` because the review list expects nested `details.event_name` (non-blocking; validation detail and flags display cleanly).
  - **Still held / unresolved (Task 4 Stakeholder Decision Register):** `A-9` (`DEF-R405-01` stage exclusions), R4-08 `D1`/`D2`/`D6`/`D7`, R5-04 timing anchor, R5-05 `PENDING_DECISIONS` (5), R5-06 §5 rules (7), `B-6` single-URL Cvent extractor priority, `E-3` `payload_json` sufficiency for non-HTML imports.
  - **Deferred (not executed):** PostgreSQL/Neon branch verification, live cron, live Apollo/HubSpot/Cvent/Directory/SMTP, production deploy, and human UAT sign-off.

---

## DEF-R505-02 Fix & Pending Source Review Visibility (`r1-r5-consolidated`)

- **Date:** 2027-01-03 (IST)
- **Branch:** `r1-r5-consolidated` (branched at `e4625c0`; `r1-r2-audit-fixes` remains untouched at `e4625c0`).
- **Root cause:** `reporting_store.py:133` called `int(row["account_id"])` on nullable `source_records.account_id` rows without filtering `WHERE r.account_id IS NOT NULL`, crashing `/overview` on Render when unlinked review rows existed.
- **Changes:** Added `WHERE r.account_id IS NOT NULL` in `_account_labels_by_breakdown("source")`, added `SqlReportingStore.pending_review_summary()` (reusing `source_records` + `ingest_sources` names, excluding `source_review_decisions` `state IN ('excluded', 'linked')`, keeping `'held'`, never swallowing SQL errors, date-filter independent), rendered **Source records awaiting review** in `templates/overview.html` (with links to `/review` and `/source-review`), updated `docs/R5-05-admin-funnel.md` §12, and added regression tests in `tests/test_r505_reporting.py`.
- **Verified offline (SQLite only):** `test_r505_reporting` **`11/11`**, `test_r201_route_permissions` **`8/8`**, `test_core_boundary` **`3/3`**.
- **Not yet executed:** Hosted PostgreSQL/Neon verification and push to `github/r1-r5-consolidated` (paused awaiting Render database isolation confirmation).



