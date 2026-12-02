# R2-04 Tasks and next actions

Goutham's R2-04 in `docs/stories/02_R2a_sdr_core.md` is the acceptance source. R2-03 supplies the existing log activity form. Keep the required snooze controls available to the people doing the follow-up.

| Check | Observable acceptance |
|---|---|
| R2-04.1 | Each task stores kind, optional note, date and timezone-aware due timestamp, status, creation and completion times, company, optional person and assigned user. Preserve existing `owner_id`, `due_on` and `title` as the task owner, calendar day and title. Fill trustworthy historical dates from saved links and audit events. Unknown historical timestamps remain blank. |
| R2-04.2 | A dated activity creates a linked task with the activity's channel kind and note. Account and contact forms accept a task kind and note. An old form can still save. A replay creates one task, and a changed replay is rejected. |
| R2-04.3 | An authorized rep or staff member can complete or snooze active work. Snooze offers one day, three days, one week or a custom date. A Manager can assign one open or snoozed task to an active SDR. Assignment is audited and stale forms are rejected. |
| R2-04.4 | Open or snoozed tasks due before the company owner's local date have a visually distinct row and an Overdue badge when displayed in Today, Team queue or the account and contact follow-up lists. A task due today or completed has neither cue. The overdue row remains ahead of due-today work in the default task order. An SDR sees tasks delegated to them in Today. Suppressed and deleted records remain outside actionable work. |
| R2-04.5 | Permanent account transfer moves its open or snoozed tasks to the new owner in the same transaction and retains completed tasks and history. |

Due dates are calendar days. Store the start of that calendar day with the timezone offset for the permanent account owner's timezone at the time the due date is set. For a legacy task, derive this representation from its saved due day and current owner timezone. Queue dates continue to follow the account owner's calendar. Completion records the actual UTC time of the first successful completion. Individual task assignment does not transfer the company or its contacts. An SDR who receives a task without company access can see the task title, company label, due date and task controls. Company and contact details and activity logging still require the existing account access. Existing coverage may manage work assigned to the permanent owner while it is active.

Keep roles, eligibility and task decisions in the core. SQL schema, queries and transaction writes remain in adapters. Verify the gaps against the old routes before changing code. Rehearse the upgrade on disposable SQLite and PostgreSQL, then on a designated Neon branch before authorizing delivery.
