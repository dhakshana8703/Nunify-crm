# R5-06 — Timing Triggers

**Document type:** Implementation status and verification record  
**Story:** R5-06 — Timing triggers  
**Authoritative product source:** `Outbound_CRM_Dev_Stories_1.pdf`, page 30, R5-06 (`docs/stories/07_R5_campaigns_reporting.md`)  
**Depends on:** R2-04  
**Branch:** `r5-completion-demo` (ported cleanly from `r5-06-timing-triggers` `114bee1` as `e4a683d`; final R5 code `4bd4836`)  
**Status:** Complete offline on `r5-completion-demo`, awaiting combined R4/R5 human UAT, Neon branch rehearsal, and product-rule sign-off. Not pushed, merged, or deployed.

> Note: The root workspace holds the pre-implementation read-only audit guardrail at `docs/R5-06-timing-triggers.md`. This file records the exact branch state, verified behavior, and remaining open decisions without overriding Goutham's source requirement.

---

## 1. Original requirement (PDF p. 30)

- **User story:** *As an SDR, I want to be prompted when an account enters its buying window, so that I reach out at the right time.*
- **AC1 (Nightly job):** Accounts whose next event date crosses into 9 months out and have no activity in 30 days create a task for the owner with title `Event in planning window: {event} on {date}`.
- **AC2 (Unassigned accounts):** Unassigned accounts crossing the window surface in the Assignment screen as `In window - unassigned`.
- **AC3 (Configurable window):** Window bounds are configurable, with a default of **4-9 months**.
- **Touches:** scheduler, tasks, Assignment screen.
- **Dependency:** R2-04.

---

## 2. Implementation summary (zero new tables or migrations)

| Layer | File | Behavior |
|---|---|---|
| Core (pure) | `crm_core/timing_triggers.py` | Calendar-month window validation (`DEFAULT_PLANNING_MIN_MONTHS=4`, `DEFAULT_PLANNING_MAX_MONTHS=9`, `MAX_PLANNING_MONTHS=36`), `offset_months()` date checks, title template (`"Upcoming event"` fallback when event name is missing), idempotent `request_key`, and 30-day inactivity check. Zero Flask/SQL/HTTP imports. |
| Store (SQL) | `timing_trigger_store.py` | `load_planning_window` / `save_planning_window` using `workflow_settings` key `planning_window` (audited as `planning_window_updated`). `SqlTimingTriggerStore.owned_window_candidates(today_iso, start_iso, end_iso)` reuses `workflow_store.account_rows()` / `_account_for_day()` directly so `facts_as_of`, stale/blank/invalid cached `next_event_date` fallback, `SAVED_CVENT_EVENT`, and earliest upcoming `cvent_read` selection match Today and Assignments identically. Uses daily guard `timing_triggers_last_day` and inactive system actor `timing-triggers@nunify.invalid` (matching `campaign_store.py::SYSTEM_EMAIL`). |
| Worker | `worker.py` | Runs `run_timing_triggers()` once per business day inside `workflow_store.transaction()` in `run_pass()`, using `load_planning_window()`. |
| Web / UI | `workflow_web.py`, `templates/assignment.html` | Adds `In window - unassigned` badge and `filter=in_window_unassigned` on `GET /assignment` (non-suppressed unassigned accounts only, staff-only). Points `GET /today` to the same DB-stored `planning_window` bounds. |
| Config / Audit | `growth_ops.py`, `templates/operations.html`, `crm_core/audit_history.py`, `audit_log_summary.py`, `tests/test_r201_route_permissions.py` | Admin-only `POST /operations/planning-window` (CSRF-protected, 403 for non-admin, 400 on invalid bounds, audited in `audit_log`). |

---

## 3. Audit correction applied

- **Event-date selection defect fixed:** Earlier `owned_window_candidates()` ignored `facts_as_of` and filtered `cvent_read` with `BETWEEN start_iso AND end_iso` when `accounts.next_event_date` was blank. It now reuses `workflow_store.account_rows()` / `_account_for_day()` directly, matching `Today` and `Assignments`.

---

## 4. Verification evidence

### Automated (SQLite + architecture boundaries)
- `test_r506_timing_triggers`: **10/10 passed** (covers validation, calendar month-end/leap-year clamping via `offset_months()`, earlier out-of-window event blocking later in-window event, NULL/blank/stale/invalid cached date + fresh NULL fallback, `"Upcoming event"` fallback via SQL store, `worker.run_pass()` once-per-business-day guard, `Today` honoring DB-configured bounds, 30-day inactivity gate, idempotency, Assignments badge/filter, Admin-only config + audit log).
- `test_core_boundary`: **3/3 passed**.
- `test_r201_route_permissions`: **8/8 passed**.
- `test_audit_log_summary`: **6/6 passed**.
- `git diff --check`: **clean**.

### PostgreSQL 17.12 (disposable local cluster, isolated schema per test)
- `PostgresR506TimingTriggersTest` (all 7 R5-06 integration tests): **7/7 passed** in `22.852s`.
- `test_bulk_assignment.PostgresBulkAssignmentTest`: **14/14 passed** in `56.872s`.
- Disposable cluster was stopped and removed after the run. (A designated Neon branch rehearsal has not been run.)

### Pending verification
- **Browser pass:** Blocked until Chrome remote debugging is enabled at `chrome://inspect/#remote-debugging`.
- **Neon branch rehearsal:** Pending if required before rollout (local PostgreSQL 17.12 passed).

---

## 5. Open product decisions awaiting Goutham sign-off

1. **Window membership vs. day-over-day crossing:** Current code checks `[min, max]` calendar-month membership with once-per-`(account_id, event_date)` idempotency rather than tracking day-over-day crossing of the 9-month upper bound.
2. **30-day inactivity definition:** Reuses `work_store.py::activity_since()` (any `activities` row, including `channel='note'` and `source='webhook'`).
3. **Configurable range cap:** `0 <= min_months <= max_months <= 36` (default `4-9` months).
4. **Upper-bound inclusivity:** `in_planning_window()`, `crm_core/agenda.py`, and `crm_core/fit_scoring.py` use closed `[min, max]`, while `crm_core/calendar_dates.py::EVENT_WINDOWS["4-9"]` uses half-open `[4, 10)`.
5. **Automated task audit entries:** `create_timing_task()` omits `task_created` audit rows (matching `campaign_store.py::create_step_task()`).
6. **Configuration role:** Restricted to Admin (matching `docs/architecture.md` §5.2 and `POST /operations/qualification-settings`).
7. **Unified window setting across fit scoring:** `growth_ops.py` qualification calls and `worker.py::run_nightly_fit_recalculation()` remain on env defaults / `(4, 9)` outside R5-06's listed Touches.

---

## 6. Manual UAT Scenarios (Not Yet Executed by Human)

| ID | AC | Persona | Steps | Expected Result |
| --- | --- | --- | --- | --- |
| UAT-R506-1 | AC3 | Admin, Manager, SDR | Sign in as Admin on `/operations`, view **Planning window bounds** (`4` to `9`). Verify invalid (`10` to `4`) fails `400` and Manager/SDR receive `403`. Update to `3` to `10` and save, then restore `4` to `9`. | Bounds persist and audit (`planning_window_updated`); non-admin denied. |
| UAT-R506-2 | AC2 | Manager / Admin | Open `/assignment`, filter Owner status to **In window - unassigned**. | Only non-suppressed unassigned accounts whose next event lies within configured months show `In window - unassigned` badge; out-of-window and assigned accounts are excluded. |
| UAT-R506-3 | AC1 | Admin / SDR | Run offline timing-trigger harness once, then run a second time on the same day; open `/today` as assigned SDR. | Creates **one** task titled `Event in planning window: {event} on {date}` for inactive assigned in-window account; skips recently contacted (`<30d`) and out-of-window accounts; second run creates `0` duplicates. |
| UAT-R506-4 | AC1, AC3 | SDR | Change planning window bounds to exclude the test account's event date and check `/today` planning cue. | `/today` reflects the DB-configured window bounds immediately. |
