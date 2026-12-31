# Consolidated R1 Implementation Tracker (`r1-consolidated-agy`)

**Frozen UAT candidate chain:** `crm-test` `d2b39eb` -> Codex snapshot `05b3d55` -> `8dfcbf3` -> Batch 1 `ab2b5c0` -> Batch 2+3 `b61cc7b` -> **final local corrections commit (UAT candidate frozen at HEAD)**.  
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
| **R1-04** (`6` ACs) | `.1`–`.5` | **Awaiting PG verification** *(partial on inline non-date edit)* | Shared 6-rule `event_extraction_flags()` wired into `_process_saved` (Cvent), `_process_intake` (external API), AND `_process_file_upload` (file uploads carrying event fields, checking `raw` + `payload`). `source_run_rows.deleted_at` soft-delete wired on `excluded` while retaining evidence & blocking replay (`test_r1_goal_completion`, `test_r1_batch1_integrations`). **Remaining:** inline editing of non-date fields on linked records; PG schema verification. |
| **R1-04** | `.6` | **Historical evidence required** | Exact two prototype records (`liachaptercommunications`, `Sep 2026 -> Sep 2031`) absent from the 542-event snapshot. |
| **R1-05** (`4` ACs) | `.1`, `.2`, `.3` | **Locally verified** | `Nunify Outbound`, `Accounts`, `Events`, `Sources`, `Event page contact`, source-neutral DB tables verified. |
| **R1-05** | `.4` | **Awaiting live provider verification** | Offline Cvent staging verified; live Cvent scraping disabled by default (`collector_state.enabled = False`). |
| **R1-06** (`7` ACs) | `.1`, `.2`, `.4`–`.7` | **Locally verified** | 12 `ACCOUNT_STAGES` (`assigned`, `nurture`, `won`, `lost` preserved), DB stage trigger, core facts, trailing-12m `events_per_year`, roster `0` events, unlinked `unknown`, Manager `403` (`test_r1_goal_completion`). |
| **R1-06** | `.3` | **Historical evidence required** | Verified legacy Cvent allocations and approved SDR crosswalk needed. |
| **R1-07** (`7` ACs) | `.1`, `.2`, `.3`, `.5`, `.7` | **Locally verified** | All 8 rules, manual lock, editable lists, `.edu` auto-classify on ingest, unmatched Apollo industry -> `low` review. |
| **R1-07** | `.4` | **Locally verified** | `pending_review()` hides suppressed accounts by default (`test_r1_batch1_integrations`); `/source-review` link displays live `({N} pending)` low-confidence count (`test_r1_goal_completion`). |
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
| **R1-13** (`10` ACs) | `.1`–`.9` | **Awaiting PG verification** (+ **live collectors/SMTP**) | `collector_store.collector_state()` now safely defaults `enabled=False` (live scraping disabled until explicitly enabled). Weekly built-in Cvent schedule connects cleanly through `source_runs.save_schedule` -> `process_next` -> advances `next_run_at` by 7 days (`test_r1_goal_completion`). Incremental cursors, full refresh, `new`/`changed`/`unchanged`, 3-run `gone`, `<30%` low-yield & `zero_records` alerts via `SourceAlertPort`, global Admin alert banner, `4-9m` event-triggered owner tasks, and `/sources` controls (`test_r1_batch2_batch3`). **Note:** `05b3d55` tightened `_observe_yield()` to require strictly 5 prior runs (`len(totals) == 5`), which causes legacy `tests/test_source_scheduling.py::test_reappearing_export_recovers_automatically_and_low_yield_is_visible` (1 prior run) to fail; preserved as-is for stakeholder confirmation. |
| **R1-13** | `.10` | **Awaiting live provider verification** (+ **Business approval**) | Built-in live weekly Cvent scraping, live console, and single-URL extractor require authorization & Directory/Cvent access decisions (`R4-08 D1/D2/D6/D7`). |

## Verified test evidence in `instance/r1-consolidated-agy` (SQLite only; `CRM_TEST_POSTGRES_URL` unset)
- **Final local corrections:** `test_r1_goal_completion` (`7/7` passed) + `test_r1_batch2_batch3` (`5/5` passed) = **`12/12` OK** (21.375s).
- **Adjacent regression run (`task-3181`):** `test_r1_batch1_integrations` (`5/5`), `test_r1_batch2_batch3` (`5/5`), `test_core_boundary` (`3/3`), `test_r201_route_permissions` (`8/8`), `test_r102_merge` + `test_r102_normalization` (`12/12`), `test_sources` (SQLite subset passed, 25 PG skipped across suite); **1 known pre-existing divergence from `05b3d55`:** `test_source_scheduling.py:209` (expects `low_yield` after 1 prior run vs. `len(totals) == 5`).
- **External / unrun:** PostgreSQL 17/Neon automated tests (`CRM_TEST_POSTGRES_URL` unset), live Apollo, live HubSpot, live sequencer stop delivery, live SMTP Admin emails, live Cvent/Directory scraping, and historical data backfills.
