# R5-01 — Sequencer Adapter (Apollo Sequences)

**Document type:** Individual engineering specification and status record  
**Story:** R5-01 — Sequencer adapter  
**Release:** R5 — Campaigns and Reporting  
**Authoritative product source:** [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md) (`R5-01 Sequencer adapter`), [architecture.md](architecture.md) (§1 item 6, §4.5, §5.2, §6.2)  
**Branch audited:** `r5-completion-demo` (`d3a37e0`, application code `4bd4836`)  
**Do not confuse** original Goutham requirements (§§1–7) with current implementation status and test evidence (§§8–9).

---

## 1. Business Purpose

Nunify Outbound should not build its own email-sending engine. Sales teams already use an external sequencing tool (Apollo Sequences as the first adapter). Putting sequencing behind a clean adapter interface lets the team configure credentials safely, verify connectivity, personalize outreach using CRM facts, and later switch sequencing tools without rewriting campaign management.

## 2. User Story

> **As a** developer, **I want** a sequencer adapter interface, **so that** we can switch tools without rewriting campaigns.

## 3. Required Personas

- **Admin:** Only role permitted to configure sequencer credentials, webhook signing secret, default mailbox, custom field mappings, and run connection verification (`403` for Manager, SDR, AE).
- **Manager / SDR:** Indirect consumers (Managers select loaded sequences when configuring campaigns; SDRs benefit from personalization fields). Neither role may view or edit sequencer credentials.
- **Developer / Integration:** Implements and swaps concrete adapters conforming to the `SequencerAdapter` protocol.

## 4. Functional Requirements

1. Provide a framework-free `SequencerAdapter` protocol supporting:
   - Testing connection and loading sequences, sending mailboxes, and custom field definitions.
   - Listing sequences (paginated, searchable).
   - Adding contacts to a sequence with mapped personalization custom fields.
   - Removing or pausing a contact in a sequence.
   - Verifying and parsing incoming signed webhook events.
2. Provide the first concrete adapter implementation for Apollo Sequences.
3. Store API key and webhook signing secret encrypted at rest in Admin settings (or read API key from environment variable without saving plaintext in DB), with optimistic-concurrency revision checking and a **Test connection** action.
4. Map seven personalization custom fields per contact:
   1. First name
   2. Account name
   3. Account type
   4. Platform
   5. Next event name
   6. Next event date
   7. SDR name
5. Sanitize provider errors so secrets/API keys are never echoed in UI or logs. Do not retry non-idempotent mutation calls blindly.

## 5. Acceptance Criteria (Original — Verbatim)

From [07_R5_campaigns_reporting.md](stories/07_R5_campaigns_reporting.md#r5-01-sequencer-adapter):

- [ ] Interface: list sequences, add contacts to sequence (with custom fields), remove / pause contact, receive webhook events
- [ ] First implementation for the chosen sequencer
- [ ] Credentials stored encrypted in admin settings, with a test connection button
- [ ] Custom fields passed per contact: first name, account name, account type, platform, next event name and date, SDR name (for personalization)

**Touches:** sequencer service, settings.

## 6. Dependencies

- **Upstream:** Release 3 (architecture and encrypted settings / vault patterns established in `r3-01-hubspot-settings.md`).
- **Downstream:** R5-02 (campaign sequence linking), R5-03 (webhook signature verification and external sequence pause).

## 7. Expected Behavior

- Visiting `/admin/sequencer` as Admin shows connection status, cached sequences/mailboxes, credential source (`encrypted` or `env`), webhook secret configuration status, custom field mapping inputs, and Apollo webhook capability disclosure.
- Non-Admin users receive `403 Forbidden` on `GET /admin/sequencer` and all `POST /admin/sequencer/*` routes.
- Responses set `Cache-Control: no-store` and `Referrer-Policy: no-referrer`.
- Submitting **Test connection** validates credentials via the configured adapter, persists Fernet-encrypted secrets (when provided), increments `revision` (returning `409` on stale revision), caches loaded sequences/mailboxes/custom fields, and writes an audit event (`sequencer_connection_verified`).
- Saving mailbox/field preferences increments `revision` and audits `sequencer_settings_saved`.
- Missing encryption key (`CRM_SEQUENCER_ENCRYPTION_KEY`) fails safely rather than storing plaintext.

## 8. Current Implementation Status (`r5-completion-demo`, `4bd4836`)

- **Core (pure):** `crm_core/sequencer.py` — `SequencerAdapter` protocol, `SequencerCredential`, `SequenceSummary`, `MailboxSummary`, `ConnectionSnapshot`, `StopResult`, `CUSTOM_FIELD_KEYS` (all 7 fields), `verify_hmac_webhook()`, `SequencerSettingsService`, `APOLLO_WEBHOOK_CAPABILITIES`.
- **Adapter:** `sequencer_provider.py` — `ApolloSequencerAdapter` (header auth, pagination, tolerant of `403` on custom fields only, no blind mutation retries, error sanitization, `remove_or_pause_contact()`, HMAC webhook verification).
- **Store:** `sequencer_store.py` — `sequencer_settings` singleton table + `sequencer_stop_intents` table, Fernet encryption/decryption, `personalization_source()` selecting earliest upcoming Cvent or crawled host event.
- **Web / UI:** `sequencer_web.py` (`/admin/sequencer`, `/admin/sequencer/connection`, `/admin/sequencer/preferences`) and `templates/sequencer_settings.html`.
- **Status:** Complete offline. Live Apollo API verification remains pending authorization.

## 9. Automated Verification Evidence

- **`tests.test_r501_sequencer` (`task-4300` at `4bd4836`):** **`8` passed, `0` failed, `1` PostgreSQL skipped** (`CRM_TEST_POSTGRES_URL` unset).
  - Covers add/pause/remove + no mutation retries, error sanitization + webhook HMAC, paginated test connection + header auth, `403` custom-fields tolerance, all 7 personalization field mappings, Admin RBAC + env key + encryption + revision conflict + audit, idempotent migration + earliest upcoming event selection, and Apollo webhook capability disclosure.
- **`tests.test_r201_route_permissions`:** `8/8` passed.
- **`tests.test_core_boundary`:** `3/3` passed.
- **Not verified here:** Live Apollo API connection, real Apollo sequences/mailboxes, PostgreSQL schema idempotency (`1` test skipped).

## 10. Outstanding Stakeholder Decisions & Blockers

- **Sequencer confirmation / live credentials:** Live Apollo API key, test sequence, and test mailbox authorization are required before verifying real enrollment, custom-field writeback, and pause behavior.
- **Apollo webhook gap:** Apollo lacks a general-purpose direct webhook API covering all 6 R5-03 sequence events; an approved forwarding layer must post signed canonical JSON (`X-Nunify-Signature`) to `POST /api/sequencer/events`.

## 11. Manual UAT Scenarios (Not Yet Executed by Human)

| ID | AC | Persona | Steps | Expected Result |
| --- | --- | --- | --- | --- |
| UAT-R501-1 | AC3 | Admin | Sign in as `admin@example.test`, open `/admin/sequencer`. | Settings screen renders with `no-store` header, connection status, 7 field-mapping inputs, and webhook capability note. |
| UAT-R501-2 | AC3 | Manager, SDR, AE | Visit `/admin/sequencer` and POST `/admin/sequencer/connection`. | `403 Forbidden`; no credentials exposed or altered. |
| UAT-R501-3 | AC1–AC3 | Admin | Submit **Test connection** using offline `SEQUENCER_ADAPTER` double with test key and webhook secret. | Flash confirms sequences and mailboxes loaded; secrets are NOT displayed back in plaintext; `audit_log` records `sequencer_connection_verified`. |
| UAT-R501-4 | AC3 | Admin | Submit stale `revision` value on preferences form. | `409` conflict prompt; existing saved settings remain unchanged. |
| UAT-R501-5 | AC4 | Admin | Select default mailbox and map all 7 custom fields (`first_name`, `account_name`, `account_type`, `platform`, `next_event_name`, `next_event_date`, `sdr_name`), then save. | Preferences persist across reload; `audit_log` records `sequencer_settings_saved`. |
| UAT-R501-6 | AC2 | Admin | *(Live — blocked)* Run **Test connection** with real authorized Apollo API key. | Blocked pending live authorization and encryption key setup. |
