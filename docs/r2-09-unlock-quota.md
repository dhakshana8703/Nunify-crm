# R2-09 daily unlock quota technical specification

Product reference: [Goutham's R2-09 story](stories/03_R2b_sdr_completion.md#r2-09-daily-unlock-quota). R2-01 supplies the role and account permissions.

| Criterion | Observable pass and failure conditions |
| --- | --- |
| R2-09.1 | A new user row defaults to 25. Initialize an old schema containing nondefault values, including zero, and preserve those amounts under `daily_unlock_quota`. Repeat initialization. Admin opens Team and changes an SDR's quota, which persists after a reload. An SDR, Manager or AE cannot do so even with a valid CSRF token. |
| R2-09.2 | When posted and reserved ledger capacity reaches the SDR cap, both eligible search and unlock requests return 409 with remaining capacity and a dated 00:00 reset in the SDR's timezone. One minute before and at local midnight produce different usage buckets. Maintain existing job reconciliation, qualification and suppression protections. |
| R2-09.3 | The SDR's signed-in header shows remaining daily quota and the next local reset. Lifetime confirmed Apollo spend remains separately labelled. Staff and AE headers do not show a personal quota. |
| R2-09.4 | Managers and Admins can request eligible enrichment with personal stored quota zero. Existing permission and qualification tests still pass. |

The database migration renames the existing exact-value quota column, with the original default and constraint. Existing pilot allocations remain unchanged. The Team form uses the existing Admin-only Operations action with a fixed Team return destination. The quota read and denial use the same core calculation. The calculator returns a nonnegative Decimal remaining amount based on the saved credit ledger and queued reservations for the actor's local date. User-facing reset text carries the concrete local date, midnight, and timezone.

R2-09.1 edge checks exercise a new user insert omitting the quota after an upgrade, editing a non-SDR target, and submitting an invalid quota. An invalid edit must leave the saved quota and its audit history intact. The error should state the same whole-number range as the existing Team form (0 through 100000).

The local-midnight check also covers a daylight-saving transition. With Riya in America/New_York and another SDR in Asia/Kolkata, a quota change or credit reservation for Riya must affect only her allowance. On the March daylight-saving transition in New York, her exhausted allowance must become available at 04:00 UTC on March 9, 2026, when the date changes locally. Both checks use a controlled clock and disposable accounts.

| Criterion | Implementation | Reproducible checks |
| --- | --- | --- |
| R2-09.1 | `workflow_store.py` defines and upgrades the quota. `templates/team.html` submits edits to the Admin-only quota action in `growth_ops.py`. | `tests/test_r209_daily_quota.py` checks new and migrated rows, valid edits, rejected values and permissions. The browser check saves and reloads the Team form. |
| R2-09.2 | `crm_core/growth.py` checks capacity when work is requested and before it is dispatched. `growth_store.py` reads ledger postings and pending reservations. | `tests/test_r209_daily_quota.py` covers exhaustion and local midnight. `tests/test_r209_enforcement.py` covers simultaneous requests, fractional balances, quota reductions and retries. See [worker acceptance cases](r209-enforcement-checks.md). |
| R2-09.3 | `templates/base.html` displays remaining credits and reset time in the shared SDR header. | `tests/browser/check_r209.py` opens Today and My Accounts in an SDR session and checks the visible balance, reset and layout. See [screen acceptance cases](r209-visual-checks.md). |
| R2-09.4 | The shared request and dispatch checks apply the personal cap to the SDR role. | The quota tests exercise Admin and Manager requests at a stored limit of zero, including delivery to an offline provider. |

Roll out the schema rename only after verifying the candidate on disposable SQLite and PostgreSQL and rehearsing the migration on a designated Neon branch. Rolling back to a build that expects the old internal column requires restoring that column name. The release itself does not authorize production changes.

## Verification on December 2, 2026

All four criteria passed against disposable SQLite and PostgreSQL fixtures. The final PostgreSQL 17.12 run passed all 12 quota tests and five related credit and access regressions, with zero skips and zero test schemas left. Two signed-in Edge scenarios passed with offline enrichment. The responsive check includes 320, 640, 768 and 1440 CSS pixels. Neon rehearsal and a signed-in Render check are separate from these results.

## How to show the quota in the demo

Use the isolated demo with an SDR who owns a qualified account and a saved, locked Apollo candidate. Run this example with live provider calls disabled.

1. Sign in as Admin. Open **Team**, find Riya's row, and note her starting quota. Enter `0`, click **Save quota**, and reload Team to show the saved value.
2. In Riya's separate browser session, refresh **Today**. Point to **Daily unlock quota**, the remaining amount, and the reset date and timezone. **My Apollo credits** separately reports her recorded spend.
3. Open the assigned, qualified account with the saved candidate. Try its contact search and then its email unlock. Each action must show the zero balance and the reset time. If a prior search already completed, use an eligible fresh search or the fixture provided by the screen test.
4. Open the page as Manager. The personal SDR allowance is absent. The role and suppression checks still apply to enrichment requests.
5. Back in the Admin session, restore Riya's starting value and refresh her page. Her displayed remainder reflects today's existing usage and pending reservations.

> **Global scoring policy note:** Daily unlock quotas remain strictly enforced in both `scoring_enabled = ON` and `OFF` modes. See [adr-scoring-policy.md](adr-scoring-policy.md).
