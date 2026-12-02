# R2-11 Assignment screen

Use Goutham's [R2-11 criteria](stories/03_R2b_sdr_completion.md#r2-11-assignment-screen) and the R1b Accounts filter list. The existing role scope, account eligibility and cap on total accounts per SDR apply.

| Check | Observable result |
|---|---|
| R2-11.1 and .2 | With a wide viewport, the account pool is left of rep capacity. The same sections stack on a narrow viewport. Existing owner, stage, source, type and suppression filters combine with region, platform, next-event window and fit score range. Each rep displays owned count, active task count and seven-day outbound touches. |
| R2-11.3 and .4 | A manager can filter qualified unassigned accounts by region and type, select accounts and reps, set a cap, preview a round-robin plan and confirm. Reassignment and stale preview checks remain effective. |
| R2-11.5 and .6 | Each ownership change ends the prior open period and records the new owner, assigning actor and time in `assignments` in the same transaction as the account, active tasks and audit write. A retry with the same owner creates no new period. People inherit the new owner and completed tasks retain history. Merge and archive close obsolete open periods. |

Backfill known past assignments from the existing assignment audit stream and known active ownership from `account_work`. Missing historical actors and dates stay empty. Preserve retired accounts' prior ownership and use existing merge and archive dates when closing periods. On a failed write, both current ownership and its history must roll back. Initial startup, repeat startup and legacy data are migration checks. Verify locally on SQLite and PostgreSQL before a designated Neon rehearsal.
