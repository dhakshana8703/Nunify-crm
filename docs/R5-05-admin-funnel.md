# R5-05 — Admin Funnel Dashboard

**Document type:** Individual engineering specification and status record  
**Story:** R5-05 — Admin funnel dashboard  
**Release:** R5 — Campaigns and Reporting  
**Authoritative product source:** [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md) (`R5-05 Admin funnel dashboard`), [architecture.md](architecture.md) (§6.2)  
**Branch audited:** `r5-completion-demo` (`d3a37e0`, application code `4bd4836`)  
**Do not confuse** original Goutham requirements (§§1–7) with current implementation status and test evidence (§§8–9).

---

## 1. Business Purpose

Admins need one authoritative Overview screen showing how accounts convert from discovery through closed-won deals across sources, account types, platforms, plays, reps, and regions — alongside credit spend, credits per positive, rep activity, campaign performance, and multi-currency HubSpot deal values — so budget and SDR effort go to the highest-return channels.

## 2. User Story

> **As an** admin, **I want** a funnel by source, type, play and rep, **so that** I know where to invest.

## 3. Required Personas

- **Admin:** Full access to `/overview` and all 5 audited CSV exports (`funnel`, `reps`, `campaigns`, `source_overlap`, `currency_totals`).
- **Manager / SDR / AE:** Denied (`403`) on `/overview` and all `/overview/export/*` routes. Anonymous users redirect to `/login`.

## 4. Functional Requirements

1. Display the 9-stage account funnel: `discovered -> qualified -> enriched -> assigned -> working -> engaged -> positive -> handed_off -> won`.
2. Support breakdown selector across all 6 dimensions: `source`, `organization_type`, `platform`, `play`, `rep`, `region`.
3. Support optional `start_date` and `end_date` filtering (`YYYY-MM-DD`, validating `start <= end`, returning `400` on invalid input).
4. Show metrics per funnel row: count at each stage, stage-to-stage conversion (`-` in UI / blank in CSV on zero denominator), credits spent, credits per positive, positives per 100 contacts touched, and HubSpot pipeline & won values grouped per currency (never summing across currencies).
5. Show Rep performance table: accounts owned, touches (`7` / `30` days), replies, positives, handoffs, won, credits used.
6. Show Campaign summary table: unique members, unique sent, replies, reply rate, positives, positive rate, bounces, unsubscribed.
7. Show HubSpot deal currency summary (including missing/invalid amount counts) and Source overlap summary with explicit overlap notice.
8. Provide Admin-only, CSRF-protected, audited (`overview_report_export`), formula-safe CSV export for every table with `Cache-Control: no-store`.

## 5. Acceptance Criteria (Original — Verbatim)

From [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md#r5-05-admin-funnel-dashboard):

- [ ] Funnel stages (accounts): discovered -> qualified -> enriched -> assigned -> working -> engaged -> positive -> handed off -> won
- [ ] Breakdown selector: source, account type, platform, play, rep, region; date range filter
- [ ] Metrics per row: count at each stage, stage-to-stage conversion, credits spent, credits per positive, positives per 100 contacts touched, HubSpot pipeline value and won value (from R3-05)
- [ ] Rep table: accounts owned, touches (7 / 30 days), replies, positives, handoffs, won, credits used
- [ ] Campaign table: members, sent, reply rate, positive rate, bounces
- [ ] CSV export of every table (admin only, audited)

**Touches:** reporting queries, admin Overview screen.

## 6. Dependencies

- **Upstream:** R5-03 (sequence events and replies), R3-05 (`handoff_deal_outcomes` synced deal snapshot), R1-08 (`credit_ledger`).
- **Downstream:** None (executive reporting leaf screen).

## 7. Expected Behavior

- `/overview` renders all 5 reporting tables plus Credit ledger totals (separating opening balance adjustments and excluding offline entries) and a **Pending product decisions** panel naming the 5 provisional definitions.
- Zero denominators display `-` in UI and blank `""` in CSV (never `0%` or division-by-zero errors).
- Source and play breakdowns display `SOURCE_OVERLAP_NOTICE` because one account may link to multiple sources or plays.
- HubSpot deal totals are grouped strictly by currency (`INR`, `USD`, `Unknown`, etc.) and never added across currencies.
- Every CSV export sanitizes spreadsheet formulas via `_csv_cell`, sets `Cache-Control: no-store`, and logs `overview_report_export` with `table`, `rows`, `breakdown` (for funnel), `start_date`, and `end_date`.
- UI copy uses hyphens only (no em dashes).

## 8. Current Implementation Status (`r5-completion-demo`, `4bd4836`)

- **Core (pure):** `crm_core/reporting.py` (`FUNNEL_STAGES`, `BREAKDOWN_KEYS`, `BREAKDOWN_LABELS`, `EXPORT_TABLES`, `PENDING_DECISIONS`, `SOURCE_OVERLAP_NOTICE`, `validate_breakdown()`, `validate_date_range()`, `rolling_windows()`, `stage_conversion()`, `credits_per_positive()`, `positives_per_100()`, `aggregate_deal_values()`, `format_currency_buckets()`, `summarize_funnel_row()`, `render_csv()`, `export_audit_details()`).
- **Store:** `reporting_store.py` (`SqlReportingStore`: `credit_summary`, `source_overlap_rows`, `deal_currency_rows`, `funnel_rows`, `rep_summary_rows`, `campaign_member_summary`). Ported from `r5-05-admin-funnel` (`0f0bfdc`) and completed in `4bd4836`.
- **Web / UI:** `reporting_web.py` (`GET /overview`, `POST /overview/export/<table_name>`), `templates/overview.html`, `templates/base.html` nav link, `crm_core/audit_history.py`, `audit_log_summary.py`.
- **Status:** Complete offline (`4bd4836`). Provisional metric definitions are explicitly labeled on `/overview` pending Goutham confirmation.

## 9. Automated Verification Evidence

- **`tests.test_r505_reporting` (`task-4300` at `4bd4836`):** **`9/9` passed** (`0` failed, `0` skipped).
  - Covers zero-denominator formatting, Decimal/missing/invalid deal parsing, per-currency grouping without cross-currency summing, validator/rolling windows, CSV formula neutralization, store deduplication & separation of adjustments/offline entries, Admin RBAC/CSRF/no-store/audit, all 6 breakdowns, invalid range `400`, future date range zeroing, campaign reply/positive rates, and `funnel`/`reps` CSV exports + audit log entries.
- **`tests.test_r201_route_permissions`:** `8/8` passed.
- **`tests.test_audit_log_summary`:** `6/6` passed.
- **`tests.test_core_boundary`:** `3/3` passed.
- **Not verified here:** Live HubSpot deal outcome sync (local snapshot only), PostgreSQL execution of `reporting_store.py` queries (no dedicated PG test class yet).

## 10. Outstanding Stakeholder Decisions & Blockers

All 5 provisional definitions remain surfaced inside `PENDING_DECISIONS` on `/overview` awaiting Goutham's sign-off:

1. **Funnel counting:** ever reached vs. current stage only *(current code shows current stage count)*.
2. **Date range:** event date per metric vs. discovery cohort *(current code applies date range to event metrics; period conversion can exceed `100%`)*.
3. **Touches:** whether automated sequencer emails count alongside manual calls, emails, and LinkedIn touches *(current code counts outbound call/email/linkedin activities)*.
4. **Campaign rate denominator:** unique sent members vs. total campaign members *(current code uses unique sent members)*.
5. **Rep attribution:** current account owner vs. rep who performed the activity or handoff *(current code uses current account owner)*.

## 11. Manual UAT Scenarios (Not Yet Executed by Human)

| ID | AC | Persona | Steps | Expected Result |
| --- | --- | --- | --- | --- |
| UAT-R505-1 | AC6 | Manager, SDR, AE | Visit `/overview` and POST `/overview/export/funnel`. | `403 Forbidden`. |
| UAT-R505-2 | AC1, AC2, AC3 | Admin | Open `/overview`; cycle Breakdown through all 6 values (`source`, `organization_type`, `platform`, `play`, `rep`, `region`). | All 9 stages display with conversion `%` (`-` for 0 denom), credits, credits/positive, positives/100 touched, and per-currency pipeline/won totals (never summed across currencies). |
| UAT-R505-3 | AC2 | Admin | Apply a valid date range (`start_date <= end_date`), then try reversed range (`start_date > end_date`). | Valid range filters event metrics cleanly; reversed range returns `400`. |
| UAT-R505-4 | AC4 | Admin | Inspect **Rep performance** table across multiple SDRs/Managers. | Shows owned accounts, rolling `7d`/`30d` touches, replies, positives, handoffs, won, and credits used. |
| UAT-R505-5 | AC5 | Admin | Inspect **Campaign summary** across active campaigns (including a campaign with `0` sent). | Shows unique members, sent, replies, reply rate (`-` when sent=0), positives, positive rate, bounces, unsubscribed. |
| UAT-R505-6 | AC6 | Admin | Click CSV export on all 5 tables (`funnel`, `reps`, `campaigns`, `source_overlap`, `currency_totals`), then open `/audit-log`. | Each downloads formula-safe CSV with `Cache-Control: no-store`; `/audit-log` records each export with Admin actor and scope/filters. |
| UAT-R505-7 | AC3 | Admin | *(Live — blocked)* Sync real HubSpot deal amounts & currencies via R3-05. | Blocked pending live HubSpot authorization; local snapshot verified offline. |
