# R2-12 database rehearsal

Use a disposable Neon child branch of the CRM database you intend to rehearse. In Neon, open **Connect** for that branch and turn pooling off. Keep its full connection string private.

Run in the checkout containing R2-12:

```powershell
python -B rehearse_r2_12.py --production-host <production-hostname> --expected-rehearsal-host <child-hostname>
```

Enter the child connection string at the hidden prompt. The script checks the destination and copies the branch's user IDs, workflow audit events and existing structured log into a transaction-local test schema. It runs the application's actual audit migration twice there. It reports counts only.

**Pass conditions**

- Every supported event has a structured entry with the correct actor and action. Existing structured entries survive.
- Running the migration twice produces the same audit entries. A historical timestamp that cannot be placed on a calendar day is reported separately.
- Closing the transaction removes the test schema. A migration failure also rolls back the copy. Application tables in the selected branch are only read.

This command verifies the migration against the branch's own data. UI, permission and workflow acceptance tests are separate checks.
