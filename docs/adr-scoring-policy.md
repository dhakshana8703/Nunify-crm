# ADR: Global Workspace Scoring ON/OFF Policy (`scoring_enabled`)

**Status:** Approved (subsequent stakeholder confirmation reported by the project developer on 2026-12-31) - implementing on branch `global-scoring-policy`  
**Date recorded:** 2026-12-31  
**Workspace / Baseline:** `instance/global-scoring-policy` (branch `global-scoring-policy`, starting commit `360b1296f11155e6c33f2f445defb6fa94a9b6d6`)  
**Related documents:** [Scoring Policy Investigation & Matrix](scoring-policy-investigation.md), [architecture.md](architecture.md#44-scoring-initial-tune-after-first-500-outcomes), [engineering-foundation.md](engineering-foundation.md), [r2-11-assignments.md](r2-11-assignments.md), [R4-04.md](R4-04.md), [R4-03.md](R4-03.md), [r1-08-credit-ledger.md](r1-08-credit-ledger.md), [r2-06-my-accounts.md](r2-06-my-accounts.md), [r2-07-account-page.md](r2-07-account-page.md), [r2-09-unlock-quota.md](r2-09-unlock-quota.md)

---

## 1. Context

The Nunify Outbound CRM implements Section 4.4 Account fit scoring (`4e6f3cb`, 2026-12-18) so accounts can be prioritized and gated before Apollo enrichment spend. During R4 testing on 2026-12-30, commits `a540144`, `590af02`, and `d2b39eb` introduced a workspace-wide `scoring_enabled` master toggle (defaulting to `False` / OFF).

This ADR establishes the **single global scoring policy** across R1, R2, R3, R4, and R5. No separate R2 scoring toggle, R4 scoring toggle, persona-specific switch, or duplicate configuration key is permitted.

---

## 2. Original Product Requirements (Preserved Verbatim)

Original requirements in `docs/stories/` and `docs/architecture.md` do **not** define a workspace-level scoring toggle:

- **`docs/architecture.md` §4.4:** *"Qualified threshold: 40. Enrich automatically at 60+; 40-59 on admin approval."*
- **`docs/stories/03_R2b_sdr_completion.md` (R2-11.1):** *"Left: unassigned qualified accounts (filters as Accounts list)"*
- **`docs/stories/06_R4_associations_source.md` (R4-04):**
  - *"Scoring weights stored in config (editable by admin), seeded from architecture doc section 4.4"*
  - *"Score recomputed when signals change and nightly (timing points change as dates approach)"*
  - *"Score breakdown visible on the account page (which signals contributed how many points)"*
  - *"Stage set automatically: score >= 40 -> Qualified; < 40 -> Disqualified (reason: low fit), unless a manager has overridden"*
- **`docs/stories/06_R4_associations_source.md` (R4-05):**
  - *"Score >= 60: queued for Apollo enrichment automatically using association personas"*
  - *"Score 40-59: appear in an 'Approve enrichment' list for manager / admin with bulk approve"*

Original story files under `docs/stories/` remain untouched.

---

## 3. Decision Provenance

| Commit / Record | Date (IST) | Source | Summary |
|---|---|---|---|
| `4e6f3cb` | 2026-12-18 17:35 | Dhakshana Moorthy | Implemented R4-04 fit scoring, override protection, and suppression separation (always ON; no toggle). |
| `a540144` | 2026-12-30 15:13 | Dhakshana Moorthy | Added `scoring_enabled` (default `False`), Admin-only `POST /operations/scoring-toggle`, paused auto-enrichment & nightly recalc. |
| `590af02` | 2026-12-30 17:05 | Dhakshana Moorthy | Displayed `(paused)` next to stored fit scores on `/assignment` when scoring is OFF. |
| `d2b39eb` | 2026-12-30 20:16 | Dhakshana Moorthy | Changed `/assignment` default filter to `unassigned` when OFF (vs. `qualified_unassigned` when ON); enabled `allow_discovered=not scoring_enabled` in `round_robin_plan()`. |
| Stakeholder confirmation | 2026-12-31 | Reported by project developer | Project developer confirms that Goutham (Director of Sales) agrees with the operating model in §4 below. No separate written approval document, meeting record, or verbatim quotation is stored in this repository. |

---

## 4. Confirmed Global Scoring Policy

One authoritative workspace-level flag controls scoring across the entire CRM:

- **Configuration key:** `scoring_enabled` inside `workflow_settings` JSON (`DEFAULT_RULES` in `crm_core/growth.py`).
- **Default value:** `False` (`OFF` / paused).
- **Single core helper:** `scoring_is_enabled(config)` in `crm_core/growth.py` (consumed by core use cases, worker handlers, routes, and read models).
- **Toggle endpoint:** Admin-only `POST /operations/scoring-toggle` (`growth_ops.py`) calling `toggle_scoring()`, audited as `qualification_settings` with `before` and `after`.

### 4.1 When `scoring_enabled = True` (ON)
Restores the documented scoring-based rules:
- Automatic fit scoring runs on evidence change, qualification batches, and nightly recalculation for already-scored accounts.
- Rule edits increment `rules_version` and recalculate existing scored accounts.
- Unowned accounts in `FIT_STAGES` (`discovered`, `qualified`, `disqualified`) transition automatically using `qualified_at` (default `40`), honoring manual overrides.
- `/assignment` defaults to `qualified_unassigned` (`Qualified and unassigned`), and round-robin accepts only `qualified` unassigned unsuppressed accounts.
- `fit_satisfies()` requires `override == 1` or (`override is None` and `score >= qualified_at`).
- SDRs require Manager approval for manual contact search when `score < auto_at` (`60`), and `auto_enabled` queues free Apollo `people_search` jobs for `score >= auto_at` within `daily_auto_budget`.
- Stored scores render without `(paused)`.

### 4.2 When `scoring_enabled = False` (OFF - default)
- **Data collection stays operational:** imports, source collection, website crawling, event discovery, normalization, and evidence capture continue normally.
- **Automatic scoring paused:** `score_qualification()` (unless `force=True`), `run_nightly_fit_recalculation()`, `change_qualification_rules()` recalculation, and `recalculate_scored_accounts()` do not calculate new scores or mutate existing scores. Existing `qualifications` rows keep their stored integer scores, breakdowns, and audit history.
- **Automatic qualification paused:** unscored `Discovered` accounts are never auto-promoted to `Qualified` or auto-disqualified because scoring is OFF.
- **Manual qualification without forced scoring:** authorized staff can record manual `Qualified` / `Disqualified` overrides on unscored accounts without forcing automatic scoring; `qualifications.score` is nullable so override-only rows store `score = NULL` (no fake `0`), preserve overrides across later ON toggles, and are excluded from `source_funnel` `"scored"` counts. Clearing an override (`decision = 'auto'`) while OFF returns an unowned account in `FIT_STAGES` to `discovered`.
- **Assignment without fit score:** Managers and Admins can assign eligible `Discovered` and `Qualified` unassigned unsuppressed accounts across manual, bulk, and round-robin workflows. `/assignment` defaults to `unassigned` (explicit `?filter=qualified_unassigned` remains available).
- **Manual contact search without fit score:** authorized users (Admin, Manager, and SDR on owned/covered accounts) can manually queue free `people_search` on eligible unsuppressed accounts even if unscored or previously scored below `auto_at`, unless explicitly overridden `Disqualified` (`override = 0`).
- **Automatic score-triggered enrichment paused:** `queue_eligible_auto_searches()` returns `[]` even if `auto_enabled = True`, and previously queued `auto = 1` credit jobs are held (`blocked`) by `enrich_next()` rather than dispatched.
- **Sales workflows unchanged:** outreach, activities, tasks, follow-ups, handoffs, campaigns, and `/today` continue normally; explicit campaign membership rules remain enforced.
- **Paused labels consistent:** `/assignment`, the Account page Qualification card, and `/operations` clearly indicate scoring is paused (`OFF`) without showing misleading automatic-stage messages.

---

## 5. ADR Q1-Q4 Resolutions

| Question | Resolution | Engineering Consequence |
|---|---|---|
| **Q1** Default toggle state & `/assignment` / round-robin pool | **Confirmed:** keep `scoring_enabled = False` default; while OFF, `/assignment` defaults to `unassigned` (`Discovered` + `Qualified` unsuppressed) and round-robin allows `Discovered` + `Qualified` unsuppressed. | `workflow_web.py` reuses `scoring_is_enabled()`; `tests/test_r211_ui_acceptance.py` updated to set `scoring_enabled = True` for the original ON-mode contract, plus new OFF-mode regressions. |
| **Q2** Manual enrichment while OFF | **Confirmed Option (a):** authorized users (incl. SDRs on owned accounts) may manually search contacts on eligible unsuppressed accounts regardless of missing or `< auto_at` fit score; `auto_enabled` stays paused. | `queue_enrichment()` checks `scoring_is_enabled(config)` before applying the SDR `< auto_at` approval gate, aligning backend and `templates/growth_account.html`. `approve_enrichment_batch()` handles `score = None`. |
| **Q3** Manual override on unscored account while OFF | **Confirmed:** manual qualification must not force automatic scoring while OFF. | `qualifications.score` made nullable (additive, idempotent SQLite rebuild + PostgreSQL `ALTER TABLE ... DROP NOT NULL`). `set_qualification_override()` writes override-only rows (`score = NULL`) when unscored and OFF; existing scores remain untouched. |
| **Q4** Bulk qualification jobs while OFF | **Confirmed:** reject/no-op batch qualification while scoring is OFF; never auto-promote unscored accounts. | `queue_qualification_job()` and `retry_qualification_job()` raise `GrowthConflict` when OFF. `run_qualification_batch()` checks live `store.rules()` (not stale `job["config"]`). |

---

## 6. Toggle Transitions & Queued Background Jobs

| Scenario | Behavior | Why |
|---|---|---|
| **Queued qualification job (`state = queued/running`), then toggle OFF** | `run_qualification_batch()` reads live `scoring_enabled`, stops before scoring/staging, and moves the job to `state = 'failed'` with `"Paused because workspace scoring was turned OFF. Turn scoring ON and retry to resume."` preserving `last_account_id` cursor and history. | Never silently deletes work; does not promote unscored accounts; frees `qualification_jobs_one_active` so website crawls keep running while scoring is OFF. |
| **Retry failed qualification job while OFF** | `retry_qualification_job()` raises `GrowthConflict`; job row and cursor remain intact. | Prevents re-entering active state while paused. |
| **Queued auto enrichment job (`auto = 1`), then toggle OFF** | `enrich_next()` checks live `scoring_enabled` before claiming/calling the provider and marks the job `state = 'blocked'` with `"Automatic score-triggered enrichment is paused while workspace scoring is OFF."` | Enforces policy at execution time as well as scheduling time; zero provider calls or charges. |
| **Queued manual enrichment job (`auto = 0`), then toggle OFF** | Proceeds normally subject to authorization, suppression, verified domain, manual disqualification override (`override == 0`), and credit quota/ledger. | Honors confirmed manual workflow policy. |
| **In-progress provider call during toggle OFF** | Existing lease/settlement guarantees finish recording confirmed outcome and any confirmed charge exactly once; subsequent jobs observe the new OFF setting. | Preserves exactly-once ledger integrity (`R1-08`). |
| **Switching OFF -> ON again** | Flips `scoring_enabled = True` only. Does **not** automatically launch mass scoring or paid enrichment. Existing scores and manual overrides remain untouched. | Avoids surprise load or credit spend; Admin explicitly runs Bulk Qualification or lets normal nightly/evidence triggers run. |

---

## 7. Independent Safety Invariants (Both Modes)

In both ON and OFF modes, scoring never bypasses:
- Domain, account, and email suppression (`fit_satisfies()` returns `False` when `suppressed=True` even if `override=1`).
- Do-not-contact restrictions.
- Role-based permissions (`Admin`-only toggle; SDR `403` on `/assignment` and staff routes).
- Team and ownership boundaries (including active coverage checks).
- Single credit ledger integrity and daily SDR unlock quotas (`people_search` remains free; `email_unlock` remains paid/quota-gated).
- Existing approval requirements when scoring is ON and explicit disqualification overrides (`override = 0`) in both modes.
- Duplicate prevention, audit history, account merge integrity, and lifecycle protections (`positive`, `handed_off`, `won`, `lost`).

---

## 8. Affected Modules & Unresolved Non-Core Dependencies

- **Core:** `crm_core/growth.py`, `crm_core/assignment.py`, `crm_core/account_profile.py`, `crm_core/account_merge.py`, `crm_core/campaign.py` *(saved-view filter key `scoring_filter` only; enrollment ignores `scoring_enabled`)*
- **Persistence:** `growth_store.py`, `account_merge_store.py` *(nullable `score`)*, `account_classification_store.py` *(checks `scoring_is_enabled` indirectly via `score_qualification` + `q.score IS NOT NULL`)*
- **Adapters / Worker / Web:** `growth_ops.py`, `workflow_web.py`, `worker.py`, `campaigns.py` *(`view_scoring_filter` persistence only)*
- **Templates:** `templates/operations.html`, `templates/assignment.html`, `templates/growth_account.html`
- **Known operational limitation:** `nightly_recalculation_targets()` selects accounts in `qualifications` with `score IS NOT NULL`; override-only rows created while OFF remain `score = NULL` until an Admin runs Bulk Qualification (when ON) or a crawl/evidence recalculation runs while ON.
- **Campaign / saved views note:** `matches_view()` and campaign `eligibility_reason()` do not depend on `scoring_enabled`; user-saved `scoring_filter`, `score_min`, and `score_max` filters remain explicit user choices.
- **Excluded from this ADR:** Unrelated R2 fixes (`R2-02.4` legacy migration, `R2-03.3` activity dialog URL, `R2-05.2` agenda fixture, `R2-11.5` assignment-history fixture) remain tracked separately.
