# R3-01 persistence acceptance cases

Goutham's R3-01 requires encrypted credentials, persisted pipeline and stage, a naming template and a mapping from each participating AE to an owner and region. Architecture sections 4, 5 and 7 place configuration under Admin. This layer persists only outbound integration settings.

- S1. The additive migration can be run twice on an existing database. Existing users, assignments, contacts, activities and handoffs remain intact. A single integration settings row starts disconnected, with the story's default template. No existing user fields are repurposed.
- S2. A dedicated deployment secret, `CRM_HUBSPOT_ENCRYPTION_KEY`, holds a Fernet key separately from the database and Flask session secret. Writes require a successful provider identity check in the service. Persist only authenticated ciphertext. Neither the storage read model nor the audit trail contains plaintext or ciphertext. Missing or incorrect encryption material fails closed.
- S3. A verified catalog, encrypted key and configuration revision change atomically. Persist the normalized pipeline, stage and owner choices returned by the provider. Refresh retains selections still available in the same account and removes obsolete choices. An unrelated portal cannot inherit selections or AE mappings.
- S4. A settings write stores the validated pipeline, stage, naming template and active AE mappings atomically. Each active mapped AE has a provider owner and a region. Several AEs may share a provider owner. Reject stale forms, inactive AEs and changed roles. Keep the existing sales region/user records intact.
- S5. Record successful property initialization counts against the configuration revision and actor. A retest or credential rotation on the same portal preserves its last check. Changing portals clears it. A late response cannot overwrite a newer revision. Audit only safe summaries. A failed mutation rolls back both settings and audit.
- S6. Run the production migration on disposable SQLite and PostgreSQL. The optional Neon command verifies a designated direct rehearsal endpoint, compares product-data fingerprints, checks that re-running the migration preserves settings and rolls back rehearsed DDL.
- S6a. On the isolated Release 2 branch, compare every stored row of users, accounts, people, current ownership, assignment history, activities, tasks, handoffs, suppression, queued/reserved enrichment requests and the posted credit ledger. Check before migration, after each execution and after rollback. A missing required table or a change to a value at the same row count must fail. Include existing team memberships, coverage, handoff receipts, audit history and saved account/contact source links in the same checks. Report table counts only.

Use the original stories for product acceptance. Database revisions, encryption failure cases and rollback tests are engineering safeguards.

The operator can use `--check-connection` with the rehearsal command and the same branch and hostname arguments. It must establish a read-only connection, verify the target and exit before migrations or record snapshots. A mismatch must fail even on a reachable database.

## Neon rehearsal

In the Neon Console select the designated rehearsal branch and copy its branch ID from Overview. Open Connect for that same branch, turn off connection pooling and note the direct hostname. Supply that hostname independently of the URI. The script checks it against the target and refuses the production compute. If Neon provides a branch ID through the SQL session, it must also match. The success message identifies which evidence established the target. [Neon branch connections](https://neon.com/docs/manage/branches#connect-to-a-branch)

```powershell
python -B rehearse_r3_01.py --branch-id <rehearsal-branch-id> --expected-rehearsal-host <direct-rehearsal-host> --production-host <production-host>
```

The script reads the direct URI from `CRM_R301_REHEARSAL_DATABASE_URL` or a hidden local prompt. A match against the configured CRM endpoint also blocks the run. On the selected branch it fingerprints users, companies, contacts, account ownership, assignment history, activities, tasks, handoffs, suppression rules, credit requests and the credit ledger. It includes existing team memberships, coverage periods, delivery receipts, source links, account merges, workflow settings and audit history. It compares those fingerprints after each of the two migration executions and after rollback. The final JSON reports only row counts for tables checked. An empty table has a count of zero. An absent optional table is omitted.

For local and CI tests, `CRM_TEST_POSTGRES_URL` designates the disposable database used by the project's per-test schema fixture. Do not point this regression variable at a hosted application database.

## Execution evidence

The R3-02 prerequisite includes an observable check through the R3-01 Admin forms. In a disposable CRM, save two different HubSpot owners and regions for two active AEs. Reload, verify both persisted pairs, then clear one mapping. The second AE must retain its own owner and region. Run the storage encryption checks with a synthetic Service Key on both supported database engines.

On December 10 the storage, signed-in integration, core, provider and web suites passed **39 tests, zero skips** using SQLite and a disposable loopback PostgreSQL 17.12 cluster. The cluster reported zero leftover `nunify_test_*` schemas. The signed-in integration check stored two distinct owner ID and region pairs, reopened the application, read both pairs from SQL and cleared one via its Admin form. The remaining pair was intact. Both database engines passed the encryption check against the stored ciphertext, authenticated decryption of a synthetic token, failure with missing, invalid and unrelated keys, and absence of the token and ciphertext in public state and both audit projections. The checks use a fixture token and a new ephemeral encryption key. [Storage tests](../tests/test_r301_storage.py) · [Admin form integration test](../tests/test_r301_integration.py)

Before implementation, the storage and rehearsal modules were absent and both new suites failed to import. The earlier audit projection also failed the assertion for the new settings action. A malformed-URI test subsequently reproduced a parser error containing the synthetic password. The corrected CLI emits a fixed error.

| Cases | Executed verification |
| --- | --- |
| S1, S2 | `test_repeat_migration_preserves_users_choices_and_ciphertext` covers initial state, encrypted bytes, decryption, both audit stores and migrations on saved data. `test_missing_invalid_and_wrong_vault_never_expose_key` checks missing, malformed and unrelated encryption keys. |
| S3, S4 | `test_invalid_mapping_rolls_back_and_archived_choices_are_removed` covers two successive verified catalog refreshes and removal of invalid selections. `test_cross_portal_replacement_clears_selections` and `test_each_ae_can_share_an_owner_while_retaining_its_own_region` cover tenant isolation and independent AE mappings. |
| S5 | `test_stale_or_peer_write_cannot_override_existing_key_or_choices` covers property counts, concurrent revisions, role denial and rollback of both audit and state. |
| S6 | `PostgresHubSpotRehearsalTest` verifies virgin and previously configured databases, record preservation and full DDL rollback after interruption. `HubSpotBranchVerificationTest` covers target identity checks, password redaction and error rollback. |

On December 8 the six storage cases passed on SQLite and again on disposable PostgreSQL 17.12. Both PostgreSQL rollback scenarios passed. The temporary schema cleanup check reported zero leftover schemas. All four branch guard tests passed on the final CLI. These results are local evidence. A Neon rehearsal report must identify its own branch and target check.

On December 9 the original rehearsal returned counts for only seven business tables. A PostgreSQL test changed a value while retaining the row count in each of tasks, suppression, credit jobs, posted credit history and coverage. The original rehearsal accepted all five changes. On the corrected rehearsal each produced a failure before the second migration, restored the original value and rolled back the HubSpot DDL. Other checks covered an optional history table absent from the original schema, a missing required credit ledger, and repeat migration on both fresh and previously configured databases. All nine rehearsal checks passed on the local disposable run (four PostgreSQL 17.12 cases and five command/branch checks), with zero skips and zero temporary schemas remaining.
