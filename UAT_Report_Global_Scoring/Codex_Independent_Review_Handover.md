# Independent Codex Review Handover - Global Scoring ON/OFF Policy

## Git Coordinates

- **Repository / Worktree:** `C:\Users\hp\Desktop\nunify-crm\instance\global-scoring-policy`
- **Branch:** `global-scoring-policy`
- **Starting commit:** `360b1296f11155e6c33f2f445defb6fa94a9b6d6` (branch `r2-consolidated-agy`)
- **Commit 1 (Docs / ADR):** `7cfb7c1a696015d577a2e1e961c31a04cc6171e6`
- **Commit 2 (Implementation):** `b8ebce5d6663a6ae113eba29fca135653b7fafa2`
- **Commit 3 (Tests & UAT artifacts):** current `HEAD` on `global-scoring-policy`

*(Untouched sibling worktrees: `instance/r1-consolidated-agy` (`34fa18f`), `instance/r2-consolidated-agy` (`360b129`), `instance/r1-consolidated`, `instance/r4-fixes-and-batch1`, root workspace.)*

## What to Inspect

```powershell
git diff 360b129..7cfb7c1 --stat   # Documentation & ADR Q1-Q4 resolutions
git diff 7cfb7c1..b8ebce5 --stat   # Global scoring core, nullable migration, worker, UI
git diff b8ebce5..HEAD --stat      # Regression tests & UAT verification bundle
```

Key review foci:
1. **Single policy helper:** `crm_core.growth.scoring_is_enabled()` reused across `crm_core/growth.py` and `workflow_web.py`.
2. **Schema migration portability:** `growth_store.py::_migrate_qualifications_nullable_score()` (SQLite rebuild preserving `breakdown_json`/`rules_version` vs. PostgreSQL `ALTER TABLE qualifications ALTER COLUMN score DROP NOT NULL`). Verify on a disposable PostgreSQL 17 / Neon branch before merging!
3. **Toggle transition handling:**
   - `run_qualification_batch()` checks live `store.rules()` (not stale `job["config"]`), pauses in `'failed'` state with `last_account_id` cursor preserved, freeing `qualification_jobs_one_active` for crawls.
   - `enrich_next()` holds `auto = 1` credit jobs in `'blocked'` state while letting manual `auto = 0` jobs run.
4. **SDR & approval parity:** `queue_enrichment()` applies SDR `< auto_at` restriction only when `scoring_is_enabled(config)` is `True`; `approve_enrichment_batch()` is null-safe on `score = None`.
5. **Independent invariants:** Suppression, DNC, RBAC, team scope, ownership, merge integrity (`score = NULL, override = 1`), and `credit_ledger` / quota remain independent of `scoring_enabled`.

## Known Baseline / External Items (Not Introduced Here)

- `test_r403_crawl_workflow_integration.py:228` (`b"Role: Host"` vs. R1-10 pill markup)
- `test_r403_persistence_and_facts.py:313` (unexpected `'event_role_review'` signal from R1-10)
- `56` skipped PostgreSQL tests (`CRM_TEST_POSTGRES_URL` unset)
- Excluded R2 items (`R2-02.4`, `R2-03.3`, `R2-05.2`, `R2-11.5`) deferred until `global-scoring-policy` is reviewed and integrated into the R2 candidate.

## Recommended Next Gate

1. Independent Codex review of `360b129..HEAD`.
2. Disposable PostgreSQL / Neon branch test run for `_migrate_qualifications_nullable_score()` and the `56` skipped PG tests.
3. Authorize integration into `r2-consolidated-agy` / `crm-test` separately, then proceed with excluded R2 remediation.
