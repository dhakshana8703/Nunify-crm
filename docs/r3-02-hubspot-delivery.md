# R3-02 acceptance verification and demo

Goutham's acceptance criteria are in [the original handoff story](stories/05_R3_hubspot_handoff.md) and [the architecture](architecture.md). The user additionally requires isolation of existing handoffs, developer-account identity verification, no customer communications and preservation of the local AE workflow.

The six acceptance criteria below trace to the original R3-02 story supplied in Goutham's handoff package. A separate comparison with `NUNIFY_R3_02_CODEX_BRIEF.md` is open because that file was unavailable in the supplied workspaces.

| Criterion | Observable pass case | Failure or replay case |
| --- | --- | --- |
| Enrollment | Saving a new positive creates durable delivery work in the same database transaction. | Upgrading, signing in, loading a page or resubmitting an existing historical positive sends nothing. |
| Company and contact | Match normalized domain and outreach-visible email, fill the outbound company properties, associate both records. | Stop on a missing identity, restricted contact, ambiguous match or unexpected portal. |
| Deal | Use the selected pipeline, stage, name template and receiving AE mapping. Link both company and contact. | Reuse an open deal, preserve its owner and stage, and display an existing-deal flag. |
| Context | Attach the positive type, meeting time, SDR context, next step, account evidence and up to ten recent activities. | Retrying after a partial write must reuse confirmed records and engagements. |
| Meeting | A booked meeting gets an engagement at the recorded instant. | A pricing or demo request alone creates no meeting. |
| Status | Store remote IDs, mark the person and account handed off only after success, and show the persistent outcome. | A delivery failure preserves the local positive and its independent local email status. Admin can retry the same record. |
| Recovery | Serialize per-account work and fence stale writers. Persist intent before each remote create and checkpoint returned IDs. | An uncertain create requires remote reconciliation; missing search results alone never justify repeating it. |

Run SQL and browser checks with fresh synthetic records and an offline provider. A live demonstration requires a verified developer test portal and synthetic identifiers. Historical pending records have no delivery enrollment. Deployment and migration alone never enroll them.

| Original acceptance criterion | Implementation and regression evidence |
| --- | --- |
| Create or match company and contact, apply properties, associate both | The delivery use case uses the provider port for exact matches. The live verifier independently reads back the six outbound values and the associations. [Core tests](../tests/test_r302_delivery_core.py) · [HTTP adapter tests](../tests/test_r302_delivery_provider.py) |
| Create the mapped AE's deal in the configured stage | The core uses the saved R3-01 mapping and template. The real developer-account verifier checks the returned deal fields. [Live verifier](../tests/verify_r302_hubspot.py) |
| Attach the note with evidence and up to ten recent activities, and create a booked meeting | The SQL store projects the existing account evidence and handoff conversation. The core renders escaped content and normalizes the booked instant. Covered by the complete handoff, long note, unbooked and meeting cases. [Core tests](../tests/test_r302_delivery_core.py) |
| Store three remote IDs and transition person and account | The SQL finish transaction saves the mapped IDs and the pushed/handed-off statuses. The partial-failure case checks the before and after state through the actual forms on both backends. [Database tests](../tests/test_r302_handoff_store.py) |
| Expose failures and allow Admin retry | The server rechecks the actor. The browser exercises failed filtering, error, retry, readback after refresh and role-specific views. [Route tests](../tests/test_r302_handoff_ui.py) · [Browser checks](../tests/browser/check_r302.py) |
| Prevent duplicates and handle open deals | The core reconciles uncertain creates, the store fences competing claims, and the provider verifies open deals. The tests include a delayed forward association, later closure, corrected domain and multiple open deals. Two synthetic contacts reused one live deal. [Database tests](../tests/test_r302_handoff_store.py) · [Provider tests](../tests/test_r302_delivery_provider.py) |

## Configuration on the existing hosted R3-01 build

On December 10, 2026, GitHub `crm-pilot` and the public Render health revision both reported `4356a100fb4557b360fb66cfeece9f3fbb6c8135`. A read-only SQL session verified the server-side Neon branch ID `br-solitary-glitter-aosn1sjm`. The saved developer portal was `248280177`, the pipeline was `default`, the stage was `appointmentscheduled` and the template was `{account} - Outbound - {type}`. One active AE was mapped. Neha's owner ID was `106438801` and region was India. The last property result recorded 12 existing and zero created. Three handoffs had pending HubSpot status.

SQL confirmed that the stored credential has the expected ciphertext format without returning the value. Authenticated encryption and non-disclosure are tested separately with a synthetic credential on both engines. Two independently editable AE mappings are exercised in isolated tests. [Encryption and mapping evidence](r3-01-storage.md) · [Service Key decision](r3-01-provider.md)

## Demo for Goutham

### Developer-account verification

The complete regression report for application revision `c678260` records 920 passing cases in 111 modules, including 306 PostgreSQL cases, with zero skips or outstanding failures. On December 10 a fresh read-only HubSpot check retrieved the existing synthetic records below and verified their associations, attribution, meeting time and open-deal status. In separate signed-in local Edge sessions the SDR, receiving AE, Manager and Admin each opened both saved handoffs and refreshed each detail page. Both records showed **Pushed** and deal `380026379990`. Only the second showed **Existing deal**. This walkthrough used a disposable copy of the synthetic CRM, blocked all writes except login and made no external application requests.

A second, clean fixture created deal `380026379990` automatically on the first SDR submission in 16.660 seconds. Its company was `378448110281`. HubSpot returned both contacts, both notes and the meeting; the original owner, pipeline, stage, UTC meeting time and all six outbound attribution values on the company and deal matched the CRM. The second contact reused this open deal. A deliberately lost note response followed by Admin retry took 11.974 seconds on this run. These are individual observations with the local CRM and the live developer portal.

On December 10 the locally running candidate used the encrypted test credential for portal `248280177`. HubSpot returned company `378291197670`, contacts `616483023582` and `616481032922`, deal `380317283014`, notes `435906622185` and `435917744850`, and meeting `435860599537`. The deal readback matched the configured pipeline, initial stage and owner. The second handoff reused the first open deal. An Admin retry recovered a note after a simulated lost success response. The repeated SDR saves kept one deal and one meeting. These identifiers belong to synthetic developer-account records.

HubSpot rejected the first synthetic contact's email domain with HTTP 400. After correcting its address to an IANA-reserved `example.com` address, retry reused the recorded company ID. The regression suite checks that the CRM can correct the email after a definite rejection and keeps an accepted or uncertain contact identity fixed for reconciliation.

### Click-through

For a read-only preview today, open the developer portal, choose **CRM → Deals**, and locate deal `380026379990`. Its associated company, contacts and activities are the results of the verified run.

The completed synthetic CRM workspace can also be reopened on this Windows machine. In a fresh PowerShell terminal from the project root:

```powershell
Set-Location .\instance\release-2-acceptance
$demoDb = (Resolve-Path '.\instance\r302-live-89dc2ffa085c414a8d8ae268544fa0bd\synthetic.sqlite3').Path
python -B app.py --db $demoDb --port 5302
```

Open `http://127.0.0.1:5302/handoffs` and sign in with a local demo user. This opens the existing synthetic SQLite workspace and shows its saved outcomes. Viewing a handoff does not call HubSpot. For a new live submission, use an authorized demo deployment with the test credential configured, or the isolated live verifier described in [the delivery report](r3-02-delivery.md).

Use a dedicated demo CRM database containing synthetic contacts, with email delivery disabled and a verified HubSpot developer test connection. The release identifier in the Render health response must identify an R3-02 build before demonstrating the hosted flow.

1. Sign in as **Admin**. Open **HubSpot settings**. Confirm the displayed developer account ID, Sales Pipeline, Appointment Scheduled, the deal name template and the test AE's owner mapping.
2. Sign in as the **SDR** who owns the synthetic account. Open **My Accounts**, select the company and open **Mark Positive** for its eligible P1 or P2 contact. Use a synthetic contact with an outreach-visible email.
3. Select **Meeting booked**, enter the meeting date and local time, fill **Conversation context** with at least 30 characters, enter the **Promised next step** and select the mapped AE. Click **Queue AE handoff** once.
4. Open the saved record in **Handoffs**. Show the HubSpot delivery status. On success, refresh the account and contact to show their handed-off statuses. The local email delivery has a separate status.
5. In HubSpot developer account **248280177**, open the resulting deal. Show its owner, pipeline, stage, associated company and contact. Open its activity history to show the context note and booked meeting.
6. For the open-deal case, use a second synthetic contact on the same account while the first deal is open. Submit a pricing request. As **Manager**, open the handoff, point to **Existing deal**, and compare the deal ID with the first one. There should be a second note on the same deal.
7. For the recovery case, use the local browser fixture that simulates a provider failure. As **Admin**, open **Handoffs**, filter **HubSpot status** to **Failed**, open the handoff and click **Retry push**. Refresh it. Open the same record as **Manager** to show its outcome. The fixture uses an offline provider and does not require breaking a working Service Key.

## Deployment and recovery

The migration adds nullable remote IDs and a separate delivery table in one transaction. It performs no historical backfill. Existing local handoff receipts and SMTP delivery status keep their original meanings. A normal new handoff transaction enrolls exactly one row; a replay can return the original handoff without scheduling another push.

The recovery record retains each remote object ID, the outcome of an existing-deal match and any create request whose outcome is unknown. Repeating an Admin retry first reconciles saved progress. If HubSpot might have accepted a create and its ID cannot yet be recovered, the UI retains the failure for review. Preserve delivery records during any application rollback so a later deployment can recover the original work.

### Rehearsing the migration for crm-demo

An existing dedicated Neon branch can be reused when it has the required starting schema and data and is isolated from active applications and workers. R3-02 has no requirement for a new branch name per story. Use the direct endpoint, confirm its branch ID and identify the actual production, parent and Render hosts before each rehearsal. A different compute on the same branch shares that branch's records.

On December 10 the Neon server identified `r3-01-rehearsal` as `br-solitary-glitter-aosn1sjm`. Read-only inspection found all 24 R3-01 baseline tables checked by the original rehearsal, 774 accounts, 209 people, 34 assignments, 27 activities, 23 tasks, 17 credit ledger entries, the saved HubSpot configuration, one active mapped AE and three pending handoffs. The six R3-02 columns, delivery table and delivery index were absent. Render health on revision `4356a10` produced matching scan increments on both `accounts` and `account_merges` across windows of zero, one, zero and two requests. This branch currently serves Render. The rehearsal rejected that hostname before connecting in a separate offline test. Running its DDL on a shared branch could take the CRM writer lock and table locks until rollback.

The operator chose to keep the existing Render demo branch, now named `crm-demo`. For this release, take a consistent read-only snapshot from that branch and restore it to disposable PostgreSQL 18.7 on the operator's workstation. The rehearsal runs there. The deployed application applies the real migration to `crm-demo` when Render starts the approved revision. The shared-host protection on the Neon rehearsal command stays in force.

On December 10 at 12:28 UTC the operator's workstation saved an encrypted PostgreSQL dump of the public CRM schema from one read-only transaction on the verified demo branch. It decrypted the saved file and restored it locally on PostgreSQL 18.7 with matching UTF-8 locale and `citext` 1.8. Neon includes an instruction to create the existing public namespace. The restore skipped only that instruction. Public table definitions, indexes, column types and original row fingerprints matched across all 44 tables. Two successive migration runs and a rollback preserved 774 accounts, 209 contacts, 7 users, 34 assignments, 27 activities, 23 tasks, 11 suppression records, 17 credit ledger entries, the HubSpot settings, one AE mapping and all three pending handoffs. Zero historical deliveries were enrolled. The temporary database was removed. The release workstation retains the tested archive with Windows same-user encryption. Recovery covers the public CRM schema at snapshot time and excludes Neon control-plane settings, roles and subsequent activity.

The six focused regression modules also passed all 65 cases, including 20 PostgreSQL tests on version 18.7. No tests were skipped and no temporary test schemas remained. These checks used offline providers. The operator confirmed that handoff email is disabled for the hosted demo.

The SQL runner starts no application or worker, never loads a Service Key and never enqueues a handoff. A read-only catalog check on the current demo counted 44 application base tables, zero enabled DDL event triggers, and zero enabled non-internal triggers on the three tables being altered. The only installed extensions were `citext` and `plpgsql`. Keep background services disconnected from the rehearsal branch. The runner exercises the migration twice, compares the baseline and rolls the transaction back even on failure. Transaction rollback was verified on disposable PostgreSQL. A separately restorable backup or point-in-time timestamp for the shared Neon demo has not been verified. Confirm the available history in Neon before relying on a restore following any committed deployment. [Neon history window](https://neon.com/docs/postgres/backup-restore/history-window)

The initial rehearsal fingerprinted 24 existing named tables. The updated runner discovers each local base table in the CRM schema. Its read-only baseline query successfully fingerprinted all 44 on the demo branch, including the HubSpot settings and mappings, without exporting row values or hashes. A disposable PostgreSQL regression deliberately changed a campaign name while keeping the row count the same. The runner detected the change and rollback restored the name. Actual migration and rollback on a separate Neon rehearsal branch are still pending.

The following commands apply only if a future rehearsal uses a separate Neon child. For a different parent, supply its actual hostname separately.

```powershell
$childBranch = Read-Host 'New R3-02 Neon branch ID (br-...)'
$childHost = Read-Host 'New R3-02 direct hostname (ep-....neon.tech)'
$sharedDemoHost = 'ep-fragrant-frost-aoozktlk.c-2.ap-southeast-1.aws.neon.tech'
$productionHost = 'ep-still-paper-aou5w6pn.c-2.ap-southeast-1.aws.neon.tech'
python -B rehearse_r3_02.py --branch-id $childBranch --expected-rehearsal-host $childHost --parent-host $sharedDemoHost --render-host $sharedDemoHost --production-host $productionHost
```

Paste the child's full direct connection string only at the hidden terminal prompt. A successful result identifies the branch, lists preserved record counts and reports two migration runs and a rollback. If the parent or hosted database has changed since this check, confirm the corresponding hostname before running the command.
