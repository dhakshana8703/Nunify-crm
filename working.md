# Consolidated R1 Implementation Tracker (`r1-consolidated-agy`)

**Baseline:** `crm-test` `d2b39eb` -> Codex snapshot `05b3d55` -> Antigravity slice `8dfcbf3` -> Batch 1 `ab2b5c0` -> Batch 2 + Batch 3 (current commit).  
**Isolated workspace:** `instance/r1-consolidated-agy` (branch `r1-consolidated-agy`).  
**Untouched:** `instance/r1-consolidated` (Codex original), `instance/r4-fixes-and-batch1` (`crm-test`), `crm-pilot`, `crm-demo`, root workspace.  
**Historical UAT baseline preserved (77 criteria):** `34 PASS`, `29 PARTIAL`, `9 FAIL`, `5 BLOCKED`, `0 NOT TESTED`.

> **Honest status rule:** Every status below reflects actual integrated runtime evidence on SQLite (`CRM_TEST_POSTGRES_URL` unset here, zero live Apollo/HubSpot/sequencer/SMTP/scraping calls). Do **not** treat isolated unit tests or SQLite-only runs as PostgreSQL or live-provider sign-off.

## Status legend
1. **Locally verified** — end-to-end SQLite/Flask/worker/double integration verified in this branch.
2. **Awaiting PG verification** — new schema/query implemented & SQLite-verified; needs disposable PostgreSQL/Neon run (`CRM_TEST_POSTGRES_URL` unset).
3. **Awaiting live provider verification** — implemented with offline provider doubles; requires authorized live credentials/portal/SMTP/scraper.
4. **Partially implemented** — local slice wired, remaining sub-requirement documented explicitly.
5. **Historical evidence required** — blocked strictly on authoritative exports/receipts/snapshots.
6. **Business approval required** — requires stakeholder decision before changing behavior/data.

---

## Release 1a & 1b — 77-Criteria Consolidated Tracker

| Story | Original Criteria | Current Status | Key Integrated Evidence & Remaining Dependency |
| --- | --- | --- | --- |
| **R1-01** (`6` ACs) | `.1`, `.2`, `.3`, `.5`, `.6` | **Locally verified** *(re-run PG after merge)* | Subdomain/IDN/CSV rollback/overlap precedence verified in R1 audit; independent manual + HubSpot suppression creation/removal order verified both ways (`test_r1_batch2_batch3`). |
| **R1-01** | `.4` | **Awaiting live provider verification** (+ **Awaiting PG**) | Local campaign pause, reactivation `403`, held task hiding, AND atomic `sequencer_stop_intents` enqueue + `process_stop_intents()` retry/skip/send verified with offline `SequencerAdapter` double (`test_r1_batch2_batch3`). **Needs:** verified external contact IDs & live sequencer stop proof + activation approval. |
| **R1-02** (`7` ACs) | `.1`–`.7` | **Locally verified** | Existing identity/merge architecture preserved; `account_sources` repoint now preserves `source_record_url` & `last_seen`. `test_r102_merge` + `test_r102_normalization` passed (`12/12`). Historical merge apply requires authorization. |
| **R1-03** (`4` ACs) | `.1`, `.2`, `.4` | **Locally verified** | `account_name_changed` and `account_name_source_recorded` now project into `audit_log` & `/audit-log` (`test_r1_slice1`). |
| **R1-03** | `.3` | **Historical evidence required** | Authoritative historical company names & verified source IDs needed before backfill apply. |
| **R1-04** (`6` ACs) | `.1`–`.5` | **Locally verified** *(partial on `.4` inline editing)* | Shared 6-rule `event_extraction_flags()` wired into **both** `_process_saved` (Cvent) and `_process_intake` (external API runs), persisting `validation_flags` and revalidating corrections (`test_r1_batch1_integrations`, `test_r104_extraction_validation`). **Remaining:** structured editing of non-date fields on linked records; confirm `excluded` vs. `deleted_at` soft-delete. |
| **R1-04** | `.6` | **Historical evidence required** | Exact two prototype records (`liachaptercommunications`, `Sep 2026 -> Sep 2031`) absent from the 542-event snapshot. |
| **R1-05** (`4` ACs) | `.1`, `.2`, `.3` | **Locally verified** | `Nunify Outbound`, `Accounts`, `Events`, `Sources`, `Event page contact`, source-neutral DB tables verified. |
| **R1-05** | `.4` | **Awaiting live provider verification** | Offline Cvent staging verified; live Cvent scraping paused / requires authorization. |
| **R1-06** (`7` ACs) | `.1`, `.2`, `.4`–`.7` | **Locally verified** *(note `.2` stage naming)* | Core facts, trailing-12m `events_per_year`, roster `0` events, unlinked `unknown`, Manager `403`. **Business approval:** align 12 app stages (`won`, `assigned`, `nurture`) vs. 10 spec stages (`customer`). |
| **R1-06** | `.3` | **Historical evidence required** | Verified legacy Cvent allocations and approved SDR crosswalk needed. |
| **R1-07** (`7` ACs) | `.1`, `.2`, `.3`, `.5`, `.7` | **Locally verified** | All 8 rules, manual lock, editable lists, `.edu` auto-classify on ingest, unmatched Apollo industry → `low` review. |
| **R1-07** | `.4` | **Locally verified** *(queue placement note)* | `pending_review()` hides suppressed accounts by default (`test_r1_batch1_integrations`). Queue still resides on `/account-classification` (linked from `/source-review`). |
| **R1-07** | `.6` | **Historical evidence required** | Accepted historical account population needed before backfill apply. |
| **R1-08** (`5` ACs) | `.1`, `.3`, `.5` | **Locally verified** *(policy note on `.5`)* | All 5 action types, fractional decimals, offline exclusion, `/api/credits/daily`. Manager is scoped to `ACTIVE_SDR_TEAM` (`docs/r1-08-credit-ledger.md` wording should confirm team scope). |
| **R1-08** | `.2` | **Awaiting live provider verification** | Uncertain paid `email_unlock` timeout holds `reconciliation_required=1` with **1** call and **0** duplicate charges (`test_r1_batch2_batch3`). Live Apollo receipts require separate authorization. |
| **R1-08** | `.4` | **Historical evidence required** | Approved historical Apollo charge export, statement cutoff, and user crosswalk. |
| **R1-09** (`5` ACs) | `.1`, `.2`, `.4`, `.5` | **Awaiting PG verification** | `raw_pages` table (SHA-256), `source_runs` metrics (`pages_fetched`, `accounts_new`, `accounts_merged`, `errors`), and `account_sources.source_record_url`/`last_seen` wired into `_process_saved`, `_process_intake`, `ingest_store.py`, and preserved in `account_merge_store.py` (`test_r1_batch1_integrations`). Cvent inline yield summary live on `/sources`. **Remaining:** legacy live console / single-URL extractor (`R1-09.5` / `R1-13.10`). |
| **R1-09** | `.3` | **Historical evidence required** | Live Neon backfill of existing accounts into `account_sources` not executed. |
| **R1-10** (`5` ACs) | `.1`, `.3`, `.4`, `.5` | **Locally verified** *(partial on review UI)* | `detect_event_roles()` wired directly into `growth_store.py::_link_detected_event_roles()`: links corroborated `producer`/`client`/`sponsor`/`host` by `root_domain` / unambiguous name, never creates venue/speculative accounts, logs ambiguous candidates to `account_signals('event_role_review')` (`test_r1_batch1_integrations`). Styled `.role-pill` badges on account page. |
| **R1-10** | `.2` | **Historical evidence required** | Legacy Neon event-host backfill unverified. |
| **R1-11** (`6` ACs) | `.1`–`.6` | **Awaiting PG verification** | `Platform` column, default `fit_score desc, next_event asc`, `Events/yr`, `Members`, `Leads unlocked / total`, bulk `nurture`/`disqualified`/`enrich` (respecting suppression & `PROTECTED_STAGES`), global `/events` (`upcoming`/`past`, AE `403`), AND full 13-filter `sales_views.filters_json` save & restore on `/assignment?view=<id>` (`test_r1_batch1_integrations`). |
| **R1-12** (`5` ACs) | `.1`–`.5` | **Awaiting PG verification** (+ **live Apollo**) | Additive `personas` table + `people.persona_id` auto-mapping, Admin CRUD UI on `/operations`, AND `SqlPersonaStore` + `persona_search_filters()` wired directly into `crm_core/growth.py` & `apollo_provider.py` (`person_titles[]`, `person_seniorities[]`, `person_departments[]`, `Unknown -> Corporate`) verified via offline Apollo transport double (`test_r1_batch1_integrations`). |
| **R1-13** (`10` ACs) | `.1`, `.2`, `.3`, `.4`, `.5`, `.6`, `.7`, `.8`, `.9` | **Awaiting PG verification** (+ **live collectors/SMTP**) | `crm_core/collector_runner.py` + `collector_store.py` wired for incremental cursors, manual full refresh, `new`/`changed`/`unchanged` hash deltas, 3-run `gone` detection (no account deletion), `zero_records` / `<30%` low-yield health alerts dispatching via `SourceAlertPort` (offline `RecordingAlertSink`), global Admin in-app alert banner, `4-9m` event-triggered owner tasks (`source-event:{account_id}:{event_date}`, idempotent, skips suppressed), and `/sources` `Enable/Disable`, `Full refresh`, `Stop`, `Resume` buttons (`test_r1_batch2_batch3`). |
| **R1-13** | `.10` | **Awaiting live provider verification** (+ **Business approval**) | Built-in live weekly Cvent scraping, live console, and single-URL extractor require authorization & Directory/Cvent access decisions (`R4-08 D1/D2/D6/D7`). |

## Verified test evidence in `instance/r1-consolidated-agy` (SQLite only; `CRM_TEST_POSTGRES_URL` unset)
- **Batch 1** (`ab2b5c0`): `test_r1_batch1_integrations` (`5/5` passed), `test_r1_slice1` + `test_r1_slices_2_3_4` + `test_core_boundary` + `test_r405_apollo_enrichment` + `test_r502_campaigns_plays` + `test_source_connector_lifecycle` (`33/33` SQLite passed, `7` PG skipped).
- **Batch 2 + Batch 3 + R1-02 regressions:** `test_r1_batch2_batch3` (`5/5` passed), `test_r102_merge` + `test_r102_normalization` (`12/12` passed — `17/17` OK), `test_core_boundary` + `test_r201_route_permissions` + `test_r304_sync_store` + `test_r108_ui_apollo` (`53/53` SQLite passed, `21` PG skipped).
- **External / unrun:** PostgreSQL 17/Neon automated tests (`CRM_TEST_POSTGRES_URL` unset), live Apollo, live HubSpot, live sequencer stop delivery, live SMTP Admin emails, live Cvent/Directory scraping, and historical data backfills.
