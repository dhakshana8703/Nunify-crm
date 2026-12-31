# ADR: Workspace Scoring ON/OFF Policy (`scoring_enabled`)

**Status:** Implemented in code (pending stakeholder ratification and OFF-mode defect fixes)  
**Date recorded:** 2026-12-31  
**Workspace / Revision:** `instance/r2-consolidated-agy` (branch `r2-consolidated-agy`, baseline commit `1d6ce9c4a648bc0e9488e3faa3794705a55f0a7c`)  
**Related documents:** [Scoring Policy Investigation & Matrix](scoring-policy-investigation.md), [architecture.md](architecture.md#44-scoring-initial-tune-after-first-500-outcomes), [engineering-foundation.md](engineering-foundation.md), [r2-11-assignments.md](r2-11-assignments.md), [R4-04.md](R4-04.md)

---

## 1. Context

The Nunify Outbound CRM implements Section 4.4 Account fit scoring (`4e6f3cb`, 2026-12-18) so accounts can be prioritized and gated before Apollo enrichment spend. During R4 testing on 2026-12-30, an operator session introduced a workspace-wide master **Scoring Criteria ON/OFF** toggle (`scoring_enabled`, defaulting to `False` / OFF) to allow teams to pause automatic scoring and stage changes while onboarding data and reviewing unrecognized registration vendors.

Subsequent commits extended this toggle's behavior across `/assignment` and round-robin allocation without updating `docs/architecture.md`, `docs/engineering-foundation.md`, `docs/r2-11-assignments.md`, or `docs/R4-04.md`, and without updating `tests/test_r211_ui_acceptance.py`. That documentation drift surfaced as a failing `R2-11.1` test during consolidated R2 Initial UAT.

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

## 3. Subsequent Scoring-Toggle Decision & Provenance

| Commit | Date (IST) | Author | Summary |
|---|---|---|---|
| `4e6f3cb` | 2026-12-18 17:35 | Dhakshana Moorthy | Implemented R4-04 fit scoring, override protection, and suppression separation (always ON; no toggle). |
| `a540144` | 2026-12-30 15:13 | Dhakshana Moorthy | Added `scoring_enabled` (default `False`), Admin-only `POST /operations/scoring-toggle`, `fit_satisfies()` OFF bypass, paused automatic enrichment & nightly recalculation; updated `test_r404_fit_scoring_workflow.py`, `test_bulk_qualification.py`, `test_r403_*`, `test_r405_apollo_enrichment.py`. |
| `590af02` | 2026-12-30 17:05 | Dhakshana Moorthy | Displayed `(paused)` next to stored fit scores on `/assignment` when scoring is OFF. |
| `d2b39eb` | 2026-12-30 20:16 | Dhakshana Moorthy | Changed `/assignment` default filter to `unassigned` when OFF (vs. `qualified_unassigned` when ON); added `allow_discovered=not scoring_enabled` to `round_robin_plan()`. Updated `tests/test_bulk_assignment.py:111-114` but missed `tests/test_r211_ui_acceptance.py`. |

### Approval status (stated honestly)

- **Repository evidence:** Zero mentions of `scoring_enabled` existed in any `docs/*.md` file prior to this ADR.
- **Session artifact evidence (out-of-repo):** An engineering planning artifact (`r4_decisions_and_fix_plan.md`, 2026-12-30) records *"Decisions Confirmed by User (2026-12-30)"* for adding the master ON/OFF button defaulting to `OFF` so newly imported and crawled accounts stay `Discovered` while existing accounts and overrides stay untouched.
- **Open gaps in approval:**
  1. **No written sign-off from Goutham (product owner)** exists in the repository for departing from original R2-11.1 (`unassigned qualified accounts`), R4-04 (automatic staging), or R4-05 (score-gated enrichment).
  2. `r4_decisions_and_fix_plan.md` explicitly left **Question 2 unresolved** — whether manual contact search while scoring is OFF should allow any non-suppressed account (Option a) or require a Manager/Admin override to `Qualified` (Option b). Commit `a540144` implemented Option (a) in `fit_satisfies()` without recording a written decision.
  3. Commit `d2b39eb` extended scoring-OFF semantics to `/assignment`'s default filter (`unassigned`) and round-robin eligibility (`allow_discovered=True`) without a separate written stakeholder approval record.

---

## 4. Default Configuration

- Key: `scoring_enabled` inside the existing `workflow_settings` JSON (`DEFAULT_RULES` in `crm_core/growth.py:48` and `merged_qualification_rules()` in `crm_core/growth.py:142`).
- Default value: **`False` (OFF / paused)** — **no database schema migration** is required.
- Toggle route: Admin-only `POST /operations/scoring-toggle` (`growth_ops.py:426`), calling `toggle_scoring()` (`crm_core/growth.py:1298-1317`), audited under action `qualification_settings` with `before` and `after` values.
- Existing `qualifications` rows, historical `fit_score` values, and manual `override` values are **not mutated** when toggling ON or OFF.

---

## 5. Confirmed Scoring ON vs. OFF Semantics (Target vs. Current Code)

### When `scoring_enabled = True` (ON)
- Matches Goutham's original Section 4.4 / R2-11 / R4-04 / R4-05 semantics:
  - `score_qualification()` calculates scores from persisted evidence and transitions unowned `FIT_STAGES` (`discovered`, `qualified`, `disqualified`) using `qualified_at` (default `40`), respecting manual overrides.
  - `run_nightly_fit_recalculation()` recalculates existing scored accounts.
  - `change_qualification_rules()` recalculates all scored accounts when weights, threshold, conference terms, or platform domains change.
  - `fit_satisfies()` requires `override == 1` or (`override is None` and `score >= qualified_at`).
  - `queue_eligible_auto_searches()` queues free Apollo `people_search` jobs at `score >= auto_at` (`60+`) when `auto_enabled` is also ON, bounded by `daily_auto_budget`.
  - `/assignment` defaults to `qualified_unassigned` (`Qualified and unassigned`) and `round_robin_plan()` accepts only `qualified` unassigned unsuppressed accounts.
  - Stored fit scores render without `(paused)`.

### When `scoring_enabled = False` (OFF — current default)
- Intended core semantics (from `a540144` / `590af02` / `d2b39eb`, subject to Goutham ratification):
  - `score_qualification()` returns `None` unless `force=True` — newly imported and crawled accounts remain `Discovered`.
  - `run_nightly_fit_recalculation()` returns `None` (no-op).
  - `change_qualification_rules()` saves config and increments `rules_version` without triggering `recalculate_all_scored()`.
  - `queue_eligible_auto_searches()` returns `[]` even if `auto_enabled=True`.
  - `/assignment` defaults to `unassigned` (`Discovered` + `Qualified` unassigned, unsuppressed accounts); explicit `?filter=qualified_unassigned` still works.
  - `round_robin_plan()` runs with `allow_discovered=True` (allows `discovered` and `qualified` unassigned, unsuppressed accounts).
  - Existing stored scores remain visible with `(paused)` on `/assignment`.
  - Manual overrides remain untouched.
- **Confirmed implementation defects in OFF mode** (see [scoring-policy-investigation.md](scoring-policy-investigation.md#7-confirmed-implementation-defects-vs-outdated-tests)):
  1. `queue_qualification_job()` + `run_qualification_batch()` (`crm_core/growth.py:455-465`, `795-805`) promotes unscored `Discovered` accounts straight to `qualified` with `score = NULL` while scoring is OFF (reproduced on disposable SQLite).
  2. `approve_enrichment_batch()` (`crm_core/growth.py:1011`) raises `TypeError: 'NoneType' object is not subscriptable` when approving an unscored account while OFF (reproduced on disposable SQLite).
  3. UI/server mismatch on previously scored `< auto_at` accounts when OFF: `templates/growth_account.html:104` renders the contact-search button to an SDR, but `queue_enrichment()` (`crm_core/growth.py:875-877`) rejects with `GrowthRestricted` / `403` (reproduced on disposable SQLite).
  4. `templates/growth_account.html:19-25` still displays `"Automatic stage: Qualified"` / `"Automatic stage: Disqualified (Low fit)"` without a `(paused)` note when OFF.
  5. `templates/operations.html:270-271` states *"Manual approvals apply to overridden accounts below {{ config.auto_at }}."* while `growth_store.py:1396-1425` still queries both `override = 1` and `override IS NULL AND score >= qualified_at` rows.
  6. `set_qualification_override()` (`crm_core/growth.py:391-393`) calls `score_qualification(..., force=True)` on unscored accounts even while scoring is OFF (writes a `qualifications` row; confirm whether intended).

---

## 6. Affected Modules

- **Core:** `crm_core/growth.py`, `crm_core/assignment.py`, `crm_core/fit_scoring.py`, `crm_core/campaign.py` (`scoring_filter` saved-view key only; eligibility does not check `scoring_enabled`)
- **Web / Operations:** `growth_ops.py`, `workflow_web.py`, `campaigns.py` (`view_scoring_filter` persistence only)
- **Persistence:** `growth_store.py` (`rules()`, `save_rules()`, `recalculate_all_scored()`, `nightly_recalculation_targets()`, `auto_enrichment_candidates()`, `enrichment_approval_candidates()`, `source_funnel()`)
- **Templates:** `templates/operations.html`, `templates/assignment.html`, `templates/growth_account.html`
- **Tests:** `tests/test_r4_decisions_and_fixes.py`, `tests/test_r4_ux_polish.py`, `tests/test_bulk_assignment.py`, `tests/test_r404_fit_scoring_workflow.py`, `tests/test_bulk_qualification.py`, `tests/test_r405_apollo_enrichment.py`, `tests/test_r403_crawl_workflow_integration.py`, `tests/test_r403_persistence_and_facts.py`, `tests/test_r211_ui_acceptance.py` *(outdated — missed by `d2b39eb`)*

---

## 7. Engineering Invariants (Independent of `scoring_enabled`)

Verified by code inspection and disposable SQLite probes:

1. **Suppression always wins:** `fit_satisfies()` returns `False` whenever `suppressed=True` (`crm_core/growth.py:270-271`), regardless of `scoring_enabled` or `override == 1`. `approve_enrichment_batch()`, `queue_enrichment()`, `enrich_next()`, `round_robin_plan()`, `assign_account()`, and `/assignment` default pool all enforce suppression independently.
2. **RBAC & account scope unchanged:** Toggling scoring is Admin-only (`require_admin(user)`). SDRs receive `403` on `/assignment` in both scoring modes. Managers retain team-scoped visibility only.
3. **Ownership, merges, and soft-delete unchanged:** `crm_core/assignment.py` preserves revisions, stale-preview checks, assignment history periods, and ownership inheritance; `account_merge_store.py` and suppression metadata modules have zero references to `scoring_enabled`.
4. **Credit ledger & daily unlock quota unchanged:** `people_search` remains free (zero `credit_ledger` charge rows and excluded from `credit_usage()`), while `email_unlock` remains gated by the SDR daily quota and single `credit_ledger` in both modes.

---

## 8. Known Limitations

- `scoring_enabled` is a single workspace-wide boolean (not per-source or per-team).
- Turning scoring back `ON` does **not** retroactively score unscored accounts automatically unless a qualification batch is queued or evidence changes / crawl re-runs; `nightly_recalculation_targets()` selects only accounts already present in `qualifications`.
- Existing `scoring_filter` saved-view keys persist across reloads, and `/assignment` retains `?filter=qualified_unassigned` when explicitly requested, even in OFF mode.

---

## 9. Testing Requirements

- Any test asserting **original automatic scoring, `qualified_unassigned` default pool, `round_robin_plan` qualified-only rejection, or auto-enrichment** must explicitly set `scoring_enabled = True` in fixture setup rather than relying on `DEFAULT_RULES`.
- Every scoring-dependent workflow must also carry dedicated OFF-mode regression tests (including suppression independence, batch qualification guard, `approve_enrichment_batch` on unscored accounts, and SDR `queue_enrichment` UI/server parity once Decision #2 below is resolved).
- Do not modify original Goutham acceptance criteria to mask OFF-mode regressions.

---

## 10. Unresolved Decisions Requiring Product Owner (Goutham) Confirmation

1. **Default toggle state & R2-11.1 default pool:** Confirm whether `scoring_enabled` should default to `OFF` in new/pilot workspaces and whether `/assignment` defaulting to `unassigned` (showing `Discovered` + `Qualified`) and allowing `Discovered` in round-robin while OFF is approved.
2. **Manual enrichment while scoring is OFF (`r4_decisions_and_fix_plan.md` Question 2):** Choose:
   - **(a)** Allow Admin/Manager (and SDR on owned accounts) to queue manual contact search on any non-suppressed account regardless of score (including previously scored `< auto_at` accounts), keeping `auto_enabled` paused; **or**
   - **(b)** Lock manual contact search until a Manager/Admin explicitly overrides the account to `Qualified`.
3. **Manual override on unscored account while OFF:** Confirm whether `set_qualification_override()` should keep calling `score_qualification(..., force=True)` (computing and storing a score row) or store only the override without writing a score while scoring is paused.
4. **Batch qualification job while OFF:** Confirm whether `queue_qualification_job()` should reject/no-op with a clear message when `scoring_enabled = False`, rather than running against `fit_satisfies()`.
