# R2-06 My Accounts

[Goutham's SDR core story](stories/02_R2a_sdr_core.md#r2-06-my-accounts) is the acceptance source. The starting release is `808d2d3`. This story depends on R2-01 role and account permissions.

| Check | Observable result |
|---|---|
| R2-06.1 | The SDR's default list shows only their permanently owned accounts. Each row shows name, domain, type, platform, next event, saved event count, stage, saved fit score, saved leads unlocked / total, last touch date and open tasks. The account identity and source evidence remain readable at desktop widths when all metrics are present, and the row stacks at narrow widths instead of collapsing text into single-character columns. Existing temporary Coverage and read-only Unassigned pool remain separate choices. Unknown access filters fall back to the appropriate default. |
| R2-06.2 | The owned list can be narrowed by Stage, Type, Next event window and name or domain together before paging. Apply the same filters in explicit Coverage. Date buckets use the viewer's local date and calendar months. The 0–3 bucket starts today and ends before +4 months, 4–9 ends before +10, and 10–18 ends before +19. None matches accounts without a valid upcoming date. Dates beyond the buckets remain visible in the unfiltered list. |
| R2-06.3 | Upcoming events sort earliest first by default, followed by accounts without a date. Within each equal date, accounts without recorded activity come first, followed by name and ID for stable paging. Alternative sorts work within the same account scope. |
| R2-06.4 | An active SDR sends a request from My Accounts or the Unassigned pool, with an optional note. An in-app notification appears in a staff request inbox accessible from Assignments for active managers and admins. A request is a notification for manual assignment. Repeat submission with the same form key and note produces one request. A changed replay is rejected. Enforce current role and CSRF on the server. |
| R2-06.5 | My Accounts exposes no export or bulk-delete action to an SDR. Staff-only routes keep enforcing their existing permissions. |

Count attached saved Cvent event records and non-archived leads, with the unlock count based on their saved unlock flag. Count open and snoozed follow-ups with a valid active contact or no linked contact. A last touch is the latest logged inbound or outbound interaction through the current observation, displayed on the rep's calendar. An internal note counts as activity for sorting and has no touch date. Use saved platform facts, including available platform detail. Missing data stays marked unavailable. Suppressed accounts and the restricted pool follow their current account access rules.

If the next-event fact is from a different calendar day, the read model falls back to valid dated event records. Synthetic Cvent company rows and rows without an event identifier are excluded from both the event count and the next-event fallback.

Goutham leaves notification transport and routing open. This implementation uses the existing durable audit store for a staff-only inbox. Active managers and admins have the same visibility as the Assignments workspace. No provider is involved, and an optional note is trimmed and limited to 2,000 characters. Keep the sender, note, request key and timestamp with the saved event. The inbox is searchable and paginated.

## Baseline and checks

The baseline has partial account details, name/domain search and selectable sorting. It defaults to sort by name and includes Coverage in its default scope. No request inbox exists. Existing SDR export/delete restrictions already apply. Reproduce the missing behaviors with disposable fixtures before implementation, then rerun the new tests and existing permissions, coverage and assignment workflows on SQLite and PostgreSQL.

| Check | Implementation | Regression checks |
|---|---|---|
| R2-06.1 | `workflow_web.my_accounts`, `crm_core/my_accounts.py`, `my_accounts_store.py`, `templates/my_accounts.html`, `static/workflow.css` | `test_r206_account_list`, `test_r206_account_metrics`, `test_r106_account_facts`, `test_workflow` |
| R2-06.2 | `crm_core/my_accounts.py`, `crm_core/calendar_dates.py` | `test_r206_account_list` |
| R2-06.3 | `crm_core/my_accounts.py` | `test_r206_account_list`, `test_r205_today_ui` for the shared calendar behavior |
| R2-06.4 | `crm_core/account_requests.py`, `account_request_store.py`, My Accounts and Assignments routes | `test_r206_account_requests`, `test_r201_route_permissions` |
| R2-06.5 | Existing account permissions and the My Accounts template | `test_workflow`, `test_r201_route_permissions`, `test_r201_sales_visibility` |

## Verification on 1 December 2026

The baseline passed the SDR access controls and reproduced the missing account list behavior and requests. One additional regression showed a dated synthetic company row displacing the real upcoming event when the account snapshot rolled over. The shared next-event read and list metrics now use the same event eligibility check.

- `python -B -m unittest -v` passed 62 SQLite and core cases in 216.263 seconds. The run selected the three R2-06 suites and the R1-06 facts, workflow, route permissions, sales visibility, suppression, Today, team queue, saved-source and core-boundary suites.
- `python -B -m unittest -v` passed 31 PostgreSQL cases in 167.215 seconds on a disposable PostgreSQL 17.12 server. The run selected all three R2-06 PostgreSQL suites and the account facts, sales visibility, Today UI and team queue PostgreSQL suites. Temporary-schema cleanup passed.
- Each of the five checks has local passing evidence. The feature uses existing tables and requires no schema change. GitHub publication and a signed-in Render check are pending.

## Layout regression verification on 2 December 2026

After the saved fit score was added, the generic `1fr auto` row layout let the metric list claim its full intrinsic width and collapse the account identity and source evidence into single-character columns. A regression check now requires a readable identity track when metrics are present. The account row reserves a 15-rem identity track beside a bounded metric track at desktop widths and uses the existing one-column layout below 52 rem.

- The seven SQLite `MyAccountsUiTest` cases passed, including the new layout contract and saved fit score checks.
- The complete R2-06 feature group ran 28 cases: 14 SQLite checks passed and the 14 PostgreSQL variants skipped because no disposable PostgreSQL URL was set. This CSS/template correction has no schema or database-provider behavior.
- A signed-in local Edge check rendered the row at 1440 by 950 and 780 by 950. The desktop identity track measured 240 px beside the metrics, and the narrow row stacked with a 403.84 px identity track inside a 448.63 px row. The browser workflow also completed assignment, audit, quota and handoff checks without a failure.

> **Global scoring policy note:** Existing stored fit scores remain displayed in My Accounts (with `(paused)` context where applicable) while `scoring_enabled` is `OFF`; unscored assigned accounts remain fully workable. See [adr-scoring-policy.md](adr-scoring-policy.md).
