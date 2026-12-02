# R2-12 audit log technical specification

| Criterion | Observable pass and failure conditions |
| --- | --- |
| R2-12.1 | Persist `audit_log` with `id`, `user_id`, `action`, `entity`, `entity_id`, JSON `before`, JSON `after`, and UTC `at`. Keep the existing event consumers and append the new projection on their transaction. Copy supported historical events once. Preserve recorded context and leave unavailable past snapshots blank. |
| R2-12.2 | A successful export, soft delete, merge, assignment or transfer, role edit, suppression addition or removal, qualification or quota setting change, and Mark Positive writes the actor, entity, and relevant state change. A rejected action never writes the audit entry. Export rows carry counts and scope, without exported contact data. Configuration fields come only from the saved settings whitelist. |
| R2-12.3 | Admin filters by actor, action and local date. Filter, search, sort and paginate without widening access. Staff outside Admin, SDRs, and AEs receive 403 on the direct route. |

The audit table is a write-through projection of existing workflow events for the relevant sensitive actions. Its primary key is the corresponding durable workflow event ID. This preserves established event consumers, migration compatibility and stable deduplication. Data behind `.before` or `.after` is intentionally the fields the event changed. A missing previous entity or an unknown legacy value is represented by SQL NULL. For deletes the snapshots show the soft-delete state. No credentials, token values, exported data or outgoing email bodies belong in either snapshot.

Sensitive configuration includes quotas, qualification rules, team memberships, source schedules, promotion policies, and activation or revocation of a source key. The source-key event records whether a key was active and omits its value and digest. Suppression includes manual rules, reinstatement and automatic opt-out or bounce rules through the shared persistence path. Source provenance and outreach records continue to use their existing stores.
