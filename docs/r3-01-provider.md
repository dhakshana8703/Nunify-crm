# R3-01 HubSpot provider contract

Goutham's [R3-01 story](stories/05_R3_hubspot_handoff.md) and [architecture sections 5 and 7](architecture.md) place connection and schema configuration with the Admin. A Service Key authenticates the server using the Bearer header. The user supplies it through the Admin settings form. [HubSpot Service Keys](https://developers.hubspot.com/changelog/service-keys)

| Operation | Endpoint and relevant documented scope |
| --- | --- |
| Verify portal | `GET /account-info/2026-09/details`. Require both `portalId` equal to the deployment's authorized ID and `accountType=DEVELOPER_TEST`. The endpoint's OpenAPI lists `oauth`. An inaccessible identity endpoint blocks all subsequent operations. [Account details](https://developers.hubspot.com/docs/api-reference/latest/account/account-information/get-account-details) |
| List pipelines and embedded stages | `GET /crm/pipelines/2026-09/0-3`. The operation lists `crm.schemas.deals.read` among its alternative scopes. It also accepts `crm.objects.deals.read`; R3-01 needs no deal-record reads. [Pipelines](https://developers.hubspot.com/docs/api-reference/latest/crm/pipelines/get-pipelines) |
| List assignable owners | `GET /crm/owners/2026-09`, `crm.objects.owners.read`. Follow each opaque `after` cursor on the same endpoint. Store the owner ID. HubSpot user IDs refer to a different entity. [Owners](https://developers.hubspot.com/docs/api-reference/latest/crm/owners/get-owners) |
| Inspect schema | `GET /crm/properties/2026-09/{objectType}`, `crm.schemas.companies.read` and `crm.schemas.deals.read`. [Read properties](https://developers.hubspot.com/docs/api-reference/latest/crm/properties/get-properties) |
| Add missing schema | `POST /crm/properties/2026-09/{objectType}`, `crm.schemas.companies.write` and `crm.schemas.deals.write`. Use the company and deal information groups. [Create properties](https://developers.hubspot.com/docs/api-reference/latest/crm/properties/create-property) |

The provider reads company and deal property definitions, then creates missing entries among the six required names. It does not request company, contact or deal record writes.

HubSpot's Service Key guide documents account-level REST credentials with selectable scopes. Its account details OpenAPI declares the operation scope `oauth`. The documentation does not establish that every Service Key has this scope or can select it. Test connection performs the actual authenticated account details GET. If it returns 403, open **Development > Keys > Service keys**, choose the test key and select **View logs**. Use **Edit** to review the key's granted scopes. If the needed scope is unavailable, ask the test account's HubSpot administrator or HubSpot Support to confirm whether account details is supported for that key. Keep provisioning blocked until the authenticated response supplies both identity fields. Pipeline labels, owner IDs and OAuth access-token introspection do not establish the developer-test account type. [Service Key setup and logs](https://developers.hubspot.com/docs/apps/developer-platform/build-apps/authentication/account-service-keys) and [account details OpenAPI](https://developers.hubspot.com/docs/api-reference/latest/account/account-information/get-account-details.md)

## Observable checks written before implementation

- Connection returns the verified account ID, active pipeline/stage IDs and labels, and active owner IDs and names. A second owner page must contribute its owners. A credential remains confined to the HTTPS authorization header.
- A wrong account ID, wrong account type or missing account metadata halts a catalog read or schema operation at the identity request.
- Existing writable text properties are preserved, including their labels. Incompatible existing definitions stop setup before the first write. Concurrent creation is accepted only after a fresh read of the exact compatible property. A repeat after completion creates zero properties.
- A rejected key, missing scope, rate limit, service failure, timeout, malformed response or redirect returns an actionable sanitized error. The adapter never follows redirects or emits remote error bodies. Success after a partial failure requires a fresh read and reconciliation.
- Live account details and schema authorization must be demonstrated with the administrator's test key. Passing a mocked transport verifies the contract only. The two user-reported GETs exercise pipeline and owner reads.
