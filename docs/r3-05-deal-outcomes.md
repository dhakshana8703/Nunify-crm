# R3-05 HubSpot deal outcomes

Goutham's [original story](stories/05_R3_hubspot_handoff.md#r3-05-inbound-sync---deal-outcomes) and [architecture](architecture.md#7-integrations) put deal ownership in HubSpot and attribution in the CRM. R3-02 records the verified portal and deal ID. R3-05 reads those deals and stores the results by handoff.

| Acceptance | Expected behavior | Verification |
| --- | --- | --- |
| R305-1 | At the existing 02:00 UTC nightly window, read the distinct deal IDs on pushed handoffs from the verified portal. Save stage, decimal amount, currency when provided, close date and Open, Won or Lost. Display the values on the existing Handoffs screens. | Cover batch boundaries, shared deals, pending and legacy handoffs, changed connection, absent and archived deals, missing amount and dates, zero amount, malformed data, rate limits, retries, lease expiry and role-scoped views. |
| R305-2 | An active account with a confirmed won deal shows Won. An account whose linked deals are all lost shows Lost. A linked open deal keeps a handed-off account active. Unknown deals defer the account transition until there is sufficient evidence. | Exercise mixed results, reopening, stale or concurrent writes, archived or merged accounts, manual or activity-driven stage changes, and rejection of a new Mark Positive handoff while the account is in a terminal stage. |
| R305-3 | Once all linked deals are confirmed lost, return the account to Nurture and release its SDR allocation on or after 90 calendar days from the latest close date. | Exercise 89 and 90 days, missing and future dates, suppressed accounts, repeat runs, preservation of history and normal reassignment. Open tasks retain their recorded owner while the account is unassigned and follow the next assignment. |

The age calculation uses HubSpot's close date in UTC. Missing close dates prevent recycling. A higher-priority open or won deal prevents recycling. Account or domain suppression delays recycling until the restriction clears. Contact-level restrictions continue to apply after reassignment. A repeated old loss must leave an already recycled account in its current sales stage. If HubSpot reopens the deal, its active status is reflected again. Only successfully pushed handoffs with verified linkage can supply outcome evidence. Each handoff keeps its own snapshot, even when several point to the same deal.

The worker coordinates the existing schedule, a separately leased R3-05 run and a read-only provider. The core determines account transitions. The SQL adapter persists snapshots and releases ownership with optimistic revision checks. Goutham's SDR pool is the existing Unassigned view. The manager's qualified-only filter keeps its current meaning.

For R305-2/3, a newly submitted positive handoff is active sales work while its HubSpot delivery is pending or awaiting retry. If it was created after the last pushed handoff, syncing an older lost deal must save its snapshot and preserve the account's current stage and owner, including on and after day 90. Compare handoffs by creation time, using their IDs to break ties. Once the newer handoff is pushed, its own deal participates in the usual outcome rules. Older pending records from before HubSpot delivery enrollment do not block a confirmed loss or its eventual release.

### R305-2 and R2-10.2/3 at account closure

An account already recorded as Won or Lost is terminal even when its stage predates the first HubSpot sync. The signed-in SDR can still open an existing handoff and read its original details. Replaying a Mark Positive submission for that handoff returns its existing link, leaves the contact, account, allocation and original creation audit intact, and starts neither an email nor a HubSpot push. A fresh contact on the same terminal account has no Mark Positive control; directly submitting a current form returns 403 without creating a handoff or delivery. R2-10 still allows a positive conversation on an eligible account and preserves the stage of an already Handed off account. Only the outcome sync can reopen a terminal account or release an eligible loss at day 90.

The operator reported checking R3-03 and R3-04 in the live demo on December 14, 2026. R3-05 verification uses synthetic deals and the existing HubSpot adapter boundary.

The adapter reads up to 100 deal IDs per request with `crm.objects.deals.read`. HubSpot's closed flags determine the outcome, including custom stages. The CRM stores the exact amount and the stage ID. Handoffs use a label from the saved pipeline catalog when available. [HubSpot deal batch read](https://developers.hubspot.com/docs/api-reference/latest/crm/objects/deals/batch/get-deals) · [HubSpot deal property definitions](https://knowledge.hubspot.com/properties/hubspots-default-deal-properties)

## Demonstration

1. In the developer test account, open the deal linked to a synthetic CRM handoff. Set an amount and planned close date, then move it to Closed Won.
2. After the configured CRM worker completes its nightly pass, sign in to Nunify CRM as the owning SDR. Open **My Accounts**, select the company and check that **Stage** reads **Won**.
3. Open **Handoffs**, select the synthetic handoff and check **Deal outcome**, **Deal stage**, **Amount** and **Close date**. Refresh the page to verify they persist.
4. Sign in as the receiving AE and open the same handoff from **Handoffs**. Use a second SDR account to check that the handoff detail is restricted.
5. In the disposable fixture, make every linked deal Lost and compare the scheduled passes at 89 and 90 days after the latest close date. At 90 days, open **My Accounts → Access → Unassigned pool** as an SDR. As Manager, find the company in **Assignments → Owner status → Unassigned**, confirm its **Nurture** stage, and select **Assign** for an active SDR.

The scheduled job needs a running CRM worker with the approved HubSpot connection. The hosted web service health check reports web readiness. Worker activity requires its own deployment evidence.

## CORNELL hosted demo

The verified demo target on 14 December 2026 was the Render service at `nunify-crm.onrender.com`, Git branch `crm-pilot`, Neon branch `crm-demo` (`br-solitary-glitter-aosn1sjm`) and HubSpot developer portal `248280177`. Handoff 5 for account 743 points to pushed deal `380338228931`. A read-only call with the candidate adapter returned `closedlost`, outcome Lost, close date 14 December 2026, and no amount or currency.

1. Before publishing, confirm the authorized Render web and worker or cron services, their Git revision/branch, and the worker's database hostname. Verify that both use the demo database, the configured test portal, and its existing encryption key. Keep credentials private. Confirm a usable predeployment recovery point.
2. Publish the reviewed revision to the demo web service. Its normal startup installs the two R3-05 tables and updates the account stage guard. Verify the exact revision in the `X-CRM-Revision` response from `/healthz`, the verified Neon branch ID, and preservation of the existing handoff and HubSpot configuration.
3. Run the outcome worker for that same revision on the verified demo branch. Its due pass reads all four currently linked pushed deals. This is an inbound read of HubSpot and writes the resulting snapshots to Nunify. The operator should check the outcome job's successful-run timestamp and the stored snapshot for handoff 5. A normal web health check alone cannot establish either.
4. Sign in as Admin, open **Handoffs**, open **CORNELL** at [handoff 5](https://nunify-crm.onrender.com/handoffs/5), and refresh. Under **HubSpot deal outcome** verify **Lost**, **Closed Lost**, the close date **2026-12-14**, and **Amount** showing **Not available**. Follow the account link and verify **Lost** on [CORNELL](https://nunify-crm.onrender.com/accounts/743).
5. The first eligible recycling date for this deal is **14 March 2027**, provided all linked deals still qualify and account restrictions permit release. The day-89 and day-90 demonstration uses the disposable restore. Preserve the real deal's close date for the hosted demo.

The migration rehearsal restored a read-only snapshot of 47 tables to matching PostgreSQL 18.7, ran the migration twice and checked rollback. It did not write to the shared demo. For deployment recovery, retain a restore point from immediately before the rollout. Once a worker has updated sales stages or returned accounts to the pool, reverting web code alone cannot undo those data changes.

## R305-1 dedicated Render worker

Use `python -B worker.py --hubspot-outcomes-branch br-solitary-glitter-aosn1sjm` for the demo background worker. The nightly pass is due at 02:00 UTC (07:30 India time). A running worker wakes up for persisted retries. Add `--once` for a scheduled job or one due-pass check. A one-shot reports whether it synced or had nothing due. A provider failure produces a nonzero exit. With a cron service the next retry can only run when cron invokes the command again.

The operator sets the expected Neon branch ID in the command, `DATABASE_URL` to its PostgreSQL database, and the same developer test portal and vault environment variables as the demo web service. Before any write, read the branch identity on the actual connection, check the configured HubSpot portal and decrypt the saved credential. A mismatch, missing credential or missing migration stops the worker. The web deployment applies the database migration before this worker starts. The worker runs only outcome synchronization; existing Apollo, qualification, source, handoff-mail and suppression queues stay untouched. Inspect `hubspot_outcome_sync.last_success_at` and the linked handoff for execution evidence.
