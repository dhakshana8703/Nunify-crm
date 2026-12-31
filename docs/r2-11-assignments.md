# R2-11 Assignment screen

Use Goutham's [R2-11 criteria](stories/03_R2b_sdr_completion.md#r2-11-assignment-screen) and the R1b Accounts filter list. The existing role scope, account eligibility and cap on total accounts per SDR apply.

| Check | Observable result |
|---|---|
| R2-11.1 and .2 | The first load defaults to qualified, unassigned and unsuppressed accounts. With a wide viewport, the account pool is left of rep capacity; on a narrow viewport the pool remains first and the sections stack. Existing owner, stage, source, type and suppression filters combine with region, platform, next-event window and fit score range. Each rep displays owned count, active task count and seven-day outbound touches. The native Company dropdown deliberately replaces free-text account search, following the recorded 22 and 24 November 2026 product decision; explicit All and Assigned views remain available for manual reassignment. |
| R2-11.3 and .4 | A manager can filter qualified unassigned accounts by region and type, select accounts and reps, set a cap, preview a round-robin plan and confirm. The server rejects a selected account that is no longer qualified, unassigned, unsuppressed or no longer matches the previewed region/type rule. Region/type rules and account revisions are bound to the signed preview and are rechecked inside the confirmation transaction. Reassignment and stale preview checks remain effective. |
| R2-11.5 and .6 | Each ownership change ends the prior open period and records the new owner, assigning actor and time in `assignments` in the same transaction as the account, active tasks and audit write. A retry with the same owner creates no new period. People inherit the new owner and completed tasks retain history. Merge and archive close obsolete open periods. |

When the manager changes Owner status, the heading, count and account rows must describe the same selection after the automatic refresh and after pressing Apply. Use **Assigned** to review existing owners and transfer an account.

Backfill known past assignments from the existing assignment audit stream and known active ownership from `account_work`. Missing historical actors and dates stay empty. Boolean JSON values cannot identify an owner. Preserve existing period IDs and historical records, including ownership recorded during merges. Preserve a retired account's known final `account_work` owner and close it at the merge or archive time. For a survivor of a merge completed before assignment history existed, repointed audit events have ambiguous origin. Retain that audit evidence and backfill only unambiguous ownership periods. On a failed late write, current ownership, assignment periods, open-task ownership, coverage and audit must all roll back. Initial startup, repeat startup, exact schema constraints, merge/archive closure, stale confirmation and concurrent assignment are migration checks. Verify locally on SQLite and PostgreSQL before a designated Neon rehearsal.

## Acceptance evidence

The upgrade saves unresolved historical contradictions under `workflow_settings.assignment_history_v2_review`. For example, a recorded open ownership period may belong to an account that currently has no owner and no recorded end date. The migration preserves the period and identifies the account for review. A nonempty review list blocks the rehearsal from reporting success.

| Story check | What to verify | Automated coverage |
|---|---|---|
| R2-11.1 | Qualified, unassigned accounts are visible on entry. Filters combine; the title and results stay in sync when switching views. | `test_bulk_assignment.py`, `test_r211_ui_acceptance.py`, `browser/check_r211.py` |
| R2-11.2 | Compare each active SDR's owned accounts, open tasks and outbound touches in the preceding seven days. At desktop width, workload is on the right. At phone width, the account pool comes first. | `test_bulk_assignment.py`, `browser/check_r211.py` |
| R2-11.3 | Assign selected accounts or transfer ownership. A second manager submitting an older revision must refresh before making a change. | `test_bulk_assignment.py`, `test_r211_core_hardening.py` |
| R2-11.4 | Select 20 matching accounts and two SDRs with capacity for ten each. Verify a ten/ten split. A changed workload, changed region/type, ineligible account or confirmation by a different manager prevents applying the preview. | `test_bulk_assignment.py`, `test_r211_core_hardening.py` |
| R2-11.5 | Inspect the new and previous ownership periods and their assigning actors. Repeating an action, upgrading an older database and rolling back a failed assignment preserve recorded history. | `test_r211_history.py`, `test_r211_core_hardening.py`, `test_bulk_assignment.py` |
| R2-11.6 | After transfer, the new owner can open linked people and owns the outstanding tasks. The former owner loses inherited access. Completed tasks retain historical ownership. | `test_bulk_assignment.py`, `test_workflow.py` |

## Manager demonstration

Use a demo database with two active SDRs and at least two qualified, unassigned accounts from the same region or organization type.

1. Sign in as Manager and open **Assignments**. Point to the qualified pool and each rep's current workload.
2. Choose **Region** or **Organization type**. Tick two matching accounts. Open **Distribute across SDRs**, choose two SDRs and set **Max accounts per SDR** high enough for one more account per rep.
3. Click **Preview allocation**. Review each proposed owner. Click **Confirm allocation** and check the workload again.
4. Change **Owner status** to **Assigned**. Find an account with a contact and an open task, pick the other SDR under **New owner**, and click **Transfer**.
5. In separate SDR sessions, refresh **My Accounts** and the task queue. Show that the new owner can open the company and contact and sees the outstanding task. Review the prior completed activity on the company timeline.

## Isolated Neon rehearsal

In Neon, select the designated disposable rehearsal branch and turn connection pooling off. Run the following in PowerShell from the release checkout. Enter just the hostname for each of the first two prompts. Paste the rehearsal branch's full direct connection string at the hidden password-style prompt.

```powershell
$productionHost = Read-Host "Production hostname only"
$rehearsalHost = Read-Host "R2-11 rehearsal hostname only"
python -B rehearse_r2_11.py --production-host $productionHost --expected-rehearsal-host $rehearsalHost
```

The command checks that the direct endpoint matches the designated rehearsal host and differs from the production host. It compares the contents of every public table before and after the run. It copies the records used by the assignment-history migration into a temporary schema with its own assignment ID sequence, runs the upgrade twice and checks the recorded ownership periods against their accounts and users. Unresolved conflicts or skipped tests stop the rehearsal. The last check verifies that the temporary schemas were removed.

## Local verification on December 3, 2026

The SQLite/core assignment suite passed 32 checks. The final migration suite passed all 12 checks. On disposable PostgreSQL 17 the combined assignment, R2-01 visibility and R2-04 task-storage run passed 35 checks. The final 12 migration checks passed again on PostgreSQL. Separate tests verified both a successful migration on a copy of assignment records and cleanup after a forced failure. The source assignment ID sequence was preserved in both cases. These runs overlap.

The signed-in Edge walkthrough passed on disposable data at 320px and 1440px. It covered Admin and Manager access, SDR denial, all three workload figures, automatic filter refresh, allocation preview and confirmation. The test first reproduced a heading that stayed on the qualified pool after the results changed to assigned accounts. The corrected browser run passed in 148 seconds. The Neon rehearsal and the hosted walkthrough are still pending.

## Subsequent scoring-toggle note (ADR)

Original R2-11 acceptance criteria above remain unchanged. On 2026-12-30, commit `d2b39eb` changed `/assignment`'s default filter to `unassigned` (showing `Discovered` and `Qualified` unassigned, unsuppressed accounts) and enabled `allow_discovered=True` in `round_robin_plan()` while the workspace `scoring_enabled` toggle is `OFF` (default `False`). When `scoring_enabled` is `ON`, `/assignment` defaults to `qualified_unassigned` and round-robin accepts only `qualified` accounts. See [adr-scoring-policy.md](adr-scoring-policy.md) and [scoring-policy-investigation.md](scoring-policy-investigation.md) for provenance, approval status, and the `tests/test_r211_ui_acceptance.py` classification.
