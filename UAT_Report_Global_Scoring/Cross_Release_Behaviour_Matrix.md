# Cross-Release Global Scoring Behaviour Matrix & Safety Invariants

All releases (R1-R5) inherit one workspace-level flag: `scoring_enabled` (default `False` / `OFF`), evaluated via `crm_core.growth.scoring_is_enabled()`.

## Cross-Release Behaviour Matrix

| Release / Area | Scoring ON (`scoring_enabled = True`) | Scoring OFF (`scoring_enabled = False`, default) | Implementation |
|---|---|---|---|
| **R1-01 Suppression** | Suppressed accounts/domains/emails always blocked (`fit_satisfies = False`). | Identical - suppression always wins even over `override = 1`. | `crm_core/growth.py::fit_satisfies()` |
| **R1-02 / R1-04 / R1-09 Ingest & Data Foundation** | Imports, normalization, staging, review, and promotion operate normally. | Identical - data collection stays operational. | Unchanged; decoupled from scoring |
| **R1-06 / R1-07 Lifecycle & Classification** | Manual lifecycle stages and classification work normally; type changes can trigger recalculation on scored rows. | Manual lifecycle stages and classification work normally; `recalculate_scored_accounts()` skips scoring while OFF. | `crm_core/growth.py::score_qualification()`, `growth_store.py` |
| **R1-08 Credit Ledger** | Free `people_search` (0 charges); paid `email_unlock` charged once in `credit_ledger`. | Identical - verified 0 ledger rows on offline search. | `crm_core/growth.py::enrich_next()` |
| **R1-11 / R2-11 Assignment & Bulk / Round-Robin** | `/assignment` defaults to `qualified_unassigned`; round-robin accepts only `qualified` unassigned unsuppressed accounts (`409` on `discovered`). | `/assignment` defaults to `unassigned` (`Discovered` + `Qualified` unsuppressed); round-robin accepts `discovered` + `qualified` unsuppressed accounts. | `workflow_web.py`, `crm_core/assignment.py` |
| **R2-01..R2-08 SDR Sales Workspace** | Activities, tasks, `/today`, `/my-accounts`, account page, contact page, and RBAC work normally; scores render without `(paused)`. | Same workflows remain operational; stored scores display `(paused)` on `/assignment`, `/my-accounts`, `/accounts/<id>` header, and Qualification panel. | `workflow_web.py`, `templates/my_accounts.html`, `templates/account.html`, `templates/growth_account.html` |
| **R2-09 Daily Unlock Quota** | SDR quota enforced identically; personal quota header shown. | Identical - quota `0` blocks SDR search/unlock with `GrowthConflict`. | `crm_core/growth.py::queue_enrichment()` |
| **R2-10 / R3 Handoffs & HubSpot** | Unchanged; protected stages (`positive`, `handed_off`, `won`, `lost`) preserved. | Identical. | Independent of `scoring_enabled` |
| **R4-03 Website Qualification Crawl** | Crawl captures signals/events and triggers fit scoring when `scoring_enabled = True`. | Crawl remains operational (signals/events saved); accounts remain `Discovered` / unscored. | `crm_core/growth.py::run_website_crawl_batch()`, `growth_store.py` |
| **R4-04 Fit Scoring & Manual Overrides** | Automatic scoring, nightly recalculation, rule-edit recalculation, and bulk qualification jobs run normally; overrides preserved. | Automatic scoring/recalc paused; bulk qualification queue/retry rejected (`GrowthConflict`); manual overrides write `score = NULL` without forcing scoring; clearing override returns unowned `FIT_STAGES` to `discovered`. | `crm_core/growth.py`, `growth_store.py::_migrate_qualifications_nullable_score()` |
| **R4-05 Apollo Enrichment & Approvals** | Auto-enrichment queues `score >= auto_at` (when `auto_enabled = True`); SDR blocked below `auto_at` (`403` / `GrowthRestricted` for `40-59`, hidden button `< 40`); approval queue handles `40-59` + `override = 1`. | Auto-enrichment paused (`[]`); SDR and staff can manually queue free `people_search` on eligible unsuppressed accounts (even unscored or `< auto_at`); `override = 0` still blocks; `approve_enrichment_batch()` is null-safe on `score = None`. | `crm_core/growth.py`, `growth_store.py`, `templates/operations.html`, `templates/growth_account.html` |
| **R5 Campaigns & Saved Views** | Campaign eligibility checks unlocked/verified/unsuppressed/stage/play rules; saved `scoring_filter` persists. | Identical - explicit user-selected filters and campaign membership rules are never bypassed by scoring OFF. | `crm_core/campaign.py`, `campaigns.py` |

## Toggle Transition Verification

| Transition | Verified Result |
|---|---|
| **Queued bulk qualification job (ON) -> Toggle OFF -> Worker pass** | Moves to `state = 'failed'` with `"Paused because workspace scoring was turned OFF. Turn scoring ON and retry to resume."`; `processed = 0`, `scored = 0`, `qualified = 0`; frees active job lock so website crawls keep running; Retry button hidden and `retry_qualification_job()` rejected while OFF. |
| **Queued auto enrichment job (`auto = 1`, ON) -> Toggle OFF -> Worker pass** | Held with `state = 'blocked'` and `"Automatic score-triggered enrichment is paused while workspace scoring is OFF."`; zero provider calls or ledger postings. |
| **Queued manual enrichment job (`auto = 0`, OFF) -> Worker pass** | Executes normally through offline provider double; zero charges for `people_search`. |
| **Toggle OFF -> Toggle ON** | Flips `scoring_enabled = True` only; preserves historical scores (e.g., `55`) and override-only rows (`override = 1, score = NULL`); does not auto-launch mass scoring or paid enrichment. |

## Independent Safety Invariants (Verified in Both Modes)

- Domain, account, and email suppression (`fit_satisfies` returns `False` when `suppressed = True`, even with `override = 1`).
- Do-not-contact restrictions.
- Role-based permissions (Toggle is Admin-only; SDR gets `403` on `/operations` and `/assignment`).
- Team and ownership boundaries.
- Single `credit_ledger` integrity and SDR daily unlock quotas.
- Duplicate prevention, audit history (`qualification_settings` records `before` / `after`), account merge compatibility (`score = NULL, override = 1` merges cleanly), and soft-delete / lifecycle stage protections.
