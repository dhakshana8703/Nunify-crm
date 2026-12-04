# Release 2 acceptance audit

Audit opened on 2 December 2026. Goutham's original [Release 2a stories](docs/stories/02_R2a_sdr_core.md), [Release 2b stories](docs/stories/03_R2b_sdr_completion.md) and the [architecture](docs/architecture.md) define the requirements. Each initial matrix records the implementation, existing evidence, gaps and corrective work. Local verification and hosted readiness are recorded separately.

**4 December clarification for R2-07.6.** The earlier local unlock test populated the CRM contact's Apollo ID directly. On a copy of the saved CDMMEDIA data, all four contacts had IDs in the Cvent import records only, and the old screen offered zero unlock buttons. The corrected local tests now cover those saved IDs, an SDR selecting one person, the Manager search, quota and refresh. A signed-in check of the corrected hosted build is pending. [Browser regression](tests/browser/check_r108_saved_contacts.py#L21).

## Verified starting point

- GitHub `crm-pilot` was verified at `0c3d951307e91f2f08c81200f9e47f03052900c6`. The audit uses a detached worktree from that exact commit.
- The existing Render service returned HTTP 200 from `/healthz` and redirected the new `/assignment/requests` route to sign-in. The exact deployed SHA and active Neon endpoint require the authenticated Render Deploys and Environment views. The last corroborated database selection was `r2-demo` on 30 November. That report is historical evidence.
- The previous checklist counted a plain Overdue label and correct ordering as proof of highlighting. A rendered comparison reproduced the visual gap. The earlier readiness statement is superseded by this audit.
- The original ten-second call and one-minute notification targets are retained in the source stories. The active engineering brief retired numeric timing gates. Browser measurements are evidence for the specific scenario and are recorded separately from a general operator-time guarantee.

## Initial acceptance matrices

| Scope | Original criteria, baseline implementation, tests and gaps |
|---|---|
| R2-01 to R2-03 | [Roles, outreach status and activity log](docs/release-2-audit-r201-r203.md) |
| R2-04 | [Tasks and next actions](docs/release-2-audit-r204.md) |
| R2-05 to R2-08 | [Today, My Accounts, Account page and Contact page](docs/release-2-audit-r205-r208.md) |
| R2-09 to R2-12 | [Quota, Mark Positive, Assignments and audit log](docs/release-2-audit-r209-r212.md) |

Use a fresh disposable account for each opt-out, bounce and positive scenario. Local browser evidence uses synthetic records and offline providers. The hosted demo remains subject to verification of the current Render deployment and database target.

## Corrections in the candidate

| Story | What the audit found and corrected |
|---|---|
| R2-01 | Several protected writes could proceed with a role revoked after request authentication. The affected transaction boundaries now recheck the stored actor and enforce the existing access rules. The original route matrix and direct allow and deny tests exercise these checks. |
| R2-02 | The status, independent Apollo state and suppression behavior are exercised through the saved records, rendered filters and opt-out denial. |
| R2-03 | Added evidence for every required outcome and all five activity channels. A signed-in browser exercised keyboard logging, persisted reply and stage, and the Tomorrow task. |
| R2-04 | Added a visible Overdue badge and row styling across the four task surfaces. Confirmed existing replay protection and the separate fresh-submission behavior. |
| R2-05 | A covering rep could see their peer's work marked newly assigned. Corrected the classification while preserving authorized replies and follow-ups. |
| R2-06 | Added the saved fit score to owned account rows as specified in the architecture. |
| R2-07 | Excluded company-only and blank Cvent evidence identifiers from event displays, counts and the event API. A real legacy event with optional evidence fields missing remains readable. |
| R2-08 | The signed-in contact walkthrough exercises editing, Wrong person, manual add and same-account duplicate rejection. The Mark Positive entry point uses the R2-10 correction. |
| R2-09 | Added the exact quota field migration, the Admin Team edit and SDR remaining/reset display, with local calendar limits and staff exemptions. |
| R2-10 | Added the complete Mark Positive modal, conditional meeting time and 30-character minimum, pending HubSpot status, local Positive states, staff notification, and internal AE/manager email delivery through the worker. |
| R2-11 | Added pool filters, the desktop pool and rep-capacity layout, and durable assignment periods that keep ownership changes and open-task transfers in one transaction. |
| R2-12 | Added structured, whitelisted audit snapshots and the Admin-only searchable filter view. Local browser evidence shows actual export and soft-delete actions in the saved log. |

## Signed-in browser evidence

- The local `instance/release2-browser` harness uses six separate Edge sessions for Pilot Admin, Pilot Manager, Riya, Arjun, Neha outside the manager's team, and an AE. It exercised role changes, manager export scope, direct peer URL and API denials, keyboard activity logging, reply and stage updates, and opt-out protections. The first verified no-answer and Tomorrow submission took 1.258 seconds on the disposable fixture.
- `instance/release2-browser/r204-overdue.png` shows an overdue task and a task due today. Edge computed the overdue background as `rgb(255, 247, 237)`, a visible amber inset accent, and badge weight 700. The due-today row retained a transparent background and weight 400.
- The local browser records in `instance/release2-workspace-browser/run-90eb98c53206/verified.json` cover seven groups across Today, My Accounts, Account, Contact, staff requests, peer denials and Admin audit. The signed-in Admin generated a local CSV and soft-deleted a synthetic contact, then found both entries and filtered the deletion by action and date. `admin-audit.png` shows the expanded entry. Manager's direct audit URL returned 403.
- In the expanded six-role run, the Manager filtered 20 qualified India accounts and confirmed a ten-per-SDR allocation. Edge loaded the desktop layout with the account pool on the left and capacity on the right at 1,440 px. Arjun and Riya saw their allocated rows in separate browser sessions. The Admin filtered the 20 changes by actor, action and date, then expanded the assignment state. `instance/release2-browser/r211-assignment-layout.png` shows the layout.
- The local `instance/release2b-browser-ef8a9a78deaa435680f6edcecad5fa04/verified.json` records three signed-in Release 2b scenarios. Admin changed quota from 25 to 9 and Riya's Today reflected it. Riya used the Contact Mark Positive modal and submitted a booked meeting. The Manager saw the in-app notice and Delivered/Pending columns. The assigned AE opened the saved detail. The local mail sink captured the internal notifications.
- A separate timed booked-meeting submission completed and reached the deterministic SMTP sink in 3.870 seconds. A signed-in repeat also confirmed the local pending handoff became visible to the selected AE after successful offline delivery. The live SMTP provider was disabled throughout those checks.

## Candidate acceptance outcome

Statuses below describe the local candidate. The original criteria and exact implementation and regression references remain in the linked baseline sections. Hosted verification applies separately to each criterion.

| Criteria | Local outcome and evidence |
|---|---|
| R2-01.1, .2, .3a–d, .4, .5 | Pass. The role, scope, pool and typed route inventory checks match the six-session browser evidence and the regressions for a revoked write actor. The original optional standalone AE history and later source/HubSpot features keep their documented boundaries. |
| R2-02.1–.5 | Pass. Saved default and badge/filter behavior, Apollo state independence, bounced and opt-out holds, suppression and rejected downstream actions have regression and browser evidence. |
| R2-03.1–.7 | Pass locally. The activity-record and outcome assertions cover all five channels. The browser measured the keyboard no-answer/Tomorrow flow, reload and contact binding. Saved first outbound and reply flows changed the expected stage. |
| R2-04.1–.5 | Pass locally. The task and assignment suites cover lifecycle, task ownership, timezones and retained history. Edge and the four-surface markup check close the previously failed overdue criterion. Specific historical hosted duplicate-looking tasks still need record-level inspection. |
| R2-05.1–.5 | Pass locally. Sign-in, section order, populated rows, quick actions, counters and empty state are covered. Tests and Edge verify the current owner/coverage distinction. |
| R2-06.1–.5 | Pass locally. Owned account facts including score, filter/sort, staff request persistence and denied exports/deletes are covered. |
| R2-07.1–.7 | Pass locally. Browser and fixture checks cover source evidence, event order, P1/P2/Other and timeline, and the account actions and reason validation. Event-role badges and persona-configured enrichment depend on R1-10 and R1-12 respectively. |
| R2-08.1–.4 | Pass locally. The contact fields, status and actions are rendered in scope. Manual contact edits and add survive reload, while duplicate submissions are rejected. The Mark Positive modal is exercised in the handoff scenario. |
| R2-09.1–.4 | Pass locally. Migration preserves known prior values, Team saves the exact quota, the header and cap error report the remaining/reset values, and the regression checks local midnight and staff exemptions. |
| R2-10.1–.6 | Pass for the offline local flow. Form validation, local states, pending HubSpot, in-app notice and assigned-AE visibility are verified. Test mail recordings verify recipients and content. The existing physical fields `requested_by`, `outcome` and `context` hold the specified actor, type and note. Hosted SMTP configuration and a timed live delivery are unverified. HubSpot remains a Release 3 dependency. |
| R2-11.1–.6 | Pass locally. The qualified region/type path, preview and cap, capacity metrics, direct assignment and transfer, and the ownership history have automation plus signed-in browser evidence. The All accounts view remains available for direct assignment and reassignment. |
| R2-12.1–.3 | Pass locally. The write-through audit schema, required action snapshots, searchable Admin-only view and filtering have test coverage. Browser proof includes genuine local export, deletion, assignment and direct role denials. |

## Migration and hosted readiness

R2-09 renames the prior quota field while retaining known values. R2-10 adds a separate pending HubSpot status and keeps prior delivery receipts. R2-11 adds assignment periods and backfills auditable historical values. R2-12 adds the structured audit table and projects the available historical events. Local tests exercise upgrades from prior schemas, repeat initialization and record preservation. The PostgreSQL runs used a disposable loopback PostgreSQL 17.12 server. The broad run confirmed temporary-schema cleanup and server shutdown. Neon rehearsal of the combined candidate is open.

Production readiness is open until the exact deployed revision and active Neon endpoint are confirmed, the new migrations are rehearsed on a designated Neon branch, and the authorized hosted smoke and mailbox checks pass. The local fixture data and provider settings have no deployment authorization.

## Regression results

| Run | Passed | Failed | Skipped | Evidence |
|---|---:|---:|---:|---|
| Broad SQLite and core integration run started during the final handoff changes | 190 | 1 | 88 | 279 tests in 1,261.890 seconds. The failing handoff test observed 400 during note validation instead of 403 on an unauthorized contact. The final candidate authorizes the target before validating the note. PostgreSQL ran separately. |
| Final targeted SQLite rerun | 23 | 0 | 0 | 71.235 seconds on the final code candidate. Includes the failing handoff permission case, handoff validation and delivery, visual-overdue markup, assignment replay and allocation, and structured audit writes and UI. |
| Targeted roles, outreach and activity | 57 | 0 | 0 | Targeted route, scope, form, migration and integration tests. A separate expanded five-channel outcome case also passed. |
| Broad local PostgreSQL run started before the event fixture correction | 115 | 2 | 0 | 117 tests in 1,265.664 seconds across Release 2 and selected Release 1 regressions. The failures were `test_r2072_company_and_blank_cvent_evidence_never_appear_as_events` and `test_r2073_legacy_event_without_optional_evidence_keys_is_readable`. Both passed in the corrected run below. |
| Focused local PostgreSQL for quota, handoff and audit write | 13 | 0 | 0 | PostgreSQL 17.12. Temporary-schema check passed and the local server stopped. |
| First focused PostgreSQL workspace/audit view run | 6 | 2 | 0 | Both failures used event IDs obtained through a SQLite-specific `lastrowid` assumption. |
| Corrected PostgreSQL event fixture rerun | 2 | 0 | 0 | 28.485 seconds. Source IDs obtained by their saved unique key. Account page and API checks passed. |

These are overlapping runs. The final targeted runs exercised the corrected failures. The two broad runs were started before those corrections and have their original outcomes above. No external notifications or live Apollo calls were made during verification.

## Local commits and changed files

Verified code and test candidate `e8b341bb82e66cc28c5bffb1d4504d44e2a0b4a5`. The audit and walkthrough are committed separately.

- 62d42cf R2-04 Highlight overdue tasks across follow-up views
- d48fe93 R2-05 Keep temporary coverage out of new assignments
- 49f1b48 R2-06 Show the saved fit score in My Accounts
- 4570662 R2-07 Keep account event evidence on real saved events
- f6f0966 R2-11 Add qualified pool filters and ownership history
- dc4a001 R2-03 Verify required activity outcomes and persisted records
- edaeed5 R2-01 Recheck stored roles inside protected transactions
- 5207f8d R2-09 Manage and display ledger-based SDR unlock quotas
- 239afad R2-10 Complete Mark Positive and internal handoff delivery
- e5cee84 R2-12 Store and browse structured sensitive-action audits
- e8b341b R2-07 Resolve event fixture IDs across both SQL engines

The code and test candidate changes 80 files.

- `account_merge_store.py`
- `account_names.py`
- `account_profile.py`
- `account_store.py`
- `app.py`
- `assignment_history_store.py`
- `assignment_store.py`
- `audit_log_read_store.py`
- `audit_log_store.py`
- `audit_log_web.py`
- `campaigns.py`
- `credit_reporting_web.py`
- `crm_core/agenda.py`
- `crm_core/assignment.py`
- `crm_core/calendar_dates.py`
- `crm_core/growth.py`
- `crm_core/handoffs.py`
- `crm_core/my_accounts.py`
- `crm_core/source_runs.py`
- `crm_core/task_fields.py`
- `cvent_reads.py`
- `docs/r2-01-permissions.md`
- `docs/r2-04-tasks.md`
- `docs/r2-09-unlock-quota.md`
- `docs/r2-10-local-handoff.md`
- `docs/r2-11-assignments.md`
- `docs/r2-12-audit-log-view.md`
- `docs/r2-12-audit-log.md`
- `docs/release-2-audit-r204.md`
- `docs/workflow-delivery.md`
- `growth_ops.py`
- `growth_store.py`
- `handoff_email.py`
- `handoff_store.py`
- `my_accounts_store.py`
- `postgres_store.py`
- `record_deletion_store.py`
- `sales_extensions.py`
- `scraper_ingest.py`
- `scraper_intake_store.py`
- `source_ops.py`
- `source_review.py`
- `source_run_store.py`
- `static/handoff.js`
- `static/workflow.css`
- `team_store.py`
- `templates/assignment.html`
- `templates/audit_log.html`
- `templates/base.html`
- `templates/contact.html`
- `templates/my_accounts.html`
- `templates/operations.html`
- `templates/sales_account.html`
- `templates/sales_handoff.html`
- `templates/sales_handoffs.html`
- `templates/team.html`
- `templates/today.html`
- `templates/today_queue_row.html`
- `templates/workflow_account.html`
- `templates/workflow_ui.html`
- `tests/test_bulk_assignment.py`
- `tests/test_growth_ops.py`
- `tests/test_pilot_users.py`
- `tests/test_r102_merge_ui.py`
- `tests/test_r201_route_permissions.py`
- `tests/test_r203_activity_dialog.py`
- `tests/test_r204_ui.py`
- `tests/test_r205_today_ui.py`
- `tests/test_r206_account_list.py`
- `tests/test_r206_account_metrics.py`
- `tests/test_r207_evidence.py`
- `tests/test_r208_contact_handoff.py`
- `tests/test_r209_daily_quota.py`
- `tests/test_r210_mark_positive.py`
- `tests/test_r212_audit_history.py`
- `tests/test_r212_audit_log_ui.py`
- `tests/test_sales_extensions.py`
- `worker.py`
- `workflow_store.py`
- `workflow_web.py`
