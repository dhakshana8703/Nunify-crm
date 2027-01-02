# R5-02 — Campaigns and Plays

**Document type:** Individual engineering specification and status record  
**Story:** R5-02 — Campaigns and plays  
**Release:** R5 — Campaigns and Reporting  
**Authoritative product source:** [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md) (`R5-02 Campaigns and plays`), [architecture.md](architecture.md) (§4.5, §5.2, §6.1–6.2)  
**Branch audited:** `r5-completion-demo` (`d3a37e0`, application code `4bd4836`)  
**Do not confuse** original Goutham requirements (§§1–7) with current implementation status and test evidence (§§8–9).

---

## 1. Business Purpose

Saved account filters should become repeatable outbound **plays** (for example, *Displacement - associations* for Cvent users). Managers organize outreach into campaigns tied to a play, channel, and optional sequencer sequence, while enrolling only eligible contacts so suppressed, unverified, handed-off, or already-sequenced people are never accidentally contacted twice.

## 2. User Story

> **As a** manager, **I want** to create campaigns from plays, **so that** the right message reaches the right segment.

## 3. Required Personas

- **Admin / Manager:** Create/edit saved views and plays, create campaigns, link sequences, update campaign settings, and bulk-enroll eligible contacts from a play by persona tier (`P1`, `P2`, `other`).
- **SDR:** View campaigns and enroll/manage members strictly on their own assigned accounts (from Account page, Contact page, or Campaign detail). Denied (`403`) on other reps' accounts and on creating/editing plays or campaigns.
- **AE:** No campaign management or enrollment access (`403`).

## 4. Functional Requirements

1. Saved views from R1-11 can be marked as **plays** with `name`, `description`, and `message_angle`.
2. Seed the five standard plays idempotently without overwriting Admin/Manager edits:
   - `Displacement - associations`
   - `Displacement - corporate`
   - `Agency multiplier`
   - `Greenfield - associations`
   - `Timing window`
3. Maintain `campaigns` (`id`, `name`, `play_id`/`view_id`, `channel`: `email`/`linkedin`/`call`/`multi`, `sequencer_sequence_id`, `owner_id`, `status`: `draft`/`active`/`paused`/`done`, `created_at`).
4. Maintain `campaign_members` (`campaign_id`, `person_id`, `added_by`, `added_at`, `status`: `active`/`paused`/`finished`/`removed`, `removed_reason`), enforcing at most one `active` campaign per person.
5. Support Manager/Admin campaign creation from a play and linking to a loaded sequencer sequence.
6. Support enrollment:
   - Bulk from a play matching selected persona tiers (Admin/Manager).
   - Individually from Account / Contact pages (SDR own accounts only; Admin/Manager any accessible account).
7. Enforce all seven eligibility checks server-side: unlocked, verified email, not suppressed, not `do_not_contact`, not already `active` in another campaign, account not handed off (`handed_off`, `won`, `lost`).

## 5. Acceptance Criteria (Original — Verbatim)

From [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md#r5-02-campaigns-and-plays-migration):

- [ ] Saved views from R1-11 can be marked as **plays** with a name, description and message angle
- [ ] Seeded plays (architecture doc 4.5): Displacement - associations; Displacement - corporate; Agency multiplier; Greenfield - associations; Timing window
- [ ] Table `campaigns` (id, name, play_id, channel: email / linkedin / call / multi, sequencer_sequence_id, owner_id, status: draft / active / paused / done, created_at)
- [ ] Table `campaign_members` (campaign_id, person_id, added_by, added_at, status: active / paused / finished / removed, removed_reason)
- [ ] Manager creates a campaign from a play and links it to a sequencer sequence
- [ ] Adding members: from a play (all eligible people matching persona tiers selected) or from account / contact pages (SDR, own accounts only)
- [ ] Eligibility checks: unlocked, verified email, not suppressed, not do_not_contact, not already active in another campaign, account not handed off

**Touches:** plays, campaigns, campaign_members, UI.

## 6. Dependencies

- **Upstream:** R1-11 (saved Account views), R5-01 (sequencer sequence list).
- **Downstream:** R5-03 (webhook activity logging against `campaign_members`), R5-04 (manual steps on campaigns), R5-05 (campaign/play funnel reporting).

## 7. Expected Behavior

- `/campaigns` lists plays, saved views, campaigns, status/view filters, and campaign creation form (staff-only).
- `/campaigns/views/<id>` displays matching accounts and play metadata edit form (staff-only).
- `/campaigns/<id>` shows play link, channel/status/sequence settings, candidate counts by persona tier (`P1`/`P2`/`other`), bulk play enrollment form, member list with status updates (`active`/`paused`/`finished`/`removed` + reason), and unresolved external stop intents panel.
- Local enrollment saves membership in Nunify Outbound and explicitly flashes that contacts are **not** automatically pushed to Apollo.
- Attempting to enroll a locked, unverified-email, suppressed, `do_not_contact`, handed-off/won/lost, or already-active contact is blocked with a clear reason.
- SDR posting to enroll a contact on another SDR's account receives `403`.

## 8. Current Implementation Status (`r5-completion-demo`, `4bd4836`)

- **Core (pure):** `crm_core/campaign.py` (`SEEDED_PLAYS`, `CAMPAIGN_CHANNELS`, `CAMPAIGN_STATUSES`, `MEMBER_STATUSES`, `PERSONA_TIERS`, `eligibility_reason()`, `campaign_candidates()`, `enroll()`, `enroll_from_play()`, `save_view()`, `update_play()`, `save_campaign()`, `update_campaign()`, `update_member_status()`).
- **Store:** `campaign_store.py` (`sales_views` with `is_play`, `description`, `message_angle`, `min_members`, `event_window`, `seed_key`, `filters_json`; `campaigns`; `campaign_members` with unique partial index `one_active_campaign`; idempotent SQLite & PG upgrades and `_seed_plays()`).
- **Web / UI:** `campaigns.py` (`/campaigns`, `/campaigns/views`, `/campaigns/views/<id>`, `/campaigns/views/<id>/play`, `/campaigns/<id>`, `/campaigns/<id>/settings`, `/campaigns/<id>/enroll-play`, `/campaigns/<id>/members`, `/campaigns/<id>/members/<id>/status`), `templates/campaigns_index.html`, `templates/campaigns_view.html`, `templates/campaigns_detail.html`, plus Account/Contact context hooks.
- **Status:** Complete offline. Live push of newly enrolled contacts into Apollo sequences remains intentionally disabled until live authorization.

## 9. Automated Verification Evidence

- **`tests.test_r502_campaigns_plays` (`task-4300` at `4bd4836`):** **`3` passed, `0` failed, `2` PostgreSQL skipped** (`CRM_TEST_POSTGRES_URL` unset).
  - Covers campaign lifecycle, bulk play persona enrollment, Account/Contact adds, idempotent seeded plays preserving edits, and SQLite pre-R5-02 upgrade preserving IDs/FKs.
- **`tests.test_campaigns`:** `1/1` passed (Manager view/campaign creation, SDR scoping).
- **`tests.test_campaign_and_review_boundary`:** `2/2` passed.
- **`tests.test_r201_route_permissions`:** `8/8` passed.
- **Not verified here:** PostgreSQL R5-02 migration/upgrade tests (`2` skipped), live Apollo sequence enrollment push.

## 10. Outstanding Stakeholder Decisions & Blockers

- **Automatic vs. manual Apollo push:** Current UI stores campaign membership locally and does not auto-push contacts to Apollo. Separate approval and live credentials are required before enabling outbound enrollment pushes.
- **Play criteria refinement:** Confirm whether any additional saved-view filters should trigger edits to the 5 default seeded plays beyond `organization_type`, `platform`, `min_members`, and `event_window`.

## 11. Manual UAT Scenarios (Not Yet Executed by Human)

| ID | AC | Persona | Steps | Expected Result |
| --- | --- | --- | --- | --- |
| UAT-R502-1 | AC2 | Manager | Sign in as `manager@example.test`, open `/campaigns`. | All 5 seeded plays appear (`Displacement - associations`, `Displacement - corporate`, `Agency multiplier`, `Greenfield - associations`, `Timing window`). |
| UAT-R502-2 | AC1 | Manager | Open a saved view on `/campaigns/views/<id>`, mark as play with description and message angle, save. | Saved as play and selectable when creating a campaign. |
| UAT-R502-3 | AC3, AC5 | Manager | Create campaign from `Displacement - associations`, choose channel `multi`, link loaded sequence, set status `active`. | Campaign appears on `/campaigns/<id>` with play and sequence linked. |
| UAT-R502-4 | AC4, AC6, AC7 | Manager | Run bulk enrollment from play selecting `P1` only. | Eligible unlocked/verified P1 contacts enroll locally; locked, unverified, suppressed, DNC, handed-off, or already-active contacts are skipped with counts shown. |
| UAT-R502-5 | AC6, AC7 | SDR | Sign in as `riya@example.test`, enroll eligible contact on own account via Account/Contact page; attempt POST to enroll contact on `jordan@example.test`'s account. | Own-account enroll succeeds locally; cross-account enroll returns `403`. |
| UAT-R502-6 | AC4 | Manager | Pause and remove a member with a reason on `/campaigns/<id>`. | Member status and `removed_reason` persist; contact is no longer `active` in campaign. |
| UAT-R502-7 | AC5 | Manager | *(Live — blocked)* Push enrolled contacts to live Apollo sequence. | Blocked pending live authorization. |
