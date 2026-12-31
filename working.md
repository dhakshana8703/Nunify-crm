# Consolidated R1 implementation tracker

Baseline `crm-test` at `d2b39eb`, isolated branch `r1-consolidated`. Historical acceptance remains 34 PASS, 29 PARTIAL, 9 FAIL, 5 BLOCKED and 0 NOT TESTED across 77 original criteria. This tracker records implementation evidence separately from that baseline. All IDs below refer to the original story criteria.

## First implementation slices

- R1-01.4 local campaign hold. Adding an effective rule pauses an existing active member in the writer transaction. An authorized reactivation while restricted is rejected. Already-generated campaign task completion cannot advance a paused or restricted membership. Removing a rule preserves the pause and prior records. Verify with disposable signed-in request tests. Provider stops remain a separate workstream.
- R1-04.1–.4 validation. Route applicable event extraction through a single deterministic validator. Keep structured rule, field, original value and correction details, with source URL available to review. Check each rule, multiple violations, applicable dates and preserved evidence. Corrections must revalidate before promotion.
- R1-05.1/.2 and R1-11.3 sales workspace. Apply the approved visible terminology and order the Accounts result by fit score descending, next event ascending, with missing values last and stable ties. Keep route and internal identifiers compatible.

## Outstanding criteria

| Original criteria and baseline | Implementation state | Files and tests | Dependency or approval |
|---|---|---|---|
| R1-01.4 PARTIAL | Local campaign hold and independent protections implemented | `workflow_store.py`, `crm_core/campaign.py`, `crm_core/tasks.py`, `crm_core/agenda.py`, `work_store.py`, `activity_store.py`, `campaign_store.py`, HubSpot sync core/store. Campaign and HubSpot overlap regressions reproduced the old behavior. | External membership and durable stop implementation, provider-side prevention proof and activation approval |
| R1-02.1–.7 PASS | Existing verification retained | Target merge regressions only when touched | Historical apply requires authorization |
| R1-03.3 PARTIAL | Historical evidence blocked | — | Verified names and source IDs |
| R1-04.1 PARTIAL, .2/.3 FAIL, .4/.5 PARTIAL, .6 BLOCKED | Saved Cvent worker slice implemented. Flags persist separately from evidence, with dates correctable during review. | `crm_core/extraction_validation.py`, source worker/run/review adapters, `cvent_import.py`, source review template. Validator and correction/replay tests passed. | Extend applicable upload/API/Directory coverage and structured correction of changed evidence on existing links. Exact prototype records still required. |
| R1-05.1 PARTIAL, .2 FAIL, .4 BLOCKED | User-facing terms implemented. External verification blocked. | Layout and page templates, `workflow_web.py`. Accounts renders Nunify Outbound. | Approved live Cvent verification |
| R1-06.3 PARTIAL | Historical evidence blocked | — | Authoritative ownership and allocation mapping |
| R1-07.3/.4/.6 PARTIAL | Unmapped Corporate fallback now requires review. Source review links to existing classification actions. Historical backfill blocked. | `crm_core/account_classification.py`, `templates/source_review.html`, classifier tests and engineering spec. | Accepted historical population. Queue still uses the existing classification screen for its actions. |
| R1-08.2 PARTIAL, .4 BLOCKED | Offline provider, uncertain response and ledger verification. Historical evidence blocked. | Existing Apollo provider and signed-in UI tests. The 50-point gate fixture enables scoring explicitly, retaining the approved scoring-off default. | Approved historical statement, cutoff, crosswalk and actual provider receipts |
| R1-09.1/.2/.5 PARTIAL, .3 BLOCKED, .4 FAIL | First/last observation timestamps implemented on the account provenance path. Full source registry/run contract and raw-page retention pending. | `crm_store.py`, `ingest_store.py`, `source_review_store.py`, source tag template, cross-source replay fixture. | Native capture/re-extraction contract and verified historical source links |
| R1-10.2 BLOCKED, .3 FAIL, .5 PARTIAL | Pending; historical links blocked | — | Verified legacy host links and shared review |
| R1-11.1/.4/.5 PARTIAL, .3/.6 FAIL | Accounts columns and ordering implemented. Scoped upcoming/past Events implemented. Bulk actions and saved filters pending. | `app.py`, `cvent_reads.py`, `workflow_web.py`, Accounts and Events templates; signed-in list and Events regressions. | Shared safety for bulk actions |
| R1-12.1 FAIL, .3/.4/.5 PARTIAL | Corporate fallback implemented for Unknown in selection and candidate classification. Named model, admin controls and migration pending. | `crm_core/growth.py`, R4-05 offline persona test, R1-08 engineering spec. The pre-fix test selected Event Lead for Unknown. | Named persona storage, department/seniority payloads and historical tags |
| R1-13.1/.2/.3/.4/.6/.7/.8/.9 PARTIAL, .10 FAIL | Added saved-source zero-record alert and comparison to five preceding runs. Admin email and native weekly collection still pending. | Saved export readers and `crm_core/source_worker.py`. Source connector fixtures reproduce missing zero-record handling and verify the 29%/30% boundary. | Native collector integration, worker proof on the rollout environment and approved source/email access |

Historical inventory inputs remain the exact prototype bad organizer and date records, historical names and allocations, accepted classified account population, old event-host and source crosswalks, and historical Apollo statement and credit reconciliation cutoff. Nothing was backfilled against durable data.
