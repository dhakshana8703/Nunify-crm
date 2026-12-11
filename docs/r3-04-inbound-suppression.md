# R3-04 inbound suppression sync

Goutham's [R3-04 story](stories/05_R3_hubspot_handoff.md#r3-04-inbound-sync---suppression) and [architecture section 7](architecture.md#7-integrations) require daily inbound synchronization of HubSpot customers and open deals into CRM suppression so SDRs never prospect them, while preserving manual and non-HubSpot suppression rules.

## Acceptance criteria

| ID | Criterion | Observable pass and failure cases |
| --- | --- | --- |
| R304-1 | Nightly job pulls companies with `lifecyclestage = customer` and companies with any open deal (`hs_is_closed = false`). | Worker runs a scheduled daily sync (default `02:00 UTC`) when HubSpot is connected and `CRM_HUBSPOT_TEST_ACCOUNT_ID` is configured; skips without error when unconfigured; fences overlapping worker/manual runs via a lease; retries transient failures up to 3 attempts before resting until the next scheduled window. |
| R304-2 | Pulled company domains are written to `suppression` with `reason` `customer` or `open_deal` and `source = 'hubspot'`. | Domains normalize via `root_domain` (`www.acme.com` -> `acme.com`). Invalid or blank domains are ignored. When a HubSpot company is both `customer` and has an `open_deal`, `customer` takes precedence. Previously removed rows (`removed_at IS NOT NULL`) reactivate with `source = 'hubspot'`. Active non-HubSpot rules (`manual`, `csv`, `seed`, `outreach`, `sequencer`, `legacy`) on the same domain remain untouched. |
| R304-3 | Matching accounts are flagged `suppressed = true`; an assigned SDR sees `"Customer / open deal in HubSpot - do not contact"` and outreach actions are disabled. | Sync refreshes `accounts.suppressed` and `accounts.suppress_reason`. On `/accounts/<id>`, an assigned SDR sees `"Customer / open deal in HubSpot - do not contact"`, while Log activity, Add contact, Follow-up creation, Enrich/Unlock, Mark Positive, and timeline handoff prompts are hidden/disabled, and server-side POSTs return 403/409 without side effects. |
| R304-4 | Entries are removed from suppression when no longer true (deal closed lost, customer churned), except manual/non-HubSpot entries. | On a complete successful sync, active `source = 'hubspot'` domain rules absent from the current customer/open-deal union are soft-removed (`removed_at` set) and matching accounts are unflagged unless another active rule holds them. Active rules with `source <> 'hubspot'` are never modified or removed. A failed or partial HubSpot fetch leaves all existing suppression rules intact. |
| R304-5 | Manual **Sync now** button for Admin; last sync time shown. | Admin sees last sync time, outcome, and counts on `/suppression` (with status summary on `/admin/hubspot`) and can trigger **Sync now** (`POST /suppression/hubspot-sync`), which audits `hubspot_suppression_synced` and refreshes `/suppression`. Manager, SDR, and AE receive 403 and see no sync control; invalid CSRF returns 400; missing HubSpot configuration returns an actionable error. |

## Hexagonal boundaries

- `crm_core/hubspot_sync.py` owns domain normalization, `customer` vs `open_deal` precedence, reconciliation diffing (add/update/soft-remove while preserving non-HubSpot sources), daily schedule due/retry calculation via `source_schedule`, and lease/fencing orchestration through `SuppressionSyncStore` and `HubSpotInboundProvider` protocols. It imports neither Flask, SQL drivers, nor HTTP clients.
- `hubspot_sync_provider.py` implements `HubSpotInboundProvider` over `_Api` (`hubspot_provider.py`), verifying the developer test portal before any reads and issuing strictly read-only HubSpot calls.
- `hubspot_sync_store.py` implements `SuppressionSyncStore` for SQLite and PostgreSQL, adding `hubspot_suppression_sync` state persistence (`migrate_suppression_sync`) without altering existing suppression rules, accounts, or handoff records.
- `growth_ops.py` and `templates/suppression.html` expose Admin-only **Sync now** and last sync display; `worker.py` invokes scheduled/due sync passes.

## Recorded engineering decisions

- **Default nightly schedule**: daily at `02:00` in `UTC` using `source_schedule.calendar_schedule("daily", "UTC", "02:00", None)` and `next_calendar_run`, with up to 3 attempts on failure (`RETRY_DELAYS = (60, 300)` seconds).
- **Precedence & source safety**: `customer` overrides `open_deal` for the same domain when both exist in HubSpot; non-HubSpot active rules (`manual`, `csv`, `seed`, `outreach`, `sequencer`, `legacy`) take precedence over `source = 'hubspot'` for the same `(kind, value)` key so HubSpot churn/close-lost never erases manual or seeded blocks.
- **Audit actor rule**: manual Admin **Sync now** writes an `audit_events` / `audit_log` entry (`hubspot_suppression_synced`) under the Admin's `actor_id`; unattended worker syncs record their run outcome, timestamps, and counts in `hubspot_suppression_sync` without inventing a synthetic user actor.
- **Local verification boundary**: Automated and browser tests use offline `HubSpotInboundProvider` doubles and synthetic domains; live developer-portal (`248280177`) sync verification requires explicit operator credentials and target confirmation.
