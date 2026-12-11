# R3-04 HubSpot inbound suppression provider contract

The inbound suppression adapter reuses the R3-01 encrypted Service Key, `CRM_HUBSPOT_TEST_ACCOUNT_ID`, and `hubspot_provider._Api` (pinned to API version `2026-09`). Every session verifies `GET /account-info/2026-09/details` (`portalId == expected_account_id` and `accountType == "DEVELOPER_TEST"`) before issuing object reads, and never sends HubSpot mutations.

## Read operations

| Operation | HTTP contract | Behavior and error handling |
| --- | --- | --- |
| Verify portal | `GET /account-info/2026-09/details` | Aborts with `SafeHubSpotFailure("identity")` or `("authentication")` / `("scope")` before reading CRM objects. |
| Customer companies | `POST /crm/objects/2026-09/companies/search` | Filters `lifecyclestage EQ "customer"`, requests `["domain"]`, paginates `limit: 100` with `after` cursor until `paging.next` is absent. Rejects cursor loops or malformed responses with `SafeHubSpotFailure("unavailable")`. |
| Open deals | `POST /crm/objects/2026-09/deals/search` | Filters `hs_is_closed EQ "false"`, requests `["hs_is_closed"]`, paginates `limit: 100` with `after` cursor. |
| Deal companies | `GET /crm/objects/2026-09/deals/{id}/associations/companies` | Paginates associated company IDs (`limit: 100`) for each open deal, deduplicating IDs. |
| Company domains | `POST /crm/objects/2026-09/companies/batch/read` | Reads `["domain"]` in batches of 100 unique company IDs (`status == "COMPLETE"`, zero errors). |

## Failure guarantees

- Any HTTP error, malformed payload, cursor loop, or network timeout raises `SafeHubSpotFailure` with credential-free, sanitized messages before returning results to the core, preventing partial reads from removing active suppression rules.
- Required read scopes match R3-02 (`crm.objects.companies.read`, `crm.objects.deals.read`, associations read) plus account-details verification.
