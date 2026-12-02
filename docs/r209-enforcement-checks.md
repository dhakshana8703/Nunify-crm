# R2-09.2 and R2-09.4 daily credit enforcement checks

Each new search or email unlock reserves one credit under the current enrichment workflow. The ledger can contain fractional charges. An SDR who has less than one credit available must see the actual remainder and local midnight reset. Neither action may reserve a job in that case.

A reduction in an SDR's quota applies to provider calls that have not started, including safe retries. Check capacity at the worker claim inside the same transaction used for queue reservations. An existing reservation must not count against itself. If a reduction leaves room for only one pending job, earlier reservations take priority. Other in-flight and failed reservations continue to consume capacity. Deferred requests can proceed when capacity becomes available, using the same request identity. A retry crossing midnight must respect the new day's available capacity. Prior confirmed charges and jobs held for reconciliation remain governed by R1-08.

Admin and Manager requests remain exempt from a personal daily quota at both enqueue and dispatch. Tests use isolated records, a fixed clock, and an offline provider. Observable checks include denial messages, provider invocation counts, saved job state and credit ledger rows.

A paid unlock dispatched before midnight can return a receipt after midnight. Until that response is settled, the in-flight call reserves capacity against the current day as well. Its confirmed receipt replaces the reservation. Only an actively processing paid request carries this reservation across days. If it fails, existing R1-08 reconciliation prevents an automatic retry. Prior-day failed jobs and queued, never-dispatched requests do not reduce the new day's remaining quota.

## Evidence

| Case in `tests/test_r209_enforcement.py` | Observation before the correction |
| --- | --- |
| `test_search_and_unlock_refuse_fractional_remainder_smaller_than_one_reservation` | A search was accepted with 0.5 credits left. The next unlock then reported zero because the search had reserved a whole credit. |
| `test_lowered_quota_limits_dispatch_in_reservation_order_and_can_resume` | After reducing the limit to one, an inline dispatch delivered the second of two pending reservations out of order. |
| `test_safe_retry_checks_current_day_before_provider_and_keeps_request_identity` | A retry reached the provider after the new day's quota had already been consumed. |
| `test_in_flight_paid_unlock_at_midnight_reserves_capacity_until_receipt` | While a paid call was awaiting a receipt, the new day's competing request was accepted with HTTP 303. |
| `test_simultaneous_enqueues_share_one_remaining_credit` | The existing write transaction already admitted just one request. |
| `test_admin_and_manager_dispatch_at_zero_personal_quota` | Regression coverage for both exempt roles executing through the worker. |

`crm_core/growth.py` makes quota decisions at enqueue and again at dispatch. `growth_store.py` measures posted and reserved capacity using the existing transaction and ledger. The fixtures call the same application routes and worker code on SQLite and PostgreSQL without contacting Apollo.

Local SQLite verification on 2 December 2026 passed all 27 tests in `QuotaEnforcementTest`, `DailyQuotaTest`, `CreditSettlementTest`, and `GrowthHandoffCoreBoundaryTest` in 209.659 seconds, with zero skips.
