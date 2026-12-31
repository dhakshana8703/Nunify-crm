# R2 Acceptance Criteria Traceability Matrix (Baseline Pre-UAT)

- **Branch / Start Commit:** `r2-consolidated-agy` at `34fa18fe869359ea25b244d433b209623fb8f970`
- **Original Story ACs:** `62` (`43` in Release 2a + `19` in Release 2b) + `12` Demo Checklist items = **`74` total checkboxes**

| Story | AC ID | Original Requirement Summary (Compound Conditions Noted) | Individual Spec | Automated Tests |
| --- | --- | --- | --- | --- |
| R2-01 | R2-01.1 | `users.role` supports `admin`, `manager`, `sdr`, `ae`; rejects invalid roles; sign-in loads active role | `docs/r2-01-permissions.md` | `test_r201_team_roles.py` |
| R2-01 | R2-01.2 | Middleware checks role + ownership on every route (CSRF on browser writes; machine auth on integrations) | `docs/r2-01-permissions.md` | `test_r201_route_permissions.py` |
| R2-01 | R2-01.3 | Permission matrix: (a) SDR own `owner_id` read/write, (b) SDR unassigned pool read-only summary (no contacts), (c) SDR no export/delete/config/sources/reassign, (d) Manager admin rights except sources/config/suppression/users | `docs/r2-01-permissions.md` | `test_r201_sales_visibility.py`, `test_r201_exports.py` |
| R2-01 | R2-01.4 | Automated 403 checks: SDR calling peer account, export, delete, config gets 403 with no DB/audit mutation | `docs/r2-01-permissions.md` | `test_r201_route_permissions.py` |
| R2-01 | R2-01.5 | Admin can change user role from `/team` (CSRF, persists ID/history, rejects stale/last-admin, audited once) | `docs/r2-01-permissions.md` | `test_r201_team_roles.py` |
| R2-02 | R2-02.1 | `people.outreach_status` 10 values, default `not_contacted`, invalid rejected | `docs/r2-02-person-outreach-status.md` | `test_r202_migration.py` |
| R2-02 | R2-02.2 | `do_not_contact` auto-set for `opted_out` and `bounced`; blocks campaign add & unlock | `docs/r2-02-person-outreach-status.md` | `test_r202_migration.py`, `test_r202_ui.py` |
| R2-02 | R2-02.3 | Opted-out emails added to R1-01 suppression list (preserving existing rule) | `docs/r2-02-person-outreach-status.md` | `test_r202_ui.py` |
| R2-02 | R2-02.4 | `unlocked` remains separate from `outreach_status` | `docs/r2-02-person-outreach-status.md` | `test_r202_migration.py` |
| R2-02 | R2-02.5 | Status badge shown in People list & contact page; filterable | `docs/r2-02-person-outreach-status.md` | `test_r202_ui.py` |
| R2-03 | R2-03.1 | `activities` table stores required columns including `source` (`manual`/`webhook`) | `docs/r2-03-activity-log.md` | `test_r203_migration.py` |
| R2-03 | R2-03.2 | Outcomes per type: call (6), email (3), linkedin (4); mismatched rejected | `docs/r2-03-activity-log.md` | `test_r203_activity_dialog.py` |
| R2-03 | R2-03.3 | Log activity modal opens from contact, account, and Today queue (type+outcome required; note+next action optional) | `docs/r2-03-activity-log.md` | `test_r203_activity_dialog.py` |
| R2-03 | R2-03.4 | Keyboard-friendly outcome buttons (not dropdowns); original <10s note tracked | `docs/r2-03-activity-log.md` | `test_r203_activity_dialog.py` |
| R2-03 | R2-03.5 | Auto status updates: replied->replied, connected->connected, bounced->bounced, not interested->not_interested, meeting booked->prompts Mark Positive | `docs/r2-03-activity-log.md` | `test_r203_activity_dialog.py` |
| R2-03 | R2-03.6 | Setting next action date creates a linked R2-04 task | `docs/r2-03-activity-log.md` | `test_r203_activity_dialog.py` |
| R2-03 | R2-03.7 | Account `stage` moves to `working` on first outbound, `engaged` on first reply/connected call | `docs/r2-03-activity-log.md` | `test_r203_activity_dialog.py` |
| R2-04 | R2-04.1 | `tasks` table stores kind, due_at, status (`open`/`done`/`snoozed`), note, timestamps, owner/account/person | `docs/r2-04-tasks.md` | `test_r204_storage.py` |
| R2-04 | R2-04.2 | Created from Log activity or manually from account/contact page | `docs/r2-04-tasks.md` | `test_r204_storage.py`, `test_r204_ui.py` |
| R2-04 | R2-04.3 | Complete, snooze (`1d`/`3d`/`1w`/custom), reassign (manager only) | `docs/r2-04-tasks.md` | `test_r204_ui.py` |
| R2-04 | R2-04.4 | Overdue tasks highlighted distinctly ahead of due-today | `docs/r2-04-tasks.md` | `test_r204_ui.py` |
| R2-04 | R2-04.5 | Account reassignment moves open/snoozed tasks atomically to new owner | `docs/r2-04-tasks.md` | `test_r204_storage.py` |
| R2-05 | R2-05.1 | Default landing page for SDR role | `docs/r2-05-today-queue.md` | `test_r205_today_ui.py` |
| R2-05 | R2-05.2 | 4 ordered sections: (1) replies needing response, (2) due today & overdue, (3) 4-9m window no touch 30d, (4) newly assigned no activity | `docs/r2-05-today-queue.md` | `test_r205_agenda.py`, `test_r205_reply_actions.py` |
| R2-05 | R2-05.3 | Row fields & quick actions (log activity, open, snooze, done) | `docs/r2-05-today-queue.md` | `test_r205_today_ui.py` |
| R2-05 | R2-05.4 | Top counters: touches today, replies this week, positives this month | `docs/r2-05-today-queue.md` | `test_r205_counters.py` |
| R2-05 | R2-05.5 | Empty state message when nothing is due | `docs/r2-05-today-queue.md` | `test_r205_today_ui.py` |
| R2-06 | R2-06.1 | 10 columns scoped to `owner_id = self` | `docs/r2-06-my-accounts.md` | `test_r206_account_list.py`, `test_r206_account_metrics.py` |
| R2-06 | R2-06.2 | Filters: Stage, Next event window (0-3/4-9/10-18/none), Type, search | `docs/r2-06-my-accounts.md` | `test_r206_account_list.py` |
| R2-06 | R2-06.3 | Default sort: next event asc, no-activity on top within ties | `docs/r2-06-my-accounts.md` | `test_r206_account_list.py` |
| R2-06 | R2-06.4 | "Request more accounts" notifies managers/admin with optional note | `docs/r2-06-my-accounts.md` | `test_r206_account_requests.py` |
| R2-06 | R2-06.5 | No export, no bulk delete on My Accounts | `docs/r2-06-my-accounts.md` | `test_r206_account_list.py` |
| R2-07 | R2-07.1 | Header facts (name, domain, type, platform, region, members, next event, fit, stage, owner, sources) | `docs/r2-07-account-page.md` | `test_r207_evidence.py` |
| R2-07 | R2-07.2 | "Why this account" panel built from Cvent events + confirmed status | `docs/r2-07-account-page.md` | `test_r207_evidence.py` |
| R2-07 | R2-07.3 | Events list (upcoming first, role badges from R1-10) | `docs/r2-07-account-page.md` | `test_r207_evidence.py` |
| R2-07 | R2-07.4 | Contacts grouped by P1/P2/other with status, email status, LinkedIn, last touch | `docs/r2-07-account-page.md` | `test_r207_evidence.py` |
| R2-07 | R2-07.5 | Account activity timeline (all people, newest first) | `docs/r2-07-account-page.md` | `test_r207_evidence.py` |
| R2-07 | R2-07.6 | Actions: enrich, unlock, add contact, log activity, create task, change stage (Nurture/Disqualified), Mark Positive | `docs/r2-07-account-page.md` | `test_r207_account_stage.py` |
| R2-07 | R2-07.7 | Disqualified requires reason (`wrong fit`/`no events`/`already customer`/`competitor`/`other`) | `docs/r2-07-account-page.md` | `test_r207_account_stage.py` |
| R2-08 | R2-08.1 | Contact page fields (name, title, persona, email+status, phone, LinkedIn, account link, outreach status, timeline, open tasks) | `docs/r2-08-contact-page.md` | `test_r208_contact_details.py` |
| R2-08 | R2-08.2 | Actions: log activity, change status, wrong person, DNC, edit details, Mark Positive | `docs/r2-08-contact-page.md` | `test_r208_contact_writes.py`, `test_r208_contact_handoff.py` |
| R2-08 | R2-08.3 | Add contact manually (`origin = manual`) from account page | `docs/r2-08-contact-page.md` | `test_r208_contact_details.py` |
| R2-08 | R2-08.4 | Duplicate check on email AND LinkedIn URL within account | `docs/r2-08-contact-page.md` | `test_r208_contact_duplicates.py` |
| R2-09 | R2-09.1 | `users.daily_unlock_quota` default 25, editable by Admin in `/team` | `docs/r2-09-unlock-quota.md` | `test_r209_daily_quota.py` |
| R2-09 | R2-09.2 | Enrich/unlock blocked at quota with remaining & local midnight reset | `docs/r2-09-unlock-quota.md` | `test_r209_daily_quota.py`, `test_r209_enforcement.py` |
| R2-09 | R2-09.3 | Remaining quota visible in SDR header | `docs/r2-09-unlock-quota.md` | `test_r209_daily_quota.py` |
| R2-09 | R2-09.4 | Admin and Manager not limited by personal quota | `docs/r2-09-unlock-quota.md` | `test_r209_daily_quota.py` |
| R2-10 | R2-10.1 | Modal required fields (contact, type, meeting_at if booked, note >=30 chars, suggested AE) | `docs/r2-10-local-handoff.md` | `test_r210_mark_positive.py`, `test_r210_submission.py` |
| R2-10 | R2-10.2 | Saves `handoffs` row with `hubspot_status = pending` | `docs/r2-10-local-handoff.md` | `test_r210_mark_positive.py` |
| R2-10 | R2-10.3 | Person -> `positive`; account stage -> `positive` | `docs/r2-10-local-handoff.md` | `test_r210_mark_positive.py` |
| R2-10 | R2-10.4 | Interim email to AE + all managers with contact, note, last 10 activities | `docs/r2-10-local-handoff.md` | `test_r210_delivery.py` |
| R2-10 | R2-10.5 | Manager/Admin notified in-app | `docs/r2-10-local-handoff.md` | `test_r210_mark_positive.py` |
| R2-10 | R2-10.6 | Handoffs list for Admin/Manager with status column | `docs/r2-10-local-handoff.md` | `test_r210_mark_positive.py` |
| R2-11 | R2-11.1 | Left: unassigned qualified accounts with filters | `docs/r2-11-assignments.md` | `test_r211_ui_acceptance.py` |
| R2-11 | R2-11.2 | Right: reps with owned count, open tasks, touches last 7 days | `docs/r2-11-assignments.md` | `test_r211_ui_acceptance.py` |
| R2-11 | R2-11.3 | Assign selected accounts; reassign from one rep to another | `docs/r2-11-assignments.md` | `test_r211_core_hardening.py` |
| R2-11 | R2-11.4 | Rule-based assign: region/type round robin capped at N per rep | `docs/r2-11-assignments.md` | `test_r211_core_hardening.py` |
| R2-11 | R2-11.5 | `assignments` history table (`ended_at` closed on transfer) | `docs/r2-11-assignments.md` | `test_r211_history.py` |
| R2-11 | R2-11.6 | Reassignment moves people ownership & open/snoozed tasks | `docs/r2-11-assignments.md` | `test_r211_core_hardening.py` |
| R2-12 | R2-12.1 | `audit_log` table with id, user_id, action, entity, entity_id, before JSON, after JSON, at | `docs/r2-12-audit-log.md` | `test_r212_audit_integrity.py` |
| R2-12 | R2-12.2 | Logs all 8 categories: exports, deletes, merges, reassignments, role changes, suppression, config, Mark Positive | `docs/r2-12-audit-log.md` | `test_r212_audit_producers.py`, `test_r212_audit_history.py` |
| R2-12 | R2-12.3 | Admin view with filters by user, action, and date | `docs/r2-12-audit-log-view.md` | `test_r212_audit_log_ui.py` |
