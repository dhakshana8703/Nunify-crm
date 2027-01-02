# R5-04 — LinkedIn and Call Steps in Campaigns

**Document type:** Individual engineering specification and status record  
**Story:** R5-04 — LinkedIn and call steps in campaigns  
**Release:** R5 — Campaigns and Reporting  
**Authoritative product source:** [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md) (`R5-04 LinkedIn and call steps in campaigns`), [architecture.md](architecture.md) (§4.5, §6.1)  
**Branch audited:** `r5-completion-demo` (`d3a37e0`, application code `4bd4836`)  
**Do not confuse** original Goutham requirements (§§1–7) with current implementation status and test evidence (§§8–9).

---

## 1. Business Purpose

High-converting outbound campaigns mix automated emails with manual LinkedIn and phone touches. Defining manual steps on a campaign automatically surfaces due tasks in the account owner's Today queue and advances the member to the next step when the SDR logs the activity, keeping multi-channel execution in one place.

## 2. User Story

> **As an** SDR, **I want** manual LinkedIn and call steps to show as tasks, **so that** multi-channel campaigns run from one queue.

## 3. Required Personas

- **Admin / Manager:** Define manual steps (`day_offset`, `step_type`, `instruction_text`) on campaigns (`403` for SDR/AE).
- **SDR (account owner):** Receives due step tasks in `/today` and completes them by logging the corresponding outreach activity.
- **AE:** No step management or SDR task queue access.

## 4. Functional Requirements

1. Allow staff (Admin/Manager) to define ordered manual steps on a campaign with:
   - `day_offset` (non-negative integer, `0..3650`).
   - `step_type`: `linkedin_connect`, `linkedin_message`, or `call`.
   - `instruction_text` (optional, trimmed, max `1000` chars).
2. When an `active` member of an `active` campaign reaches a step's due date (and is not suppressed/restricted), create exactly one task linked to `(campaign_member_id, campaign_step_id)` for the account owner.
3. Completing the task via **Log activity** marks the task `done` and allows the next incomplete step to be scheduled and generated cleanly without affecting other members.

## 5. Acceptance Criteria (Original — Verbatim)

From [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md#r5-04-linkedin-and-call-steps-in-campaigns):

- [ ] Campaign can define manual steps (day offset, type: linkedin connect / linkedin message / call, instruction text)
- [ ] When a member reaches a manual step day, a task is created for the account owner
- [ ] Completing the task via Log activity advances the step

**Touches:** campaigns, tasks.

## 6. Dependencies

- **Upstream:** R5-02 (`campaigns`, `campaign_members`), R2-03 (activity logging), R2-04 (`tasks`), R2-05 (`Today` queue).
- **Downstream:** R5-05 (outbound call/LinkedIn touches included in Rep performance).

## 7. Expected Behavior

- On `/campaigns/<id>`, Admin/Manager add manual steps via `POST /campaigns/<id>/steps`; SDR/AE receive `403`.
- Worker pass (`worker.run_pass()` / `create_due_campaign_step_tasks()`) checks active members in active campaigns, respects suppression/restriction holds (R1-01), respects owner timezone, maps step type to task kind (`linkedin` or `call`), and enforces idempotency via unique partial index `tasks_campaign_member_step`.
- Logging matching activity against the exact campaign step task marks it `done` (`completed_at`), advancing the member's next incomplete step; duplicate runs never create duplicate tasks.
- Current implementation anchors step 2+ `day_offset` to the **previous step's `completed_at` timestamp** (preserving existing behavior until stakeholder confirmation).

## 8. Current Implementation Status (`r5-completion-demo`, `4bd4836`)

- **Core (pure):** `crm_core/campaign.py` (`MANUAL_STEP_TYPES`, `STEP_TYPE_LABELS`, `STEP_TASK_KINDS`, `save_campaign_step()`, due-date progression logic).
- **Store:** `campaign_store.py` (`campaign_steps` table, additive `tasks.campaign_member_id` and `tasks.campaign_step_id` columns with unique partial index `tasks_campaign_member_step`, `create_campaign_step()`, `active_step_members()`, `next_incomplete_step()`, `previous_step_completion()`).
- **Worker / Web / UI:** `worker.py` (`run_pass()` creates due step tasks), `campaigns.py` (`POST /campaigns/<id>/steps`), `templates/campaigns_detail.html`, `/today` task rendering and Log activity completion.
- **Status:** Complete offline. Timing-offset anchor decision remains pending Goutham's confirmation.

## 9. Automated Verification Evidence

- **`tests.test_r504_campaign_steps` (`task-4300` at `4bd4836`):** **`9` passed, `0` failed, `1` PostgreSQL skipped** (`CRM_TEST_POSTGRES_URL` unset).
  - Covers AC1 step definition/offset validation/RBAC, AC2 due-date catchup/kind mapping/dedup, AC3 Log activity exact task completion & member isolation, completion-anchored late-shift timezone & NULL guard, R1-01 hold pausing member & blocking step creation, R1-05 label preservation, R1-11 events default, idempotent SQLite upgrade, and `worker.run_pass()` task generation.
- **Not verified here:** PostgreSQL idempotent upgrade test (`1` skipped).

## 10. Outstanding Stakeholder Decisions & Blockers

- **Step offset timing anchor (pending Goutham confirmation):** Current code anchors step 2+ `day_offset` to the **previous step's completion date** (`completed_at`) rather than the member's enrollment date (`added_at`). Current behavior is preserved intentionally and must not be changed silently without approval.

## 11. Manual UAT Scenarios (Not Yet Executed by Human)

| ID | AC | Persona | Steps | Expected Result |
| --- | --- | --- | --- | --- |
| UAT-R504-1 | AC1 | Manager | On an active campaign (`/campaigns/<id>`), add Step 1 (`Day 0`, `linkedin_connect`), Step 2 (`Day 0`, `call`), Step 3 (`Day 2`, `linkedin_message`). Verify SDR gets `403` posting to `/steps`. | All 3 ordered steps appear; SDR rejected `403`. |
| UAT-R504-2 | AC2 | Admin / SDR | Run offline campaign-step harness; re-run immediately to check duplicate prevention; open `/today` as assigned SDR. | Exactly 1 Step 1 task created for the account owner; re-run adds `0` duplicates. |
| UAT-R504-3 | AC3 | SDR | Complete Step 1 task via **Log activity** (`linkedin`). Re-run offline step harness. | Step 1 task marked `done`; Step 2 (`Day 0` after completion) task is now generated on `/today`. |
| UAT-R504-4 | AC3 | SDR | Complete Step 2 task via **Log activity** (`call`). Re-run harness on same day. | Step 3 (`Day 2` offset from Step 2 completion) is **not** created prematurely today; reflects completion-based anchor. |
| UAT-R504-5 | AC2 | Manager | Suppress or pause member before Step 3 is due and run harness. | No Step 3 task created for suppressed/paused member. |
