# R3-01 acceptance specification

The source is Goutham's Release 3 story R3-01 and architecture sections 4, 5 and 7. The Service Key supplied by an Admin replaces the story's private app token and still uses Bearer authentication. The operator selects the initial stage from the test portal. The example stage SQL in the architecture is configurable.

| ID | Action | Observable pass condition |
| --- | --- | --- |
| R3-01.1 | Sign in as Admin and open settings. Attempt the same actions as Manager, SDR, AE and an anonymous visitor. | Admin can configure the integration. Other roles cannot read settings, change them or trigger a provider call. Missing server configuration leaves existing CRM work available. |
| R3-01.2 | Enter a Service Key and test the connection. Retest or replace it, including with an invalid key. | A successful read verifies the bound developer test account and retrieves pipelines, stages and active owners. Only a successful test saves the encrypted credential and catalog. The password input renders empty after every response. Incorrect credentials, missing permissions, stale edits and provider failures preserve the previous configuration. |
| R3-01.3 | Choose a pipeline and stage, edit the deal template and refresh. | Only stages for that pipeline are offered and accepted. The initial template is `{account} - Outbound - {type}`. Unknown template fields and malformed templates are rejected. Refresh and a new session show saved settings. |
| R3-01.4 | Map an active CRM AE to a listed HubSpot owner and enter the AE's region. Change or remove that mapping. | Active AEs can be mapped independently. An unknown or inactive owner/AE, half-complete mapping, or stale form cannot overwrite valid data. Region is an Admin choice. |
| R3-01.5 | Explicitly provision missing company and deal properties. Repeat after success or a partial failure. | Recheck the remote account identity first. Create missing members of outbound_source, outbound_play, outbound_account_type, outbound_platform, outbound_sdr, outbound_tool_id on both object types. Retain compatible existing properties, surface conflicts and retry without duplicates. This action touches property definitions only. |
| R3-01.6 | Upgrade an existing database twice. Run an existing Release 2 workflow. | Existing CRM records, assignments, activity, local handoffs and pending statuses survive. Successful config writes are audited without credentials. |

The web adapter handles authentication, CSRF and forms. The core coordinates authorization, portal binding, configuration validation and the provider and store ports. The HTTP adapter owns HubSpot endpoints and the SQL adapter owns encryption, versioned atomic writes and storage. Network calls run outside write transactions. The server controls the permitted test account ID. The CRM stores only the credential ciphertext in the database and keeps the encryption key outside it. A change in configuration revision invalidates older forms.

Live evidence requires the designated Neon rehearsal branch and an Admin-entered credential for developer test account 248280177. Offline catalog, browser and schema tests use provider doubles. They verify different boundaries from live authentication and provisioning.

## Run the database rehearsal

The December 9 rehearsal used `r3-01-rehearsal`, branch ID `br-solitary-glitter-aosn1sjm`. That branch now serves the Render demo under the name `crm-demo`. For a repeat rehearsal, choose an isolated branch. Open **Connect** on that branch with pooling off and read its hostname independently of the connection string. Substitute the isolated branch ID and the two hostnames in the command below. The script reads the direct URI privately if `CRM_R301_REHEARSAL_DATABASE_URL` is unset.

To hand the URI to an agent running on this Windows computer, run the following in your own PowerShell. Paste the direct URI at the hidden prompt. Share only the branch's direct hostname so the agent can verify the destination independently.

```powershell
Read-Host 'Direct Neon rehearsal URI' -AsSecureString |
  ConvertFrom-SecureString |
  Set-Content -LiteralPath "$HOME\Desktop\nunify-crm\instance\r301-rehearsal-uri.dpapi"
```

Windows protects the file for the current user. The rehearsal runner can decrypt it under the same account and pass it in the child process environment as `CRM_R301_REHEARSAL_DATABASE_URL`. The existing app continues using its own database.

```powershell
python -B rehearse_r3_01.py --branch-id <isolated-branch-id> --expected-rehearsal-host <rehearsal-hostname> --production-host <production-hostname>
```

The command checks the endpoint before DDL. It compares a server-reported branch ID when available or reports that it used the independently supplied hostname. On that database it checks business data fingerprints, runs the normal schema creation twice, rolls back and verifies preservation. An actual pass is required before reporting a Neon rehearsal.

For a connection check alone, append `--check-connection` to the command above. It opens a read-only PostgreSQL session, checks the branch identity, and prints how it verified the target. A passing connection check and a passing migration rehearsal are separate results.

Enter the full Neon URI only at the script's hidden prompt in your own terminal. The two hostname arguments contain just the text between `@` and the following `/` in the respective URI. Take each from the **Connect** dialog on its named branch. The rehearsal uses the copy that already exists on the child branch and rolls back its changes. It requires no customer-data transfer or change to the Render database URL.

## Demonstrate the connection to Goutham

The hosted demo is configured. Sign in as **Pilot Admin** and open [HubSpot settings on Render](https://nunify-crm.onrender.com/admin/hubspot). Show **Verified HubSpot account 248280177**. To demonstrate a fresh catalog read, leave the Service Key field blank and click **Test connection**. Show **Sales Pipeline**, **Appointment Scheduled**, and Neha Shah’s saved mapping to owner **106438801** in **India**. The last two property checks each found 12 existing definitions and created zero. Refresh to demonstrate that the configuration persists. The steps below also cover initial setup on a fresh demo.

1. On the CRM demo deployment running this revision, configure `CRM_HUBSPOT_TEST_ACCOUNT_ID=248280177` and a dedicated `CRM_HUBSPOT_ENCRYPTION_KEY`. Keep the encryption key stable across restarts and back it up in the deployment secret manager. To generate a Fernet key into the Windows clipboard, use `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" | Set-Clipboard` and paste it into the secret setting. This is separate from HubSpot's Service Key.
2. Sign in as **Pilot Admin** and open **HubSpot settings** from the sidebar. The page path is `/admin/hubspot`. Check the test account number. Paste the test Service Key into the password field and select **Test connection**. Verify the account number again after the result. A blank key on a later test reuses the saved one.
3. Under **Deal settings**, select **Sales Pipeline** (`default`) and **Appointment Scheduled** (`appointmentscheduled`). Leave the story's default template in place, save the deal settings and refresh. The saved pipeline and stage should still be selected.
4. Under the AE mappings, find **Neha Shah**. Select HubSpot owner **106438801**, enter the region agreed for this test and select **Save AE mapping**. Refresh and check the saved owner ID and region. If Neha is missing, check in **Team** that her account is active with role **AE**.
5. Under **Company and deal properties**, use **Create missing properties**. The created and existing counts should add up to 12. Run it again and expect 0 created and 12 existing. If interrupted, use the same action to check which definitions still need creation.
6. In a separate browser session sign in as Manager, SDR or AE. The sidebar omits HubSpot settings, and direct navigation to the settings path requires Admin permissions. Existing positive handoffs keep their Release 2 state.

If the identity check returns 403, review the Service Key's activity log and permissions for account details first. Successful pipeline and owner reads alone do not prove portal identity or permission to create properties. See the [official endpoints and scope checks](r3-01-provider.md).

### Live demo evidence to record

For the Render walkthrough, compare the demo service's current database hostname with the authorized Neon demo compute before publishing to its auto-deploy branch. The rehearsal branch is a separate database. Configure a stable, demo-specific encryption key in the service's secret settings and set the test account ID to `248280177`. Once `/healthz` serves the published revision, enter the HubSpot Service Key in the signed-in application. Both the encryption key and the Service Key stay out of release evidence. On this already-provisioned developer account, the expected hosted property count is 0 created and 12 existing.

| Check | Evidence to capture |
| --- | --- |
| Running revision | The demo service's `/healthz` response header `X-CRM-Revision` matches the intended Git commit. |
| Account and catalog | **Test connection** shows verified account `248280177`. **Sales Pipeline** contains **Appointment Scheduled**. The main account is `248279875`; the expected ID stays set to the developer test account. |
| Saved choices | After refreshing, the selected pipeline, initial stage, default deal template, Neha's owner ID and the region chosen for the demo are still visible. |
| Property setup | On the first run, record the created and existing counts. Together they must cover 12 definitions. On the second run, record **0 created, 12 existing**. A portal that already has all 12 verifies their presence and idempotence. Its create permission remains unexercised by that run. |

For Goutham, demonstrate the configuration on the Admin screen. Creating a deal from **Mark Positive** belongs to R3-02. Setting up these property definitions requires no company, contact or deal records.
