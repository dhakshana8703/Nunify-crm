# R2-12 audit log technical specification

Goutham's [R2-12 story](stories/03_R2b_sdr_completion.md#r2-12-audit-log-migration) depends on R2-01. At the start of the December 3 increment, `b14bdc5` already provided the table, action writers and Admin screen. The seven original SQLite tests passed. Added regression cases exposed an export recorded before CSV generation finished, historical snapshots carrying unrelated fields, and misleading user and date filters.

| Acceptance | Where to verify |
| --- | --- |
| R2-12.1. Store traceable actions | [Storage integrity and migration tests](../tests/test_r212_audit_integrity.py) cover a fresh database, upgrade, conflicting history, repeat execution and transaction rollback. [Branch rehearsal](r2-12-rehearsal.md). |
| R2-12.2. Log the eight sensitive action categories | The [action-to-workflow map](release-2-audit-r209-r212.md#r2-122-producer-verification), [workflow history tests](../tests/test_r212_audit_history.py) and [producer tests](../tests/test_r212_audit_producers.py) trace committed actions and rejected requests. |
| R2-12.3. Admin filters by user, action and date | The [screen specification and browser evidence](r2-12-audit-log-view.md) cover signed-in roles and the combined filters. |

### Verification on December 3, 2026

All three criteria passed on the final local implementation. The four R2-12 test classes ran 25 cases on SQLite and the same 25 on PostgreSQL. They include real Flask workflow entry points, transaction failure, migration replay and role enforcement.

- SQLite and related domain regressions passed 48/48. A further 21/21 SDR workflow and rehearsal-safety checks passed.
- Disposable PostgreSQL 17.12 passed 34/34, including two branch-copy rehearsal tests and seven R2-01 role/export tests. Zero skipped and zero temporary test schemas left. The two rehearsal tests also passed on a separate run after qualifying the preservation assertion with the test schema.
- The signed-in Edge walkthrough passed at 1440 and 320 pixels. An Admin downloaded a fixture CSV, found the resulting entry and opened its recorded scope. Manager, SDR and AE sessions received 403 for the filtered URL. The final run took 64.979 seconds.
- A read-only backup of a saved CRM database was migrated twice in memory. All 38 original tables retained identical contents. The copy included 769 accounts, 4 people, 752 account-work rows, 2 activities and 785 workflow events. Five events matched the sensitive-action list; their five audit entries were identical on the second run.
- The designated Neon branch rehearsal and signed-in verification on the deployed Render revision remain open.

| Criterion | Observable pass and failure conditions |
| --- | --- |
| R2-12.1 | Persist `audit_log` with `id`, `user_id`, `action`, `entity`, `entity_id`, JSON `before`, JSON `after`, and UTC `at`. Keep the existing event consumers and append the new projection on their transaction. Copy supported historical events once. Preserve recorded context and leave unavailable past snapshots blank. |
| R2-12.2 | A successful export, soft delete, merge, assignment or transfer, role edit, suppression addition or removal, qualification or quota setting change, and Mark Positive writes the actor, entity, and relevant state change. A rejected action never writes the audit entry. Export rows carry counts and scope, without exported contact data. Configuration fields come only from the saved settings whitelist. |
| R2-12.3 | Admin filters by actor, action and local date. Filter, search, sort and paginate without widening access. Staff outside Admin, SDRs, and AEs receive 403 on the direct route. |

The audit table is a write-through projection of existing workflow events for the relevant sensitive actions. Its primary key is the corresponding durable workflow event ID. This preserves established event consumers, migration compatibility and stable deduplication. Data behind `.before` or `.after` is intentionally the fields the event changed. A missing previous entity or an unknown legacy value is represented by SQL NULL. For deletes the snapshots show the soft-delete state. No credentials, token values, exported data or outgoing email bodies belong in either snapshot.

Sensitive configuration includes quotas, qualification rules, team memberships, source schedules, promotion policies, and activation or revocation of a source key. The source-key event records whether a key was active and omits its value and digest. Suppression includes manual rules, reinstatement and automatic opt-out or bounce rules through the shared persistence path. Source provenance and outreach records continue to use their existing stores.
## Storage acceptance checks for R2-12.1

- A timezone-aware event has one sortable UTC timestamp. Preserve a historical timestamp with an unknown offset or unreadable date as unverified. Keep the raw event unchanged. Date filters use verified times only.
- Upgrading an existing audit log preserves its event IDs and the entities originally recorded. A later account merge can change the account link on the source event. Replaying the migration must never silently change the recorded entity to its successor.
- Project only the documented fields for each action. For a merge, retain factual account IDs, allocation and qualification facts and record counts. Preserve unavailable values as unknown. Exclude raw rows, private signal payloads and credentials from the projection, including rows written by the earlier projection.
- A supported sensitive action and its audit entry commit together. A conflicting audit ID aborts the operation. Repeated migrations leave one entry per supported event.
- Rehearsing a legacy migration with a conflicting stored actor or action fails and rolls back the schema upgrade. Malformed historical snapshot containers are excluded. Rows spanning a migration batch boundary retain their IDs.

Storage verification uses the seven cases in `tests/test_r212_audit_integrity.py` on both database adapters. Against the older projection, isolated SQLite reproduced ID collisions being silently accepted, private merge fields entering the log, and legacy timestamps lacking verification. A second failing check reproduced a malformed snapshot surviving cleanup when its timestamp already used canonical UTC. The corrected SQLite adapter passed all seven checks. Each PostgreSQL counterpart requires a designated disposable PostgreSQL connection.
