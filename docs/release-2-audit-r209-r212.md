# Release 2b acceptance baseline

Baseline is `0c3d951307e91f2f08c81200f9e47f03052900c6` in the detached acceptance checkout. Compare every criterion against [Goutham's Release 2b stories](stories/03_R2b_sdr_completion.md), [architecture](architecture.md#52-permission-matrix), the existing delivery checklist, and the running application paths. The Pass classifications below describe released code with applicable existing regression evidence. Browser verification and release sign-off are separate.

## R2-09 Daily unlock quota

| ID | Original acceptance criterion | Baseline | Implementation and test evidence | Gap and corrective action |
| --- | --- | --- | --- | --- |
| R2-09.1 | `users.daily_unlock_quota` (default 25), editable by admin in Team screen | Partial | `workflow_store.py:71` defines `daily_credit_quota` with default 25. `growth_ops.py:213` protects the Operations quota editor. `team_web.py:22` only handles roles. `test_growth_ops` changes the quota in storage. `test_pilot_users` verifies existing explicit zero allocations. | Add the required data-model field without resetting existing allocations, and provide the same Admin-only editor on Team. Keep the existing Operations entry point. |
| R2-09.2 | Enrich / unlock blocked when the SDR's credits today (from credit ledger) reach quota; message shows remaining and reset time (midnight user's timezone) | Partial | `crm_core/growth.py:121,325,373` uses the requester timezone, blocks new jobs at their cap, and rechecks carried jobs. `growth_store.py:239` counts ledger postings plus reservations with no posting. `test_growth_ops` checks the block and reservation. `test_r108_credit_reporting` covers the local-date ledger. | The cap message gives no remaining amount or dated reset in the named timezone. Expose the same calculated remaining amount and exact local reset in header and error. Preserve the existing credit policy and provider accounting. |
| R2-09.3 | Remaining quota visible in SDR header | Fail | `templates/base.html` shows confirmed lifetime spend via `credit_reporting_web.workspace_credits`. `templates/growth_account.html` has remaining quota on an account only. `test_r108_credit_reporting` asserts spend projection and no exposure to AEs. | Include the daily remaining quota and reset in the SDR workspace header. Keep confirmed spend distinct. |
| R2-09.4 | Admin and manager not limited | Pass | `crm_core/growth.py:325,373` applies the personal daily quota to SDRs only. `test_growth_ops` exercises administrator enrichment around quota handling. | Exercise both exempt staff roles explicitly against zero personal quota while preserving qualification checks. |

## R2-10 Mark Positive (local)

For the December 2, 2026 implementation, evidence for each criterion, and demo steps, see the [R2-10 verification record](r2-10-local-handoff.md#acceptance-evidence). The table below records the original baseline.

| ID | Original acceptance criterion | Baseline | Implementation and test evidence | Gap and corrective action |
| --- | --- | --- | --- | --- |
| R2-10.1 | Modal fields (required): contact, positive type (meeting booked / demo requested / pricing requested), meeting date-time if booked, context note (min 30 characters), suggested AE (dropdown of AE users) | Partial | `templates/sales_account.html:14` opens an inline details form linked from Contact and from the booking prompt. `crm_core/handoffs.py:157` takes one-character context and validates the meeting date and qualifying outcome. `test_sales_extensions` and `test_r208_contact_handoff` cover the preselected person, qualifying meeting, provider-independent details and actor scope. | Render the existing form as an actual accessible dialog with the page form as fallback. Require at least 30 trimmed context characters, and retain qualifying persona and AE validation. |
| R2-10.2 | Saves a `handoffs` row (id, account_id, person_id, user_id, ae_id, type, meeting_at, note, created_at, hubspot_status: pending) | Partial | `handoff_store.py:23,117` saves durable identity, request actor, type, context and timestamps as `requested_by`, `outcome`, `context`, and `created_at`; tests exercise duplicate protection and pending local delivery. | Local email delivery state is separate from future CRM sync. Add a distinct pending HubSpot status and preserve existing delivery history. |
| R2-10.3 | Person status -> positive; account stage -> Positive | Partial | `crm_core/handoffs.py:195–199` sets these at submission. `crm_core/handoffs.py:248` changes both to Handed off when the local receipt is saved. `test_sales_extensions` expects that older delivery transition. | Preserve Positive after local notification. HubSpot completion belongs to Release 3. Preserve already recorded history. |
| R2-10.4 | Until Release 3: email sent immediately to the selected AE and all managers with account, contact (name, title, email, phone, LinkedIn), positive type, meeting time, SDR note and last 10 activities | Fail | `worker.py:27` always uses the local receipt recorder `OfflineAEProvider`. `crm_core/handoffs.py:188–194` stores account, partial contact fields and conversation. Existing tests check retry, receipt idempotency, and Apollo-locked email redaction, without email. | Connect a mail delivery adapter to the durable queue with an explicit local test sink and preserve redaction and retry safety. Real provider configuration and delivery must be separately verified. |
| R2-10.5 | Manager / admin also notified in-app | Partial | Managers and administrators see entries in the normal Handoffs view via `sales_extensions.py:125`, tested in `test_sales_extensions`. | Surface a distinct in-app notification for staff and preserve role-scoped access to its details. |
| R2-10.6 | Handoffs list for admin / manager with status column (HubSpot push comes in R3) | Partial | `templates/sales_handoffs.html:24–28` lists pending, failed and delivered local states inline with the title. `test_sales_extensions` exercises list/detail scope and failed delivery. | Expose local delivery and HubSpot status explicitly, keeping HubSpot push deferred to R3. |

## R2-11 Assignment screen

| ID | Original acceptance criterion | Baseline | Implementation and test evidence | Gap and corrective action |
| --- | --- | --- | --- | --- |
| R2-11.1 | Left: unassigned qualified accounts (filters as Accounts list) | Partial | `workflow_web.py:415` lists accounts with a Qualified and unassigned option; `crm_core/assignment.py:165` filters ownership, stage, type and sources. `test_bulk_assignment` exercises these and the picker. | Add region alongside available existing account facts. Platform, date-window and the final Accounts-list filter parity need explicit review against the later full Accounts story. |
| R2-11.2 | Right: reps with assigned accounts count, open tasks, touches last 7 days | Partial | `assignment_store.py:20` derives rep capacity and seven-day outbound touches; `templates/assignment.html:51` renders workload cards before the account pool. | Match the desktop side-by-side workspace and verify usable responsive ordering. |
| R2-11.3 | Assign selected accounts to a rep; reassign from one rep to another | Pass | `workflow_web.py:510–555` and `crm_core/assignment.py:53,105` enforce staff authorization, versions, explicit transfer approval and suppressed-account holds. `test_bulk_assignment` covers selected bulk and stale revisions. | Rerun with actual signed-in staff plus the normal rep visibility check. |
| R2-11.4 | Rule-based assign: by region and / or type, round robin across selected reps, capped at N accounts per rep | Partial | `crm_core/assignment.py:117` round robins selected unassigned accounts under a cap. `test_bulk_assignment` exercises type filtering, cap, and stale or foreign confirmation. | Add region targeting to allocation, then exercise the 20-account demo case against a disposable store. |
| R2-11.5 | Every assignment change written to `assignments` history (account_id, user_id, assigned_by, assigned_at, ended_at) | Partial | `assignment_store.py:50` saves actor, account, old/new owner, method and timestamp to `audit_events`. `test_bulk_assignment` checks manual and round-robin events. | Add ownership periods with an end timestamp written atomically with each transfer. Preserve historical audit events and represent unavailable historical values truthfully. |
| R2-11.6 | Reassignment moves people ownership and open tasks with the account | Pass | Contacts inherit account ownership through access checks. `assignment_store.py:42` moves open and snoozed tasks while preserving completed task history and ending old coverage. `test_workflow` and `test_bulk_assignment` exercise both behavior and authorization. | Recheck across an actual manager-to-rep transfer with database and UI evidence. |

## R2-12 Audit log

| ID | Original acceptance criterion | Baseline | Implementation and test evidence | Gap and corrective action |
| --- | --- | --- | --- | --- |
| R2-12.1 | Table `audit_log` (id, user_id, action, entity, entity_id, before JSON, after JSON, at) | Partial | `workflow_store.py:528` writes `audit_events` with actor, optional account, action, details and occurred time; multiple current story tests check that durable log. | Provide a migration-backed structured audit record and preserve historical details. Do not invent unavailable before/after values. |
| R2-12.2 | Logged: exports, deletes, merges, reassignments, role changes, suppression changes, config changes, Mark Positive | Partial | `account_export_store.py`, `record_deletion_store.py`, `account_merge_store.py`, `assignment_store.py`, `team_store.py`, `growth_store.py`, and `handoff_store.py` use the shared ledger. `test_r201_team_roles`, `test_bulk_assignment`, `test_r102_merge`, and `test_sales_extensions` cover several actions. | Existing action-specific payloads are inconsistent. Record the entity and before/after at each mutation boundary and manually verify representative rows. |
| R2-12.3 | Admin view with filters by user, action and date | Not Implemented | The released navigation and route registry expose Team, Operations and Suppression without a dedicated audit log view. | Add an Admin-only searchable, filtered, paginated read view and test direct access denial. |

### R2-12.2 producer verification

For each of the eight action families, verify the actor, affected entity and recorded change through an application entry point. A preview, refusal or rolled-back write must leave the existing success count intact. Replaying a completed merge or Mark Positive operation must leave its single recorded event intact. Each successful CSV download must identify its authorized scope and row count, and an exception during CSV construction must roll back the export event. Verify the structured merge and Mark Positive snapshots against the actual account and person changes. Use disposable companies, contacts and an offline handoff.

| Sensitive action | Application path and audit evidence |
| --- | --- |
| Export | Account CSV uses `crm_core/account_exports.py` for Admin and team-scoped Manager exports. Admin source-report CSV uses `crm_core/growth.py`. Compare actor, export scope and row count to the downloaded CSV. |
| Soft delete | Both account and individual contact deletion use `record_deletion_store.py`. Verify the matching entity ID and deletion state. A simulated audit-write failure must roll back the deletion and both logs. |
| Merge | The preview and confirmation use `account_merge_store.py`. Only a committed merge logs retired IDs, the survivor and linked-record counts. |
| Reassign | Manual and bulk transfers and imported allocations use the assignment store. Direct task transfers use `work_store.py`. The audit identifies the entity and both owners where recorded. |
| Role change | Admin Team uses `team_store.py` to record the affected user and old and new roles. |
| Suppression | Manual and CSV rules, contact opt-outs and campaign bounce or opt-out writes share `workflow_store.save_suppression_rule`. Manual removal uses `crm_core/growth.py`. Reinstatement preserves the prior removed state. |
| Config | Team membership, quota and qualification changes use `crm_core/account_exports.py` and `crm_core/growth.py`. Source policy, schedule, key and promotion changes use `crm_core/source_runs.py` and `scraper_intake_store.py`. Rotation and revocation snapshots show key activation state only. |
| Mark Positive | `crm_core/handoffs.py` logs the handoff, actor, account stage and outreach status in the transaction that changes the account and contact. A refused or repeated request leaves the success count unchanged. |

## Demo gate at baseline

- Quota denial and local date are covered in code, with display and exact reset evidence open.
- The local handoff works through an offline AE receipt. No test or production email behavior is proven.
- Region-based 20-account round robin is open. Tested type-filtered allocation and ownership transfer provide regression coverage for the change.
- Export and soft-delete events are written, with the Admin audit browsing step open.
