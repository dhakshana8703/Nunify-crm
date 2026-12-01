# R2-05 Today queue

[Goutham's SDR core story](stories/02_R2a_sdr_core.md#r2-05-today-queue-sdr-home) defines the five checks. R2-03 activity logging and R2-04 tasks are available in the starting release `48eae07`.

| Check | Observable result |
|---|---|
| R2-05.1 | SDR sign-in lands on Today. A peer's account stays outside their queue. |
| R2-05.2 | Personal Today shows populated sections in the order Replies and inbound, Tasks due today and overdue, Accounts in the timing window, then Newly assigned accounts. Search, sorting and pagination preserve this order. A named reply requires a live contact whose current outreach status is Replied, an unreviewed inbound reply and no later outbound activity to that contact. An inbound without a contact stays available for manual review. Use saved timestamps and use IDs to order activity at the same time. Exclude future activity from these decisions. An active task uses the permanent owner's calendar. The planning window uses the rep's local date, the configured defaults of 4 through 9 calendar months inclusive, and no recorded activity in the preceding 30 days, including the cutoff. A newly assigned account has a saved current assignment and no activity on or after that assignment. |
| R2-05.3 | Each row shows the company, available authorized contact, reason and date context. Display the saved task due date or event date and identify rows with no due date. Existing Open, Log activity, snooze and Done actions work where applicable, and a reply without a named contact can be reviewed. A delegated task alone grants task actions and keeps contact names, private notes and company links out of the row. Recheck current authorization when marking an inbound reviewed. Coverage ending at tomorrow's start gives no access to tomorrow-only tasks. |
| R2-05.4 | Above the personal Today queue, show Touches today, Replies this week and Positives this month, including zeros. Use the SDR's local calendar, Monday as the start of the week, and the current observation as the upper bound. Touches count saved outbound activity by the SDR. Replies count saved inbound reply outcomes recorded by the SDR, plus existing automated webhook replies attributed to the account's current permanent owner. Positives count saved handoffs requested by the SDR, once each, independently of delivery status. Search and queue pagination do not change totals. |
| R2-05.5 | Personal Today has a visible empty state for a new SDR, a fully worked queue or an empty search. |

The existing Manager/Admin Team queue, SDR filter, task ownership and Tomorrow screens retain their established flows. Use the existing source-independent CRM records. Business-time and work selection rules belong in the core. SQL and rendering stay in adapters. No schema change is expected.

An activity-generated follow-up title can contain a contact name. In task-only rows and search, use a generic title for activity-linked tasks whose saved title matches the default `Follow up with …` format. Preserve other titles under the existing R2-04 task access rule.

## Baseline and tests

The current deployment candidate has landing and empty states. Check for the flat section order, unguarded planning window, outdated or future reply rows, missing task contact context and missing counters before changing code. Verify with disposable SQLite and PostgreSQL, including dates across midnight, month-end bounds, recent and old activity, peer restrictions, held or deleted contacts, and delegated tasks.

The baseline reproduced the missing grouping, row contact context and counters. Four queue tests failed on reply state and time bounds, the planning cutoff, future and current assignments, and coverage ending at midnight. The existing review route returned HTTP 303 after a test user was deactivated during the request. The same check expects HTTP 403 and no saved review.

A fifth agenda test reproduced a contact name in an activity-linked default title on a delegated task-only row. After masking that title at the shared data projection, 20 agenda, activity-core and workflow-core tests passed.

| Test selection | Observed result |
|---|---|
| Agenda, rendered Today, counters, reply actions, existing workflow, task, activity, permission, suppression, campaign and architecture checks | 61 SQLite and core tests passed in 183.102 seconds before the final generated-title privacy fix. |
| R2-05 agenda, rendered Today, counter and reply-action suites plus existing Manager queue tests | 20 disposable PostgreSQL 17.12 tests passed in 129.936 seconds before the final generated-title privacy fix. Temporary schemas were removed and the server stopped. |
| Final R2-05 agenda, Today UI, counters and reply-action suites plus workflow, task UI, Manager queue and architecture checks | 33 SQLite and core tests passed in 131.223 seconds. |
| Final R2-05 agenda, Today UI, counters, reply actions and existing Manager queue tests | 21 disposable PostgreSQL 17.12 tests passed in 117.198 seconds. Temporary schemas were removed. |

All five R2-05 checks have local evidence. GitHub publication and the signed-in Render check are pending.
