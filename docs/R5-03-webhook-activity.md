# R5-03 — Webhook Activity Logging

**Document type:** Individual engineering specification and status record  
**Story:** R5-03 — Webhook activity logging  
**Release:** R5 — Campaigns and Reporting  
**Authoritative product source:** [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md) (`R5-03 Webhook activity logging`), [architecture.md](architecture.md) (§4.5, §6.1)  
**Branch audited:** `r5-completion-demo` (`d3a37e0`, application code `4bd4836`)  
**Do not confuse** original Goutham requirements (§§1–7) with current implementation status and test evidence (§§8–9).

---

## 1. Business Purpose

SDRs should not have to copy sequencer emails, replies, bounces, and unsubscribes into the CRM by hand. A signed webhook endpoint records sent emails and replies automatically, tracks opens and clicks without cluttering the timeline, bubbles unanswered replies to the top of the SDR's Today queue, enforces bounce/unsubscribe safety immediately, and durably queues external sequence pauses so contacts stop receiving follow-ups.

## 2. User Story

> **As an** SDR, **I want** sequencer emails logged automatically, **so that** I do not log them by hand.

## 3. Required Personas

- **External Sequencer / Forwarding Service (Machine Client):** Posts signed JSON events (`X-Nunify-Signature` HMAC-SHA256) to `POST /api/sequencer/events`. No browser session accepted.
- **SDR:** Sees logged `sent`/`replied` activities on Account/Contact timelines and sees unanswered replies at the top of `/today`.
- **Admin / Manager:** Monitors unresolved external sequence stops (`pending`, `skipped_no_external_id`, `failed`) on `/campaigns/<id>`.
- **System Integration User (Inactive):** `sequencer-integration@nunify.invalid` owns webhook-created activities.

## 4. Functional Requirements

1. Accept signed webhook events at `POST /api/sequencer/events` for all six event types: `sent`, `opened`, `clicked`, `replied`, `bounced`, `unsubscribed`.
2. Authenticate requests using HMAC-SHA256 (`X-Nunify-Signature`); return `401` on invalid/missing signature and `503` when no signing secret is configured.
3. Map outcomes deterministically:
   - `sent`: create outbound `activities` row (`source='webhook'`), advance stage appropriately (`working`).
   - `replied`: create inbound `activities` row (`source='webhook'`), set person status `replied`, surface at top of SDR's `/today` queue, pause **active** campaign memberships locally (preserving historical `finished`/`removed`), enqueue durable external pause intent.
   - `opened` / `clicked`: increment `open_count` / `click_count` counters on `campaign_members` only (no `activities` row).
   - `bounced`: mark person `bounced` and `do_not_contact=1`, pause active memberships, enqueue durable external pause intent.
   - `unsubscribed`: mark person `opted_out` and `do_not_contact=1`, add email suppression rule (`source='sequencer'`, `reason='opt_out'`), pause active memberships across matching email, enqueue durable external pause intent.
4. Enforce idempotency on duplicate `event_id` deliveries (`already_recorded`), rejecting conflicting payloads reusing the same `event_id` with `409`.
5. Handle missing external identifiers safely: never fabricate `external_contact_id` or falsely mark a stop as sent; mark `skipped_no_external_id` and display visibly on `/campaigns/<id>`.
6. Support retries up to `MAX_STOP_ATTEMPTS` (`3`) on transient pause failures, transitioning to `failed` visibly on `/campaigns/<id>` after exhaustion.

## 5. Acceptance Criteria (Original — Verbatim)

From [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md#r5-03-webhook-activity-logging):

- [ ] Webhook endpoint (verified signature) receives: sent, opened, clicked, replied, bounced, unsubscribed
- [ ] Sent and replied create `activities` rows (source = webhook); opens and clicks stored as counters on the campaign member, not as activities
- [ ] Reply -> person status replied, appears at top of the SDR's Today queue, contact paused in sequence
- [ ] Bounce -> person bounced + do_not_contact; unsubscribe -> opted_out + suppression
- [ ] Idempotent on duplicate webhook deliveries

**Touches:** webhook route, activities, people, campaign_members, suppression.

## 6. Dependencies

- **Upstream:** R5-01 (webhook secret storage and HMAC verification), R5-02 (`campaign_members`), R1-01 (suppression and `sequencer_stop_intents`).
- **Downstream:** R5-05 (campaign unique sent/reply/bounce/unsubscribe reporting).

## 7. Expected Behavior

- Invalid JSON or invalid `event_id` / `member_id` / `type` / `external_contact_id` returns `400`.
- Unknown `member_id` returns `404`.
- Duplicate identical `event_id` returns `200` `{"status": "already_recorded"}` without double-counting counters, duplicating activities, or duplicating `sequencer_stop_intents`.
- Late `bounced` event after `unsubscribed` preserves `opted_out` status.
- Mid-transaction failure rolls back both `sequence_events` and counter updates atomically.
- `process_stop_intents()` calls `adapter.remove_or_pause_contact(..., action="pause")` (or legacy `adapter.stop_contact(...)` test double), skips missing external IDs into `skipped_no_external_id`, and retries failures up to 3 attempts before marking `failed`.

## 8. Current Implementation Status (`r5-completion-demo`, `4bd4836`)

- **Core (pure):** `crm_core/campaign.py` (`record_sequence_event()`, `plan_sequence_event()`, `external_contact_id` validation), `crm_core/sequencer.py` (`verify_hmac_webhook()`), `crm_core/sequencer_stops.py` (`process_stop_intents()`, `MAX_STOP_ATTEMPTS=3`, dual support for `stop_contact` and `SequencerAdapter.remove_or_pause_contact`).
- **Store:** `campaign_store.py` (`sequence_events`, `open_count`/`click_count`, `save_event()`, `_enqueue_stop_intents()` using `ON CONFLICT (member_id, reason) DO NOTHING` — zero schema changes), `sequencer_store.py` (`SqlStopIntentStore`).
- **Web / UI:** `campaigns.py` (`POST /api/sequencer/events`), `templates/campaigns_detail.html` (`Unresolved external sequence stops` panel), `/today` unanswered reply priority.
- **Status:** Complete offline (`6294138` closed the durable webhook stop-intent gap). Live external pause execution remains disabled until authorized.

## 9. Automated Verification Evidence

- **`tests.test_r503_webhook_activity` (`task-4300` at `4bd4836`):** **`5` passed, `0` failed, `1` PostgreSQL skipped** (`CRM_TEST_POSTGRES_URL` unset).
  - Covers signature validation / missing secret (`401`/`400`/`503`), all 6 events + open/click counters + Today priority + historical row preservation + bounce/unsub + duplicate idempotency + `409` conflict, durable stop-intent enqueue + `skipped_no_external_id` + `remove_or_pause_contact` success + 3-attempt retry/failure + `/campaigns/<id>` visibility, atomic rollback, and additive SQLite R5-02 upgrade.
- **`tests.test_r1_batch2_batch3` (`task-4226`):** `test_workstream_g_suppression_enqueues_durable_stop_intent_and_drains_safely` passed.
- **Not verified here:** PostgreSQL counter migration test (`1` skipped), live Apollo sequence pause, live webhook forwarding service.

## 10. Outstanding Stakeholder Decisions & Blockers

- **Webhook forwarding architecture:** Because Apollo lacks a native all-6-event webhook API, an approved relay/forwarding integration is needed in production to sign and POST events to `/api/sequencer/events`.
- **Automatic stop-intent worker activation:** Separate authorization is required before wiring live Apollo credentials into a background `process_stop_intents()` worker.
- **External contact ID capture:** Webhook payloads without `external_contact_id` safely surface as `skipped_no_external_id` for manual confirmation until real enrollment stores Apollo contact IDs.

## 11. Manual UAT Scenarios (Not Yet Executed by Human)

| ID | AC | Persona | Steps | Expected Result |
| --- | --- | --- | --- | --- |
| UAT-R503-1 | AC1 | Machine client | Send unsigned or bad-HMAC POST to `/api/sequencer/events`. | `401` rejected; zero DB changes. |
| UAT-R503-2 | AC1, AC2 | Machine client / SDR | Post signed `sent`, `opened` (x2), `clicked` events via offline harness. | 1 `sent` webhook activity created; `open_count=2`, `click_count=1`; no open/click activity rows. |
| UAT-R503-3 | AC5 | Machine client | Replay exact `opened` `event_id` and also send conflicting `type` with same `event_id`. | Identical replay returns `already_recorded` (counter unchanged); conflict returns `409`. |
| UAT-R503-4 | AC3 | Machine client / SDR | Post signed `replied` event (without `external_contact_id`); open `/today` as SDR and `/campaigns/<id>` as Admin. | Person marked `replied`; reply appears above overdue tasks on `/today`; local active row paused; `skipped_no_external_id` stop intent visible on `/campaigns/<id>`. |
| UAT-R503-5 | AC4 | Machine client | Post signed `bounced` (with `external_contact_id`) and `unsubscribed` (with failing external ID). | Bounced person marked `bounced` + `do_not_contact`; unsubscribed person marked `opted_out` + email suppression rule created; offline stop-intent processor marks bounce pause `sent` and retries unsub pause to `failed` after 3 attempts. |
| UAT-R503-6 | AC3 | Admin | *(Live — blocked)* Pause real contact in live Apollo sequence via authorized key. | Blocked pending live authorization. |
