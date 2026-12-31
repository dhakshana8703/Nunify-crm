# Scoring ON/OFF Policy Investigation & Cross-Module Behaviour Matrix

**Scope:** Read-only code/history investigation + documentation alignment inside `instance/r2-consolidated-agy` (`r2-consolidated-agy`, baseline `1d6ce9c4a648bc0e9488e3faa3794705a55f0a7c`).  
**Constraints respected:** Zero application code edits, zero automated test edits, zero edits to `docs/stories/*`, zero edits to prior `UAT_Report*` files, zero live external calls or hosted DB writes.  
**Related ADR:** [adr-scoring-policy.md](adr-scoring-policy.md)

---

## 1. Executive Summary

- A workspace-wide `scoring_enabled` toggle (default **`False` / OFF**) was introduced on **2026-12-30** in commits `a540144`, `590af02`, and `d2b39eb` by Dhakshana Moorthy, following an out-of-repo session artifact (`r4_decisions_and_fix_plan.md`).
- **Documentation gap:** Prior to this investigation, **zero** files under `docs/*.md` mentioned `scoring_enabled`, and **no written sign-off from Goutham** existed in the repository for altering R2-11.1, R4-04, or R4-05 default behavior.
- **`R2-11.1` classification:** **`B` (outdated automated test expectation) + `C` (undocumented divergence from original R2-11.1)** — plus a **separate HTML attribute drift** in `tests/test_r211_ui_acceptance.py:83` (`data-assignment-workload` added to `<section>`).
- **Three genuine OFF-mode implementation defects** were reproduced live on disposable SQLite (`queue_qualification_job` promoting unscored accounts to `qualified`, `approve_enrichment_batch` throwing `TypeError` on `None`, and SDR UI/server mismatch on previously scored `< auto_at` accounts).
- **Other R2 UAT failures (`R2-02.4`, `R2-03.3`, `R2-05.2`, `R2-11.5`) are 100% unrelated to scoring.**
- **Safety invariants hold in both modes:** suppression, RBAC, ownership/merge rules, and credit ledger/daily quota remain strictly independent of `scoring_enabled`.

---

## 2. Git Timeline & Provenance

| Commit | Date (IST) | Author | Verified Change | Approval Record |
|---|---|---|---|---|
| `4e6f3cb` | 2026-12-18 17:35 | Dhakshana Moorthy | R4-04 fit scoring, override protection, suppression separation (no toggle) | Matches `docs/R4-04.md` & `docs/architecture.md` §4.4 |
| `a540144` | 2026-12-30 15:13 | Dhakshana Moorthy | Added `scoring_enabled` (default `False`), `POST /operations/scoring-toggle`, `fit_satisfies()` OFF bypass, paused auto-enrichment & nightly recalc; updated 5 R4 test files | Out-of-repo session artifact `r4_decisions_and_fix_plan.md` (Q2 left open); no Goutham sign-off in repo |
| `590af02` | 2026-12-30 17:05 | Dhakshana Moorthy | Added `(paused)` score label on `/assignment` when scoring OFF | Commit message only; no `docs/` entry |
| `d2b39eb` | 2026-12-30 20:16 | Dhakshana Moorthy | `/assignment` default filter `unassigned` when OFF (vs. `qualified_unassigned` when ON); `round_robin_plan(..., allow_discovered=not scoring_enabled)`; updated `tests/test_bulk_assignment.py:111-114` | Commit message only; missed `tests/test_r211_ui_acceptance.py` |

*(Out-of-repo artifact note: `r4_decisions_and_fix_plan.md` documents user confirmation on 2026-12-30 for the toggle and default `OFF`, leaving Question 2 open on manual enrichment while OFF. It does not document Goutham's approval or `d2b39eb`'s round-robin/default-filter extension.)*

---

## 3. Scoring ON/OFF Cross-Module Behaviour Matrix

| Module / Behavior | Original Goutham Requirement | Later Decision (`a540144` / `590af02` / `d2b39eb`) | Expected: Scoring ON | Expected: Scoring OFF | Current Implemented Behavior | Existing Automated Test Expectation | Confirmed Discrepancy | Evidence Source | Clarification Needed? |
|---|---|---|---|---|---|---|---|---|---|
| **1. Score calculation & persistence** | R4-04: score from Section 4.4 weights on evidence change & nightly | `a540144`: pause automatic scoring when OFF; preserve existing scores | Compute & persist `qualifications` row; bump on rule/evidence change & nightly | Do not compute new scores or modify existing scores | `score_qualification()` returns `None` when OFF unless `force=True` (`crm_core/growth.py:349`). `run_nightly_fit_recalculation()` returns `None` (`:427`). `set_qualification_override()` calls `force=True` when unscored (`:392-393`). | `test_r4_decisions_and_fixes.py` checks OFF returns `None`. `test_r404_fit_scoring_workflow.py:51` sets `scoring_enabled=True`. | `set_qualification_override()` still forces a score write when unscored in OFF mode. | `crm_core/growth.py:345-395, 415-449`; `growth_store.py:585-634` | **Yes** — ADR Q3 (keep `force=True` or store override only?). |
| **2. Qualification & disqualification** | R4-04: `>= 40` -> Qualified; `< 40` -> Disqualified (`low fit`), preserving overrides | `a540144`: new/crawled accounts stay `Discovered` when OFF | Automatic transition inside `FIT_STAGES` unless manually overridden | New/crawled accounts stay `Discovered`; overrides still honored | Individual `score_qualification` skips when OFF. **HOWEVER**, `queue_qualification_job()` + `run_qualification_batch()` calls `fit_satisfies(None, config)` -> `True` -> transitions unscored account to `qualified` with `score = NULL`! | `test_bulk_qualification.py:58` sets `scoring_enabled=True`. No OFF-mode test for batch qualification. | **Genuine defect (#1):** batch qualification promotes unscored accounts to `qualified` while OFF (verified on SQLite). | `crm_core/growth.py:455-465, 795-805`; SQLite probe | **Yes** — ADR Q4 (reject/no-op batch qualification while OFF). |
| **3. Assignment pool eligibility & default filter** | R2-11.1: *"Left: unassigned qualified accounts (filters as Accounts list)"* | `d2b39eb`: OFF defaults to `unassigned` (`Discovered` + `Qualified`); ON defaults to `qualified_unassigned` | Default `/assignment` shows `qualified_unassigned` (`Qualified and unassigned`) | Default `/assignment` shows `unassigned` (`Discovered` + `Qualified`, unsuppressed); `?filter=qualified_unassigned` remains available | Matches `d2b39eb` exactly (`workflow_web.py:465-466`). Verified in SQLite probe (`OFF`: `unassigned`, shows Discovered & Qualified, hides Suppressed; `ON`: `qualified_unassigned`, hides Discovered). | `test_bulk_assignment.py:111-114` sets `scoring_enabled=True`; `test_r4_ux_polish.py` tests both modes; **`test_r211_ui_acceptance.py` expects `qualified_unassigned` without setting `scoring_enabled=True`**. | Undocumented divergence from R2-11.1; outdated `test_r211_ui_acceptance.py` (plus separate `data-assignment-workload` regex drift at `:83`). | `workflow_web.py:465-468`; `crm_core/assignment.py:204-224`; SQLite probe | **Yes** — ADR Q1 (ratify `d2b39eb` default filter). |
| **4. Manual & automatic (round-robin) assignment** | R2-11.3 / .4: assign selected accounts; round-robin across qualified unassigned pool | `d2b39eb`: `allow_discovered = not scoring_enabled` for round-robin | Round-robin allows only `qualified` unassigned unsuppressed (`409` for `discovered`) | Round-robin allows `discovered` and `qualified` unassigned unsuppressed | Matches `d2b39eb` (`workflow_web.py:731-736`; `crm_core/assignment.py:133-155`). Manual single/bulk assignment moves `discovered -> assigned` (`assignment.py:66`) in both modes. | `test_r4_ux_polish.py:66-92` verifies OFF=200 preview / ON=409 block for `Discovered`. | Undocumented extension of `d2b39eb` beyond `a540144`'s toggle brief. | `crm_core/assignment.py:66, 133-155`; `workflow_web.py:731-736` | **Yes** — ADR Q1 (ratify round-robin allowing `Discovered` when OFF). |
| **5. Existing account lifecycle stages** | R1-06 / R2 / R3-05: Assigned, Nurture, Disqualified, Positive, Handed off, Won, Lost | `a540144`: existing stages untouched by toggle | Only unowned `FIT_STAGES` auto-transition | Toggle makes no stage changes; manual `Nurture` / `Disqualified` still works on owned accounts | `crm_core/account_stage.py` has zero references to `scoring_enabled`. Protected stages (`positive`, `handed_off`, `won`, `lost`) unchanged. | Existing stage tests unaffected. | None. | `crm_core/account_stage.py:1-62`; `crm_core/growth.py:330-335` | No. |
| **6. Account sorting & filters** | R1-11 / R2-11: filter by source, owner, stage, type, region, platform, event window, score range | `a540144`: added `scoring_filter` (`scored`, `unscored`, `unrecognized_platform`); `590af02`: `(paused)` label | Default sort `fit_score` (unscored last); score shown normally | Default sort `fit_score` (unscored last); stored score shows `(paused)`; `scoring_filter` works | Matches (`workflow_web.py:213-215, 496, 526-527`; `crm_core/assignment.py:229-250`; `templates/assignment.html:287`). **However**, `templates/growth_account.html:19-25` lacks a `(paused)` note on the Account page Qualification card. | `test_r4_decisions_and_fixes.py:213-233` covers all `scoring_filter` values. | Minor UI inconsistency: `/assignment` shows `(paused)`, Account page Qualification card still says `"Automatic stage: Qualified / Disqualified (Low fit)"`. | `templates/assignment.html:287`; `templates/growth_account.html:19-25` | No (cosmetic parity fix). |
| **7. Saved views / Plays** | R5-02 / R1-11: persist filter views and seeded plays | `a540144`: persists `scoring_filter` in `filters_json` | Saved views reapply stored filters including `scoring_filter` & `score_min`/`max` | Same; `view_filter` persists if explicitly saved | `campaigns.py:199-205` & `crm_core/campaign.py:180-189` store `scoring_filter`; `workflow_web.py:446-463` reads `filters_json`. `matches_view()` ignores `scoring_enabled`. | No explicit OFF-mode saved-view test found. | None confirmed. | `campaigns.py:199-205`; `crm_core/campaign.py:180-189, 286-315`; `workflow_web.py:446-463` | No. |
| **8. Apollo enrichment (auto & manual)** | R4-05: auto-enrich `60+` (within daily budget); `40-59` approve queue; free search vs paid unlock | `a540144`: pause auto-enrichment when OFF (`Q2` for manual enrichment left open in artifact!) | Auto queues `score >= auto_at` when `auto_enabled=True`; approval queue shows `qualified_at..auto_at-1` & `override=1`; SDR blocked `< auto_at` | Auto paused (`[]`). Manual search behavior **unresolved** (`Q2`: Option a vs Option b). | Auto paused (`crm_core/growth.py:934`). `fit_satisfies()` allows unscored/non-overridden-0 (`:272-275`). **Defect #2:** `approve_enrichment_batch()` crashes (`TypeError`) on `qualification=None` (`:1011`). **Defect #3:** UI shows SDR enrich button on previously scored `score=25` account when OFF (`growth_account.html:104`), but `queue_enrichment()` raises `403` (`:875-877`). **Copy mismatch:** `operations.html:270-271` says *"overridden accounts"* while `growth_store.py:1416` also selects `override IS NULL AND score >= qualified_at`. | `test_r405_apollo_enrichment.py:99` sets `scoring_enabled=True`. No OFF-mode test for `approve_enrichment_batch` or previously scored SDR `queue_enrichment`. | **3 confirmed defects / mismatches** (see ADR §5). | `crm_core/growth.py:269-277, 875-879, 934, 1003-1015, 1074`; `growth_store.py:1364-1427`; `templates/growth_account.html:104`; `templates/operations.html:270-271`; SQLite probes | **Yes** — ADR Q2 (Option a vs Option b). |
| **9. Campaign eligibility & enrollment** | R5-02: unlocked, verified email, unsuppressed, non-excluded stage, matches play | No change | Does not depend on `scoring_enabled` or `fit_score` | Same | `eligibility_reason()` & `matches_view()` (`crm_core/campaign.py:286-333`) check unlocked, verified email, suppression, stage, org type, platform, members, event window — **no scoring check**. | Existing R5 campaign tests unaffected. | None. | `crm_core/campaign.py:286-333` | No. |
| **10. Timing triggers / Today queue** | R2-05: tasks, replies, 4-9m event window, newly assigned | No change | Independent of scoring | Same | `crm_core/agenda.py` has **zero** references to `scoring_enabled` or `fit_score`. | Existing R2-05 tests unaffected. | None. | `crm_core/agenda.py:1-120` | No. |
| **11. Dashboards & reports** | R1-08 / R1-11 / R2-06 / R2-11: `/operations`, `source_funnel`, rep workload, `My Accounts` | `a540144`: `/operations` shows `Active (ON)` / `Paused (OFF)` badge & toggle card | Funnel `scored` counts rows in `qualifications`; `approval_candidates` reflects `40-59` + `override=1` | Same `qualifications` count (stops growing while OFF); `/operations` shows `Paused (OFF)` | Verified in `templates/operations.html:168-183, 270-271`, `growth_store.py:1554-1576`, `my_accounts_store.py:37`. | `test_r4_decisions_and_fixes.py:173-192` checks `Paused` badge & toggle. | Minor copy mismatch in `/operations` approval description (see Row 8). | `templates/operations.html:168-183`; `growth_store.py:1554-1576` | No. |
| **12. Switching scoring ON / OFF & rule edits** | R4-04: Admin-editable weights; changing weights recalculates scored accounts | `a540144`: toggle flips flag without mutating scores/overrides; rule edits skip recalc when OFF | Rule edit increments `rules_version` & runs `recalculate_all_scored()` | Rule edit increments `rules_version` without recalc; toggling ON does **not** auto-score previously unscored accounts | Verified in `crm_core/growth.py:1294-1317`. Toggle audited under `qualification_settings`. | `test_r4_decisions_and_fixes.py:187-193` tests ON->OFF toggle round-trip. | Note: toggling OFF->ON only recalculates when rules change or nightly runs on *already scored* rows (`nightly_recalculation_targets()` joins `qualifications`). | `crm_core/growth.py:1294-1317`; `growth_store.py:594-634` | Operational note (document behavior for Admin). |
| **13. Existing stored scores & manual overrides** | R4-04: preserve manual overrides; show breakdown | `a540144` / `590af02`: preserve scores & overrides untouched | Displayed normally; `override` controls stage & `fit_satisfies()` | Stored scores preserved & labeled `(paused)` on `/assignment`; `override=0` still blocks `fit_satisfies()` | Verified in SQLite probe (`fit_satisfies({override:0, score:90}, OFF) == False`). | `test_r4_decisions_and_fixes.py` covers default OFF; `test_r404_fit_scoring_workflow.py` covers overrides ON. | None (except Account page `(paused)` copy parity). | `crm_core/growth.py:272-275`; SQLite probe | No. |

### Independent Safeguards Verification (Both Modes)

| Safeguard | Independent of `scoring_enabled`? | Evidence |
|---|---|---|
| **Suppression** | **YES** | `fit_satisfies(None, OFF, suppressed=True) == False`; `fit_satisfies({override:1, score:90}, OFF, suppressed=True) == False`; `approve_enrichment_batch` skips suppressed (`'Blocked by suppression.'`); `/assignment` hides `Suppressed Probe` in both modes; `crm_core/suppression*.py` has `0` refs to `scoring_enabled`. |
| **RBAC / Permissions** | **YES** | SDR receives `403` on `/assignment` in both modes; `toggle_scoring()` calls `require_admin(user)`. |
| **Ownership / Merges / Soft-delete** | **YES** | `account_merge_store.py` & `assignment_store.py` have `0` refs to `scoring_enabled`; ownership revisions and period history unchanged. |
| **Credit Ledger & Daily Quota** | **YES** | `credit_usage()` excludes `people_search`; `credit_ledger` charges apply only to confirmed `email_unlock`; zero `scoring_enabled` refs in `crm_core/credit*.py`. |

---

## 4. `R2-11.1` Specific Classification & Evidence

**Primary Classification:** **`B` (Outdated automated test expectation)** **+** **`C` (Undocumented/unresolved divergence from original R2-11.1 requirement)**.  
*(Not `A` as a broken toggle, and not `D` for `/assignment` itself — the `/assignment` toggle switch works exactly as written in `d2b39eb`.)*

### Disposable SQLite Verification Output (No Repo Files Modified)

Running `tests/test_r211_ui_acceptance.py` and an offline probe on a temporary SQLite database confirmed:

1. **Scoring OFF (default):**
   - `OFF default_selected_unassigned: True`
   - `OFF shows_discovered: True`, `OFF shows_qualified: True`, `OFF hides_suppressed: True`, `OFF paused_score_label: True`
2. **Scoring ON (`scoring_enabled=True`):**
   - `ON default_selected_qualified_unassigned: True`
   - `ON hides_discovered: True`, `ON shows_qualified: True`, `ON hides_suppressed: True`, `ON no_paused_score_label: True`
3. **Unmodified `AssignmentUiAcceptanceTest` rerun with `scoring_enabled=True` injected in-memory:**
   - **All pool assertions PASSED** (`<option value="qualified_unassigned" selected>`, `Qualified account pool`, `Qualified UI Account` shown, `Discovered UI Account` hidden, `data-assignment-count`, `select name="company"`, `aria-label="Select Qualified UI Account"`).
   - **Still failed on a separate outdated line (`tests/test_r211_ui_acceptance.py:83`):** regex expects `<section class="source-panel assignment-workload" aria-labelledby="workload-heading">`, whereas `templates/assignment.html:303` now adds `data-assignment-workload`.

**Conclusion:** `d2b39eb` updated `tests/test_bulk_assignment.py:111-114` to set `scoring_enabled = True`, but missed `tests/test_r211_ui_acceptance.py` — which has **both** the missing `scoring_enabled = True` fixture setup **and** an older strict HTML regex missing `data-assignment-workload`. Because `d2b39eb` also lacked a written Goutham approval record for overriding R2-11.1's `qualified_unassigned` default, it carries classification **`C`** until ADR Q1 is ratified.

---

## 5. Assessment of Remaining R2 Initial UAT Findings

| Finding | Affected by Scoring Policy? | Verified Root Cause |
|---|---|---|
| **`R2-02.4` (`ERROR` — `test_r202_migration.py`)** | **NO** | `workflow_store.py:554` (`pause_restricted_campaign_members`) selects `p.outreach_status` unconditionally during `save_suppression_rule()` on a pre-R2-02 legacy schema where that column does not yet exist. Unrelated to scoring. |
| **`R2-03.3` (`FAIL` — `test_r203_activity_dialog.py`)** | **NO** | `templates/today_queue_row.html:23` renders `url_for(..., person_id=item.person_id, task_id=item.task_id)` producing `href="/accounts/1/activities/new?person_id=1&amp;task_id=1"`. The test checks the exact substring `href="/accounts/1/activities/new?person_id=1"` (with closing quote). Unrelated to scoring. |
| **`R2-05.2` (`PARTIAL` — Section 4 `Newly assigned`)** | **NO** | `crm_core/agenda.py` has `0` references to `scoring_enabled` or `fit_score`. UAT seed accounts were already captured by higher-priority Sections 1–3. |
| **`R2-11.5` (`PARTIAL` — `assignments.ended_at`)** | **NO** | `assignment_store.py` has `0` references to `scoring_enabled` or `fit_score`. Raw-SQL UAT seed omitted an initial open `assignments` row before transfer. |
| **Previously reported `PASS` criteria** | **Not invalidated** | Core safety checks (suppression, RBAC, quota, activities, tasks, handoffs, audit log) are independent of scoring. Note: `R2-11.4` round-robin behavior differs between ON (qualified only) and OFF (qualified + discovered), so remediation should test both modes explicitly. |

---

## 6. Outdated Tests vs. Genuine Defects vs. Unresolved Business Decisions

### Outdated Tests (no app bug)
1. `tests/test_r211_ui_acceptance.py` — missing `scoring_enabled = True` in `setUp()` **and** strict regex at line `83` missing `data-assignment-workload`.
2. `tests/test_r203_activity_dialog.py:101` — substring assertion does not tolerate `task_id=` query parameter added by `templates/today_queue_row.html:23`. *(Confirm whether `task_id=` should be kept in the `/today` link.)*

### Genuine Application Defects
1. **R1-01 / R2-02 migration guard (`workflow_store.py:554`):** `pause_restricted_campaign_members()` crashes with `OperationalError: no such column: p.outreach_status` on pre-R2-02 schemas.
2. **Scoring OFF — batch qualification bypass (`crm_core/growth.py:455-465, 795-805`):** `queue_qualification_job()` + `run_qualification_batch()` transitions unscored `Discovered` accounts to `qualified` with `score = NULL` when `scoring_enabled = False`. *(Reproduced: `OFF after batch qual -> stage: qualified score_row: None`.)*
3. **Scoring OFF — `approve_enrichment_batch()` crash (`crm_core/growth.py:1011`):** `qualification["score"]` raises `TypeError: 'NoneType' object is not subscriptable` when approving an unscored account while `scoring_enabled = False`. *(Reproduced.)*
4. **Scoring OFF — SDR enrichment UI/server mismatch (`templates/growth_account.html:104` vs `crm_core/growth.py:875-877`):** UI shows contact-search button on previously scored `score < auto_at` account when OFF, but server rejects with `GrowthRestricted` (`403`). *(Reproduced.)*
5. **Minor UI / copy parity:** `templates/growth_account.html:19-25` lacks `(paused)` indicator when scoring is OFF; `templates/operations.html:270-271` says *"overridden accounts"* while `growth_store.py:1416` also returns `override IS NULL AND score >= qualified_at` rows.

### Unresolved Business Decisions (Require Goutham)
1. **ADR Q1:** Ratify `scoring_enabled = False` default and `d2b39eb`'s `/assignment` default (`unassigned`) + round-robin allowing `Discovered` while OFF.
2. **ADR Q2:** Choose Option **(a)** (manual search allowed on any non-suppressed account while OFF, incl. previously scored `< auto_at`) or Option **(b)** (require Manager/Admin `Qualified` override while OFF).
3. **ADR Q3:** Should `set_qualification_override()` keep calling `score_qualification(..., force=True)` on unscored accounts while OFF?
4. **ADR Q4:** Should `queue_qualification_job()` reject/no-op when `scoring_enabled = False`?

---

### Status update (2026-12-31 - `global-scoring-policy`)

On 2026-12-31, the project developer confirmed that Goutham (Director of Sales) agrees with the global operating model recorded in [adr-scoring-policy.md](adr-scoring-policy.md). ADR Q1-Q4 are now resolved there (no written sign-off or meeting quote is fabricated; provenance is recorded as reported by the project developer). This investigation snapshot is preserved as the pre-implementation baseline.

---

## 7. Recommended Consolidated Remediation Scope (Next Separate Task)

Do **not** implement these in this documentation-only session. Sequence cleanly once Goutham answers ADR Q1–Q4:

1. **Unblocked defect fixes (no business decision needed):**
   - Guard `p.outreach_status` column existence in `workflow_store.py:554` (`R2-02.4`).
   - Null-safe `qualification["score"]` in `approve_enrichment_batch()` (`crm_core/growth.py:1011`).
   - Align `templates/growth_account.html` Qualification `(paused)` badge and `templates/operations.html:270-271` approval-list copy.
   - Update `tests/test_r211_ui_acceptance.py` (set `scoring_enabled = True`, fix `data-assignment-workload` regex, and add companion OFF-mode assertion if ADR Q1 ratified).
   - Update `tests/test_r203_activity_dialog.py:101` (or decide whether `task_id=` should be verified explicitly alongside `person_id=`).
2. **Decision-gated scoring-OFF fixes (after ADR Q1–Q4):**
   - Block or no-op `queue_qualification_job()` / `run_qualification_batch()` when `scoring_enabled = False` (Q4).
   - Align `queue_enrichment()` (`crm_core/growth.py:875-877`), `fit_satisfies()`, and `templates/growth_account.html:104` to the chosen Option (a) or (b) (Q2).
   - Adjust `set_qualification_override()` force-score behavior only if Q3 requests override-only storage.
3. **Verification:** Re-run `test_r202_migration`, `test_r203_activity_dialog`, `test_r211_ui_acceptance`, `test_bulk_assignment`, `test_r4_decisions_and_fixes`, `test_r4_ux_polish`, `test_r404_fit_scoring_workflow`, `test_r405_apollo_enrichment`, and `test_bulk_qualification` on SQLite and disposable PostgreSQL (once provisioned).
