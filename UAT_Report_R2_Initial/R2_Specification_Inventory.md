# R2 Specification Inventory (`r2-consolidated-agy`)

- **Worktree:** `C:\Users\hp\Desktop\nunify-crm\instance\r2-consolidated-agy`
- **Branch:** `r2-consolidated-agy`
- **Starting commit:** `34fa18fe869359ea25b244d433b209623fb8f970` (frozen R1 candidate)
- **Authoritative sources:** `docs/stories/02_R2a_sdr_core.md` (`43` story ACs + `7` demo checklist items), `docs/stories/03_R2b_sdr_completion.md` (`19` story ACs + `5` demo checklist items), cross-checked against `Outbound_CRM_Dev_Stories_1.md` and `docs/architecture.md`.

## Exact Result: 12 / 12 Individual Specifications Already Present

Per project instructions, all existing individual R2 Markdown specifications under `docs/` are **preserved completely unchanged** (zero rewrites, zero expansions, zero regeneration). Zero missing individual specifications were found.

| Story ID | Original Story Title | Existing Specification File(s) | Status | Size | Story ACs | Demo Checks |
| --- | --- | --- | --- | ---: | ---: | ---: |
| **R2-01** | Roles and server-side permissions | `docs/r2-01-permissions.md` | **Present (unchanged)** | 6,232 B | 5 | 2 |
| **R2-02** | Person outreach status | `docs/r2-02-person-outreach-status.md` | **Present (unchanged)** | 4,892 B | 5 | 1 |
| **R2-03** | Activity log | `docs/r2-03-activity-log.md` | **Present (unchanged)** | 8,237 B | 7 | 2 |
| **R2-04** | Tasks and next actions | `docs/r2-04-tasks.md` | **Present (unchanged)** | 2,845 B | 5 | 0 |
| **R2-05** | Today queue (SDR home) | `docs/r2-05-today-queue.md` | **Present (unchanged)** | 5,193 B | 5 | 0 |
| **R2-06** | My Accounts | `docs/r2-06-my-accounts.md` | **Present (unchanged)** | 6,995 B | 5 | 0 |
| **R2-07** | Account page | `docs/r2-07-account-page.md` | **Present (unchanged)** | 5,030 B | 7 | 1 |
| **R2-08** | Contact page and manual contacts | `docs/r2-08-contact-page.md` | **Present (unchanged)** | 4,801 B | 4 | 1 |
| **R2-09** | Daily unlock quota | `docs/r2-09-unlock-quota.md` (+ `r209-enforcement-checks.md`, `r209-visual-checks.md`) | **Present (unchanged)** | 5,874 B | 4 | 1 |
| **R2-10** | Mark Positive (local) | `docs/r2-10-local-handoff.md` | **Present (unchanged)** | 14,804 B | 6 | 1 |
| **R2-11** | Assignment screen | `docs/r2-11-assignments.md` | **Present (unchanged)** | 8,068 B | 6 | 2 |
| **R2-12** | Audit log | `docs/r2-12-audit-log.md` (+ `r2-12-audit-log-view.md`, `r2-12-rehearsal.md`) | **Present (unchanged)** | 6,509 B | 3 | 1 |
| **Total** | **Release 2a + 2b** | **12 individual story specs (+ 4 supporting docs + 4 audit docs)** | **0 missing** | — | **62** | **12** |

*(Total original checkboxes across `02_R2a_sdr_core.md` and `03_R2b_sdr_completion.md`: `50 + 24 = 74` = `62` story acceptance criteria + `12` release demo checklist items.)*

## Recorded Spec-to-Story Discrepancies & Cross-Release Notes
*(Existing `docs/r2-*.md` files left untouched; discrepancies tracked here and in UAT reports.)*

1. **R2-03.4 (10-second threshold):** Goutham's original story states *"under 10 seconds for a no-answer call (keyboard-friendly, outcome buttons not dropdowns)"*. `docs/r2-03-activity-log.md` records that the active engineering brief removes the hard 10-second threshold while retaining keyboard-friendly outcome buttons. UAT verifies outcome buttons, keyboard operation, and actual measured elapsed seconds.
2. **R2-11.1 (free-text search vs. Company dropdown):** Original story states *"filters as Accounts list"*. `docs/r2-11-assignments.md` records the 22/24 Nov 2026 product decision using the native `Company` dropdown instead of free-text search while keeping all other filters.
3. **R2-09.1 / R2-01.5 (earlier UAT delta resolved on `34fa18f`):** Prior report `R2_Human_UAT_Report.md` (run on older commit `114bee1`) noted role editing and quota editing were not visible on `/team`. Inspection of `templates/team.html` at `34fa18f` confirms **both** `Save role` and `Save quota` (plus `Manage team memberships`) are present on `/team`.
4. **R2-10.4 (interim email before R3):** Local handoff email delivery to AE and Managers is superseded by HubSpot delivery in R3 (`r3-02-delivery.md`). Live SMTP remains disabled offline; verified via offline SMTP double only.
5. **Cross-release reconciliation:**
   - **R1-01 Suppression <-> R2-02/R2-03/R2-09/R2-10:** Opt-out creates an R1-01 email suppression rule; suppressed accounts/contacts cannot be worked, unlocked, or enrolled.
   - **R1-02 Merge <-> R2-11 Ownership:** Merging closes obsolete open `assignments` periods and preserves survivor ownership & history.
   - **R1-06 Stages <-> R2-03/R2-07/R2-10:** Established 12 `ACCOUNT_STAGES` preserve `assigned`, `working`, `engaged`, `positive`, `nurture`, `disqualified`, `won`, `lost`.
   - **R1-08 Credit ledger <-> R2-09 Daily quota:** Quota reads posted `credit_ledger` entries + pending reservations in the SDR's local timezone (`daily_unlock_quota`, default `25`).
   - **R1-12 Named personas <-> R2-07/R2-08:** Contacts group by `P1`/`P2`/`Other` persona tier while R1-12 enriches via named personas.
   - **R2-05 Timing window <-> R5-06 Timing triggers:** R2-05 displays `4-9 months out, no activity in last 30 days`; R5-06 extends timing triggers.
   - **R2-04 Tasks <-> R5-04 Campaign steps:** Manual steps feed into task/outreach workflows without replacing R2-04 due/snooze/reassign semantics.
