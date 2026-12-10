# R3-02 HubSpot delivery adapter contract

Use the R3-01 encrypted Service Key and deployment-configured developer account ID. Verify the account ID and developer test account type before each delivery session. A mismatch or an unreadable identity ends the session before object access.

| Observable requirement | Pass condition | Failure and recovery |
| --- | --- | --- |
| Company, contact and pushed deal lookup | Exact search by normalized domain, email or outbound tool ID returns zero or one object | Ambiguous or incomplete results stop the write |
| Existing open deals | Examine deals linked to the company in every pipeline, including paginated associations, using the provider's closed flag. For a previously saved deal missing from the company list, read the active record by ID and confirm an open deal's reverse company link | An unresolved association, missing closure flag or incomplete batch prevents a new deal. A closed deal or an explicit 404 on its active-record lookup permits the check to continue |
| New objects and associations | POST the requested properties and any initial associations together. PUT the default association when linking existing objects | An uncertain create response triggers reconciliation. Updates and associations can be replayed |
| Note and meeting reconciliation | Look only within the target deal's associated activities. Match the handoff-specific marker | Reconcile a lost response before any further creation. Multiple matches require review |
| Secret handling | Fixed TLS destination, bounded replies, typed safe failures | Exclude response bodies, tokens, raw exceptions and personnel data from errors |

The delivery service owns checkpoint persistence and the rule for unresolved writes. The adapter issues one POST per create call. It reports network errors, unreadable successful responses and server-side failures during creation as uncertain outcomes.

## Endpoints and permissions

The settings and delivery adapters pin the same HubSpot API version, `2026-09`. `{root}` below means `/crm/objects/2026-09`. Only numeric object identifiers and known object types can enter resource paths.

| Operation | HTTP contract | Developer account permission to exercise |
| --- | --- | --- |
| Verify identity | `GET /account-info/2026-09/details` | Successful account-details read, matching portal and developer test type. [Account details](https://developers.hubspot.com/docs/api-reference/latest/account/account-information/get-account-details) |
| Company | `POST {root}/companies/search`, `POST {root}/companies`, `PATCH {root}/companies/{id}` | `crm.objects.companies.read` and `crm.objects.companies.write`. [Companies](https://developers.hubspot.com/docs/api-reference/latest/crm/objects/companies/guide) |
| Contact | `POST {root}/contacts/search`, `POST {root}/contacts` | `crm.objects.contacts.read` and `crm.objects.contacts.write`. [Contacts](https://developers.hubspot.com/docs/api-reference/latest/crm/objects/contacts/guide) |
| Deal | `POST {root}/deals/search`, `POST {root}/deals/batch/read`, `POST {root}/deals` | `crm.objects.deals.read` and `crm.objects.deals.write`. [Deals](https://developers.hubspot.com/docs/api-reference/latest/crm/objects/deals/guide) |
| Note | `POST {root}/notes/batch/read`, `POST {root}/notes` | Read the note body and create an associated note. Current endpoint scope lists include activity scopes (`crm.objects.notes.read` / `write`) and CRM object scopes. [Notes](https://developers.hubspot.com/docs/api-reference/latest/crm/activities/notes/guide) · [Create note](https://developers.hubspot.com/docs/api-reference/latest/crm/activities/notes/create-note) |
| Meeting | `POST {root}/meetings/batch/read`, `POST {root}/meetings` | Read the meeting body and create an associated meeting engagement. Current endpoint scope lists include activity scopes (`crm.objects.meetings.read` / `write`) and CRM object scopes. [Meetings](https://developers.hubspot.com/docs/api-reference/latest/crm/activities/meetings/guide) · [Create meeting](https://developers.hubspot.com/docs/api-reference/latest/crm/activities/meetings/create-meeting) |
| Associations | `GET {root}/{source}/{id}/associations/{target}`, `PUT {root}/{source}/{id}/associations/default/{target}/{id}` | Read and write links between the relevant object types. The default-association endpoint lists CRM object scopes. Verify each relationship with the Service Key. [Associations and direction-specific IDs](https://developers.hubspot.com/docs/api-reference/latest/crm/associations/associate-records/guide) |

HubSpot's generic object endpoints publish a broad scope catalog. Establish the installed key's effective permissions by creating fresh synthetic objects in the verified developer account and reading back their IDs, fields and relationships. Successfully listing owners and stages alone only exercises the R3-01 reads. A 403 is reported as a safe scope failure.

The local CRM exercised the key in developer account `248280177` on 10 December 2026. It created and read back one synthetic company, two contacts, one deal, two notes, one meeting and their associations. Direct reads confirmed company and deal metadata and the existing open deal's reverse association. These operations establish the key's effective R3-02 permissions in that developer account. [Live synthetic verification](r3-02-delivery.md)

The original R3-01 story names a private app token. The implementation uses the scoped, account-managed Service Key that HubSpot recommends for new system-to-system integrations. It uses the same server-side Bearer header and the existing encrypted R3-01 store. Delivery originates from the CRM handoff workflow without HubSpot webhooks. [HubSpot Service Keys](https://developers.hubspot.com/changelog/service-keys)

## Migration rehearsal and recovery

The rehearsal passes when every pre-existing local table in the current CRM schema retains its row count and the contents of its original columns after each migration and after rollback. A change to a campaign or any other pre-existing record must fail the check even when its table still has the same number of rows. Views, foreign tables and records in other schemas are outside this check.

The normal handoff migration adds nullable remote ID and portal columns, a delivery checkpoint table, and an account/handoff lookup index. The working application enrolls new handoffs at creation. Existing handoffs have no automatic delivery record.

For a Neon rehearsal, select a disposable child in Neon. In Connect, turn pooling off. Read its hostname and branch ID from the child. Identify the production, parent and currently hosted Render database hostnames separately. Run this in an interactive terminal in the release checkout, substituting hostnames only.

```powershell
python rehearse_r3_02.py --branch-id <child-id> --expected-rehearsal-host <child-host> --production-host <production-host> --parent-host <parent-host> --render-host <render-host>
```

Paste the full child URI at the hidden prompt. For automation, the same script can read the process-local secret `CRM_R302_REHEARSAL_DATABASE_URL`. A read of the Neon branch ID, where available, must agree with the requested target. The script rejects any listed protected endpoint, including its pooled alias. It compares hashes and counts of pre-existing columns and records, runs the migration twice, checks historical enrollment, rolls back the entire transaction, and checks the original columns and data again. Only row counts and branch identification are printed. A failure during DDL rolls back the same transaction.

After a deployment, preserve any accumulated HubSpot delivery checkpoints and remote identifiers. They support reconciliation after a rollback of application code. Removing the checkpoint table or unlinking a remote ID can erase evidence that a create already succeeded.

## Local verification on 10 December 2026

The R3-02 wire tests first failed to import the missing adapter on baseline `4356a10`. Two subsequent regressions reproduced rejection of an empty successful association response and the absence of reconciliation for locally known deal IDs. After correction, all 12 HTTP contract tests passed with synthetic responses. The 13 R3-01 settings-provider tests also passed.

The rehearsal tests first failed to import the missing R3-02 rehearsal. Four tests then passed, including three PostgreSQL 17.12 tests on loopback. They exercised a child with three historical handoffs, existing R3-02 IDs, a same-count credit mutation, accidental historical enrollment, repeated DDL and transaction rollback. The runner found zero leftover test schemas. [Provider checks](../tests/test_r302_delivery_provider.py) · [Rehearsal checks](../tests/test_rehearse_r302.py)

A later loopback regression reproduced two omissions in the table allowlist. Changing a campaign name without changing the row count passed verification, and a table with quotes in its name was missing from the counts. After switching to PostgreSQL's catalog, all six rehearsal tests passed, including five on PostgreSQL. They check that a campaign change fails the rehearsal and rolls back, that quoted identifiers work, and that views and tables in other schemas stay outside the result. The migration test also asserts that the HubSpot delivery provider opens zero sessions. [Rehearsal regression tests](../tests/test_rehearse_r302.py)
