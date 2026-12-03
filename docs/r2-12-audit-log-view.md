# R2-12.3 Admin audit log

## Requested usability improvement - visible change summaries

Each audit entry has a plain-language summary above its collapsed **Before and after** details. For example, a recorded transfer reads “Account owner changed from Riya Rao to Arjun Mehta.” Resolve saved owner IDs to current display names, including inactive users. Distinguish duplicate names, fall back to the recorded ID when a name is unavailable, and distinguish an explicitly unassigned owner from missing historical evidence.

Use the recorded action and available facts for other entries, such as the number of rows exported, a role change or a quota change. Unknown actions and missing values must remain readable without inventing changes or exposing additional contact data or credentials. Preserve original audit rows, filters, Admin-only access and the expandable snapshots. Check the summary in a signed-in browser at desktop and mobile widths.

Verified December 3 on disposable data. The two new signed-in route checks failed on the earlier screen, as did the browser transfer check. The final revision passed 33 formatter and SQLite regression tests, 10 PostgreSQL UI tests and two signed-in Edge workflows. After a Manager assigned Riya and transferred ownership to Arjun, the Admin could read the sentence at 1440 and 320 pixels before expanding the details, including after refresh.

[R2-12](stories/03_R2b_sdr_completion.md#r2-12-audit-log-migration) requires an Admin view with filters by user, action and date. The Admin navigation opens `/audit-log`. The R2-12 write adapter supplies the migrated structured audit records.

An active Admin can open **Audit log** and identify the actor, action, entity, timestamp, and observed before and after snapshots. Missing snapshots remain visibly unavailable. The view uses the Admin's calendar for date filters and timestamps. An inclusive end date excludes the next day's midnight. Invalid date ranges return a visible error.

User, action and date filters combine with a text search over actor and event metadata. Search respects the entered text as a literal substring and skips snapshot content. Recent or oldest ordering uses event ID to resolve timestamp ties. The view paginates at 25, 50 or 100. This route denies Manager, SDR and AE requests on the server. Snapshots are escaped for display.

Verify the new route first against the released behavior, then exercise role denials, local-date boundaries, combined controls, page boundaries, historical rows with unavailable snapshots, and escaped data in disposable SQLite and PostgreSQL.

## R2-12.3 verification cases for this increment

- An Admin with two actors of the same name can distinguish them in the user filter and in matching rows by the CRM user ID. Historical entries for an inactive actor remain selectable. An unknown user ID or action in a bookmarked URL must give an explicit invalid-filter message. Every accepted filter must be reflected in the controls.
- A saved Admin session loses access on the next request after the user's role is downgraded or their login is deactivated. This check includes previously usable filtered URLs.
- An inclusive local date spanning the autumn clock change includes both occurrences of the repeated hour, excludes the following midnight, and orders by the instant at which the action occurred.
- An unverified historical timestamp remains readable in the unfiltered list with its original value. It follows verified times in both sort orders and is excluded when a local date is selected.
- On a phone and on desktop, an Admin can apply the three filters together, expand a snapshot using the keyboard, read a long value without losing the page controls, and see the same result after refreshing.

## Earlier verification

- The baseline returned HTTP 404 to a signed-in Admin for the new view.
- The three final SQLite checks passed in 33.676 seconds. They covered the Admin view and navigation, direct denied requests from Manager, SDR and AE, inclusive local-date boundaries, before and after fields, escaped snapshots, literal search and stable pagination.
- A signed-in Edge browser session tested the real CSV export and soft-delete flows against synthetic records on localhost. The subsequent Audit log showed the persisted export and delete. The action and date filters left the delete row, and expanding its details showed the before and after deletion timestamp. A separate signed-in Manager session received HTTP 403.

The evidence JSON and screenshot from Edge are in `instance/release2-workspace-browser/run-90eb98c53206/verified.json` and `instance/release2-workspace-browser/run-90eb98c53206/admin-audit.png`. The browser used a disposable SQLite fixture. The three audit-view tests also passed on a disposable loopback PostgreSQL 17.12 cluster. The focused run checked Admin navigation and route permissions, combined user/action/date filtering, and pagination, sorting and snapshot escaping. The hosted Admin audit view still requires release verification.

## Verification on 2026-12-03

- Before the fixes, the eight SQLite test methods produced four assertion failures and one schema error. They exposed identical labels for different users, silently ignored filter choices in the form, identical display times during a repeated local hour, and missing handling for unverified dates. Revoked privileges already took effect on the next request.
- After the fixes, `test_r212_audit_log_ui.AuditLogUiTest` passed all eight methods in 61.962 seconds on a disposable SQLite database. The same methods are inherited by `PostgresAuditLogUiTest` for PostgreSQL verification.
- `tests/browser/check_r212.py` passed in 25.461 seconds using a signed-in Edge browser and a disposable local database. An Admin exported fixture accounts through Assignments, selected the CSV-export action and read its saved scope. At both 1440 and 320 pixels wide, the test combined user, action and both date bounds, refreshed the results, opened and closed snapshots using the keyboard and checked that a long value caused no horizontal overflow. Manager, SDR and AE sessions had no audit navigation and received HTTP 403 at the filtered URL.

To demonstrate this screen, sign in as Admin, open **Audit log**, select a user, an action and a date on which that action occurred, then select **Apply**. Open **Before and after** on an entry. The local time includes its UTC offset. For an export, the entry reports the scope and row count.
