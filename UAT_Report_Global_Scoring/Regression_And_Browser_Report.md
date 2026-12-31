# Regression Test & Browser Workflow Verification Report

## 1. Automated Cross-Release Regression Suite

Command run inside `instance/global-scoring-policy` (`$env:PYTHONPATH = ".;tests"`):

```powershell
python -B -m unittest tests.test_global_scoring_policy tests.test_r211_ui_acceptance tests.test_bulk_assignment tests.test_r4_decisions_and_fixes tests.test_r4_ux_polish tests.test_r404_fit_scoring_core tests.test_r404_fit_scoring_workflow tests.test_r405_apollo_enrichment tests.test_bulk_qualification tests.test_r403_crawl_workflow_integration tests.test_r403_persistence_and_facts tests.test_r201_route_permissions tests.test_r108_ui_apollo tests.test_core_boundary -v
```

**Total:** `157` tests ran in `243.575s` -> **`99` SQLite/core PASS, `56` PostgreSQL SKIPPED (`CRM_TEST_POSTGRES_URL` unset), `2` pre-existing R1-10 FAIL (0 scoring regressions).**

| Module | Passed | Skipped (PG) | Failed | Notes |
|---|---:|---:|---:|---|
| `test_global_scoring_policy` | 7 | 0 | 0 | New ON/OFF, toggle transitions, nullable migration, invariants |
| `test_r211_ui_acceptance` | 4 | 0 | 0 | Updated ON-mode fixture + `data-assignment-workload` regex + new OFF-mode test |
| `test_bulk_assignment` | 14 | 15 | 0 | Manual, bulk, round-robin, history, permissions |
| `test_r4_decisions_and_fixes` | 10 | 0 | 0 | Default OFF, vendor scoring/filter, quota, toggle |
| `test_r4_ux_polish` | 4 | 0 | 0 | OFF/ON assignment default & round-robin, badges |
| `test_r404_fit_scoring_core` | 7 | 0 | 0 | Pure Section 4.4 scoring |
| `test_r404_fit_scoring_workflow` | 7 | 7 | 0 | Scoring workflow, overrides, nightly recalc |
| `test_r405_apollo_enrichment` | 5 | 5 | 0 | Auto-enrichment, budget, approvals |
| `test_bulk_qualification` | 3 | 0 | 0 | Batch qualification ON mode |
| `test_r403_crawl_workflow_integration` | 7 | 8 | 1 | Pre-existing R1-10 assertion `b"Role: Host"` vs `<span class="stage-pill role-pill is-role-host">Host</span>` |
| `test_r403_persistence_and_facts` | 3 | 4 | 1 | Pre-existing R1-10 extra `'event_role_review'` signal in merge test |
| `test_r201_route_permissions` | 8 | 0 | 0 | RBAC matrix incl. `/operations/scoring-toggle` |
| `test_r108_ui_apollo` | 17 | 17 | 0 | Credit ledger & offline Apollo UI |
| `test_core_boundary` | 3 | 0 | 0 | Hexagonal architecture purity check |

## 2. Browser-Based Business Demonstration (Edge + Playwright)

**Result:** **`13 / 13` checks PASSED**, `0` page errors, `2` expected browser console entries (`404` on missing `/favicon.ico` and intentional `403` when SDR requested `/operations` in `B-06`). **Offline provider calls:** `1` (`people_search` on `Cedar Unscored Assoc`, `0` ledger charges).

| Check | Title | Status | Screenshot | Verified Persisted Result |
|---|---|---|---|---|
| `A-01` | Default workspace scoring is OFF (BEFORE) | PASS | `screenshots/01_admin_toggle_before_off.png` | `Paused (OFF)` badge & paused bulk qualification notice on `/operations`. |
| `A-02` | Admin toggles scoring ON (ACTION/AFTER) | PASS | `screenshots/02_admin_toggle_after_on.png` | `Active (ON)` badge & `Queue qualification` button active. |
| `A-03` | Scoring ON calculates score and qualifies Acme | PASS | `screenshots/03_on_account_scored_and_qualified.png` | Acme scored `55` points, auto-qualified, no `(paused)` label. |
| `A-04` | Scoring ON `/assignment` defaults to Qualified and unassigned | PASS | `screenshots/04_on_assignment_qualified_only.png` | Shows Acme; hides newly added unscored `Cedar Unscored Assoc`. |
| `A-05` | Scoring ON blocks SDR contact search on score=50 account | PASS | `screenshots/05_on_sdr_mid_score_blocked.png` | Displays `Contact search requires manager approval.`; search button hidden. |
| `T-01` | Queued qualification job paused safely on toggle OFF | PASS | `screenshots/06_transition_queued_job_paused.png` | Job #2 `state = 'failed'` with paused message; `processed = 0`; Acme score preserved (`55`); Retry hidden. |
| `B-01` | Unscored account stays Discovered while scoring is OFF | PASS | `screenshots/07_off_imported_remains_discovered.png` | `Cedar Unscored Assoc` shows `Not scored` and paused guidance. |
| `B-02` | Scoring OFF `/assignment` defaults to Unassigned with Discovered + `(paused)` | PASS | `screenshots/08_off_assignment_includes_discovered.png` | Shows `Acme` (`55 (paused)`), `Harbor` (`20 (paused)`), `Cedar` (`Discovered`), `Meridian` (`Discovered`); Manager assigned `Cedar` to Riya. |
| `B-03` | Manual override while OFF does not force automatic scoring | PASS | `screenshots/09_off_manual_override_no_forced_score.png` | `Meridian Trade Assoc` persisted `override = 1, score = NULL`; UI shows `Scoring paused - no fit score calculated`. |
| `B-04` | SDR My Accounts shows unscored account and `(paused)` labels | PASS | `screenshots/10_off_sdr_my_accounts_paused_score.png` | `Cedar Unscored Assoc` visible alongside scored accounts marked `(paused)`. |
| `B-05` | SDR manual contact search (offline) and outreach work while OFF | PASS | `screenshots/11_off_sdr_manual_contact_search_before.png`, `screenshots/12_off_sdr_contact_search_and_outreach_after.png` | Search button enabled; offline double saved `Alex Rivera` & `Morgan Patel` with `0` charges; call + tomorrow follow-up logged (`Working`). |
| `B-06` | Suppression and RBAC remain enforced while scoring is OFF | PASS | `screenshots/13_off_suppression_and_rbac_independent.png` | SDR `/operations` returned `403`; suppressed customer account shows `Excluded (Suppressed)` with enrichment hidden. |
| `T-02` | Toggle back ON preserves scores and overrides without auto-launching jobs | PASS | `screenshots/14_transition_back_on_preserves_history.png` | `Acme` score `55` & `Meridian` `override = 1 / score = NULL` intact; job count stayed `2`; `credit_ledger_count = 0`. |

## 3. Verification Limitations

- **PostgreSQL / Neon:** `CRM_TEST_POSTGRES_URL`, `DATABASE_URL`, and `CRM_TESTING_DATABASE_URL` are unset. The `ALTER TABLE qualifications ALTER COLUMN score DROP NOT NULL` migration path and all `56` skipped PostgreSQL tests require verification against an authorized disposable PostgreSQL / Neon branch.
- **Live external integrations:** Live Apollo enrichment, HubSpot sync, and SMTP delivery were intentionally kept disabled; offline doubles were used.
- **Excluded R2 remediation (untouched):** `R2-02.4` (`workflow_store.py:554` legacy `p.outreach_status`), `R2-03.3` (`test_r203_activity_dialog.py:101` `task_id=` link assertion), `R2-05.2` (agenda seed), and `R2-11.5` (assignment history seed).
- **Pre-existing R1-10 test drift:** The 2 failures in `test_r403_crawl_workflow_integration.py` and `test_r403_persistence_and_facts.py` predate `global-scoring-policy` (`34fa18f`) and were left untouched.
