# R2-07 Account page

Goutham's R2-07 in [SDR core stories](stories/02_R2a_sdr_core.md#r2-07-account-page) defines these checks. The starting point is the tested R2-04 commit `c3fbfd3`.

| Check | Observable result |
|---|---|
| R2-07.1 | Open an account and find its name, linked organization domain, type, platform and available detail, region, members, next event, fit score, stage, permanent owner and source tags in the header. Unknown region and member counts remain unknown. A website link uses the organization's saved domain, with no link for an invalid host. |
| R2-07.2 | Why this account displays Cvent event names, available dates and saved Cvent links. Show “Uses Cvent - confirmed” when saved evidence confirms it. A Directory-only account shows its own evidence and a website-detected platform keeps its detection status. Use saved evidence in a view section that can accept richer signals in Release 4. |
| R2-07.3 | Show upcoming events, including today in the account owner's calendar, earliest first. The header and events list use the same date when viewer and owner timezones differ. Show past events newest first and undated events last. Use stable ties and sort before paging. Keep the existing event API sort options. R1-10 owns role badges. |
| R2-07.4 | Show P1, P2 and Other groups in that order with outreach status, email status and an eligible LinkedIn link. Last touch means the latest logged inbound or outbound activity for that contact. Internal notes do not count. A rep can see when there is no saved touch. Keep blocked contact channels and locked Apollo fields private and preserve the existing contact selection forms. |
| R2-07.5 | Timeline shows account-level and contact-level activity, newest first, and preserves existing account scope. |
| R2-07.6 | On an eligible account, an authorized user can find contacts, unlock an eligible email, add a contact, log activity, create a task, choose Nurture or Disqualified, and use Mark Positive when its existing handoff conditions are met. Use existing provider, suppression, eligibility and handoff rules. R1-12 and R2-09 retain their documented scope. |
| R2-07.7 | A manual Disqualified action requires one of wrong fit, no events, already customer, competitor or other. Reject missing or unknown reasons, stale forms and unauthorized submissions without changing the record. Save the stage and reason atomically, use audited history for the reason, and show the saved manual reason when the account is disqualified. Existing qualification-driven stages can have no manual reason. |

The R2-07 account action is available to staff and SDRs with existing write access to the account, consistent with the SDR story. Read-only access grants no stage action. Keep handoff state protected. Manual stage changes update the sales stage and audit trail. Qualification scores, suppression rules, contact data and task history remain under their existing workflows.

Verify at the rendered account route with a disposable account with Cvent and Directory evidence, one Directory-only account, a second SDR, and offline provider doubles. Record the failing baseline for each missing behavior before applying the change. Keep evidence source-neutral at the CRM boundary, data access in adapters and stage transition decisions in the core.

## Local verification

The original build reproduced the missing header fields and evidence, past-first events, ungrouped contacts and absent stage action. The account-wide timeline passed its new check on the original build. Follow-up review reproduced a calendar difference between the header and event list when the Manager and owner were on different dates. Both now use the owner's calendar.

| Command selection | Result |
|---|---|
| `test_r207_evidence.AccountPageEvidenceTest test_r207_account_stage.AccountStageTest test_core_boundary` | 11 passed on the final SQLite and core run, including the mixed-timezone case, disqualification audit rollback and protected stages. |
| `test_contact_workflow test_suppression_visibility test_r202_ui test_r203_activity_dialog` | 22 SQLite checks passed, including separate contact touch histories and hidden channels for locked or suppressed contacts. |
| `test_r207_account_stage.AccountStageTest` plus the route-list and peer/AE checks from `test_r201_route_permissions` | 6 SQLite checks passed. |
| `test_account_profile test_demo test_workflow` with the first three evidence checks | 14 SQLite checks passed. |
| Selected search, unlock and scope checks from `test_r108_ui_apollo.ApolloUiTest` with `test_sales_extensions test_r204_ui` | 11 SQLite checks passed. Apollo was represented by a test double. |
| `test_r207_evidence.PostgresAccountPageEvidenceTest test_r207_account_stage.PostgresAccountStageTest` | 8 passed on the final disposable PostgreSQL 17.12 run. Temporary schemas were removed and the server stopped. |

All seven acceptance checks have local evidence. Build and deployment on Render remain pending.

> **Global scoring policy note:** When `scoring_enabled` is `OFF`, the Account page shows paused-scoring status rather than misleading automatic-stage messages, allows authorized manual contact search without requiring a fit score, and lets authorized staff record manual overrides without forcing automatic scoring. See [adr-scoring-policy.md](adr-scoring-policy.md).
