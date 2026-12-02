# R2-12.3 Admin audit log

[R2-12](stories/03_R2b_sdr_completion.md#r2-12-audit-log-migration) requires an Admin view with filters by user, action and date. The baseline route and navigation are missing. The R2-12 write adapter supplies the migrated structured audit records.

An active Admin can open **Audit log** and identify the actor, action, entity, timestamp, and observed before and after snapshots. Missing snapshots remain visibly unavailable. The view uses the Admin's calendar for date filters and timestamps. An inclusive end date excludes the next day's midnight. Invalid date ranges return a visible error.

User, action and date filters combine with a text search over actor and event metadata. Search respects the entered text as a literal substring and skips snapshot content. Recent or oldest ordering uses event ID to resolve timestamp ties. The view paginates at 25, 50 or 100. This route denies Manager, SDR and AE requests on the server. Snapshots are escaped for display.

Verify the new route first against the released behavior, then exercise role denials, local-date boundaries, combined controls, page boundaries, historical rows with unavailable snapshots, and escaped data in disposable SQLite and PostgreSQL.

## Observed evidence

- The baseline returned HTTP 404 to a signed-in Admin for the new view.
- The three final SQLite checks passed in 33.676 seconds. They covered the Admin view and navigation, direct denied requests from Manager, SDR and AE, inclusive local-date boundaries, before and after fields, escaped snapshots, literal search and stable pagination.
- A signed-in Edge browser session tested the real CSV export and soft-delete flows against synthetic records on localhost. The subsequent Audit log showed the persisted export and delete. The action and date filters left the delete row, and expanding its details showed the before and after deletion timestamp. A separate signed-in Manager session received HTTP 403.

The evidence JSON and screenshot from Edge are in `instance/release2-workspace-browser/run-90eb98c53206/verified.json` and `instance/release2-workspace-browser/run-90eb98c53206/admin-audit.png`. The browser used a disposable SQLite fixture. The three audit-view tests also passed on a disposable loopback PostgreSQL 17.12 cluster. The focused run checked Admin navigation and route permissions, combined user/action/date filtering, and pagination, sorting and snapshot escaping. The hosted Admin audit view still requires release verification.
