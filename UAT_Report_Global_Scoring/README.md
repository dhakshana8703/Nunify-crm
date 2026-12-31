# Global CRM Scoring ON/OFF Foundation - Verification & Handover Package

**Branch:** `global-scoring-policy`
**Worktree:** `C:\Users\hp\Desktop\nunify-crm\instance\global-scoring-policy`
**Starting commit:** `360b1296f11155e6c33f2f445defb6fa94a9b6d6` (from `r2-consolidated-agy`)
**Environment:** Disposable SQLite + headless Microsoft Edge (`1280x800`) + Playwright + offline provider doubles (zero live Apollo, HubSpot, SMTP, or hosted DB writes).

## Confirmed Global Scoring Policy

- **Provenance:** On 2026-12-31, the project developer reported that Goutham (Director of Sales) agrees with this operating model. No written sign-off document, meeting record, or direct quotation is fabricated or stored in the repo.
- **Single source of truth:** Workspace-level `scoring_enabled` in `workflow_settings` JSON (default `False` / `OFF`), accessed through `crm_core.growth.scoring_is_enabled()`.
- **Scoring OFF:**
  - Data collection, imports, website crawling, normalization, and non-scoring sales workflows stay operational.
  - Automatic fit scoring, nightly recalculation, rule-edit recalculation, bulk qualification jobs, and automatic score-triggered enrichment are paused.
  - Existing scores, breakdowns, and audit history remain preserved (never zeroed or nulled).
  - Manual qualification overrides on unscored accounts store `override` with `score = NULL` (no forced automatic scoring).
  - Managers and Admins assign eligible `Discovered` and `Qualified` accounts without requiring a fit score (manual, bulk, and round-robin).
  - Authorized users (including SDRs on owned accounts) manually search contacts without requiring a fit score (blocked only by suppression, RBAC, ownership, quota, or explicit `override = 0`).
  - Independent safety invariants remain enforced identically in both modes.
- **Scoring ON:** Restores the original documented Section 4.4 / R2-11 / R4-04 / R4-05 scoring-based rules.
- **Original requirements preserved:** `docs/stories/*` files remain untouched verbatim.

## Local Commit Sequence

1. **Documentation & ADR alignment:** `7cfb7c1a696015d577a2e1e961c31a04cc6171e6` (`AGENTS.md`, `docs/adr-scoring-policy.md`, `docs/scoring-policy-investigation.md`, `docs/architecture.md`, `docs/engineering-foundation.md`, `docs/R4-03.md`, `docs/R4-04.md`, `docs/r1-08-credit-ledger.md`, `docs/r2-06-my-accounts.md`, `docs/r2-07-account-page.md`, `docs/r2-09-unlock-quota.md`, `docs/r2-11-assignments.md`)
2. **Global scoring implementation:** `b8ebce5d6663a6ae113eba29fca135653b7fafa2` (`crm_core/growth.py`, `growth_store.py`, `workflow_web.py`, `templates/account.html`, `templates/growth_account.html`, `templates/my_accounts.html`, `templates/operations.html`)
3. **Regression tests & verification artifacts:** recorded as HEAD of `global-scoring-policy` (`tests/test_global_scoring_policy.py`, `tests/test_r211_ui_acceptance.py`, `UAT_Report_Global_Scoring/`, `UAT_Report_Global_Scoring.zip`).

## Package Contents

- [Cross_Release_Behaviour_Matrix.md](Cross_Release_Behaviour_Matrix.md) - R1-R5 ON/OFF behavior, toggle transitions, and independent safety invariants
- [Regression_And_Browser_Report.md](Regression_And_Browser_Report.md) - automated suite results, 13/13 Edge browser workflow checks, screenshot index, and limitations
- [Codex_Independent_Review_Handover.md](Codex_Independent_Review_Handover.md) - review scope, commit diff commands, pre-existing failures, and integration checklist
- [browser_results.json](browser_results.json) - raw Playwright check results, console/page errors, provider call log, and final DB snapshot
- [run_global_scoring_uat.py](run_global_scoring_uat.py) - reproducible offline Edge business demonstration script
- `screenshots/` - 13 captured `1280x800` full-page PNGs (`01` through `14`; no separate `11` PNG failure - check `01`-`10`, `12`-`14`, note `11` also exists as `11_off_sdr_manual_contact_search_before.png`)
