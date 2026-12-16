# R4-01 Admin demonstration

Use a fresh disposable database for this walkthrough. The files contain synthetic organizations and fictional contacts with reserved `.example` domains. They are scoped to the file-upload story in [the original R4 requirements](stories/06_R4_associations_source.md#r4-01-file-upload-source-csv--excel-migration).

| File | Purpose |
| --- | --- |
| [r4-01-baseline.csv](fixtures/r4-01-baseline.csv) | CSV fixture with two eligible organizations (`Harbor Library Network` + contact `Casey Rowan`, `Orchard Heritage Council`), one suppressed organization (`Redwood Outreach Circle`), and one invalid domain (`Copper Archive Group`) |
| [r4-01-workbook.xlsx](fixtures/r4-01-workbook.xlsx) | Multi-sheet workbook (`Read me`, `Association roster`) with 7 non-empty data rows covering merge, new organizations, suppression, within-file duplicate, missing identity, malformed domain, member counts, optional people, and an unmapped attribute (`Intake Reference`) |
| [r4-01-workbook.xls](fixtures/r4-01-workbook.xls) | Legacy `.xls` workbook (`Read me`, `Member Roster`) with 2 synthetic organizations and zero-padded formatted phone values |

## Local startup commands

Start the CRM web app and offline worker from this worktree against the same disposable SQLite database path:

```powershell
python -B app.py --demo --db instance/r4-01-admin-walkthrough.sqlite3 --port 5000
python -B worker.py --offline --once --db instance/r4-01-admin-walkthrough.sqlite3
```

## Admin walkthrough (screen and expected counts)

1. Sign in as the seeded local Admin (`admin@example.test`) and open **Suppression**. Under **Add rules**, choose **domain**, enter `r401-blocked.example`, choose **Manual**, and click **Add rules**.
2. Open **Sources**. Under **Upload organizations and contacts**, optionally run `r4-01-baseline.csv` first (4 staged rows: `2 imported`, `1 suppressed`, `1 invalid`; check Assignments to confirm nothing appears before confirmation). Then choose **Create a new file-upload source**, enter `R4-01 Demo Import`, select `r4-01-workbook.xlsx`, and click **Upload and stage file**.
3. On **Choose a worksheet**, select **Association roster**, re-attach `r4-01-workbook.xlsx`, and click **Stage selected worksheet**. Expect **File upload preview** showing uploader `Avery Admin`, worksheet `Association roster`, and `7 non-empty data rows` with zero accounts or contacts created yet.
4. Under **Map columns**, review the suggested mappings, map **Organization ID** (`Source row ID`), **Organization Name**, **Website**, **Type**, **Country**, **State / Region**, **City**, **Members**, **Organization Phone**, **Company LinkedIn URL**, and the optional person columns (**First Name**, **Last Name**, **Title**, **Email**, **Phone**, **LinkedIn URL**). Under **Keep extra account columns**, check **Intake Reference**. Under **Defaults - fill blank row values only**, set **Organization type** = `Association`, **Event platform** = `Unknown`, **Sales region** = `US`, **Tags** = `r4-01-demo`. Under **Save a reusable source template**, check **Save this mapping for later uploads from this source**, name it `Roster layout`, and click **Save mapping and preview**.
5. Expect **Preview counts**: `Duplicate: 1`, `Invalid: 2`, `Merge: 1` (or `New: 3` if `Harbor Library Network` was not seeded/imported beforehand), `New: 2`, `Suppressed: 1`, `Filtered out by current rules: 0`, `Selected for this promotion: 7`.
6. Under **Promotion filters**, set **Filter 1** to **Members** / **Numeric minimum - at least** / `1000`, and click **Recalculate preview**. Expect `Filtered out by current rules: 3` (`Juniper Learning Circle` with 350 members plus the 2 invalid rows without member counts) and `Selected for this promotion: 4`. Confirm that `Bayview Makers Guild` and `Juniper Learning Circle` still do not exist in **Assignments** before confirmation.
7. Under **Confirm promotion**, click **Confirm and promote selected rows**, then run `python -B worker.py --offline --once --db instance/r4-01-admin-walkthrough.sqlite3` and refresh the run page. Expect `2 imported` (`Harbor Library Network`, `Bayview Makers Guild`), `1 filtered` (`Juniper`), `1 suppressed` (`Redwood`), `1 duplicate`, and `2 invalid`. Click **Download error and skipped-row CSV** (`upload-<run_id>-errors.csv`) to verify physical row numbers and actionable reasons (`filtered`, `suppressed`, `duplicate`, `invalid`).
8. Open `Bayview Makers Guild` from **Assignments** to verify `Association` type, `R4-01 Demo Import` source tag, **Uploaded source attributes** (`Intake Reference`, `tags`, `region`, `platform`), and linked contact `Avery Ellis` (`Upload`, `Email unverified`).
9. Return to the staged run, clear **Filter 1** (`No filter`), click **Recalculate preview** (`Selected for this promotion: 7`), click **Confirm and promote selected rows**, and run the worker again. `Juniper Learning Circle` is now promoted from the same staged run without re-uploading (`3 imported`, `4 skipped`).
10. Return to **Sources**, select existing source **R4-01 Demo Import**, re-upload `r4-01-workbook.xlsx`, and choose **Association roster**. Expect the duplicate-SHA-256 alert pointing to the earlier run, automatic prefill of the saved `Roster layout` mappings/defaults/kept columns, and the required confirmation checkbox (`I reviewed the earlier run and want to process this same file again.`). Confirming and running the worker adds zero duplicate accounts or contacts.
11. Open **Audit log** and filter by **Source upload staged** to confirm the acting user (`Avery Admin`), source slug (`r4-01-demo-import`), and run ID are recorded; sign in separately as the seeded Manager (`manager@example.test`) and visit `/sources` to confirm `403 Forbidden`.

## Recovery and re-import notes

- Filtered-out rows (`status = 'filtered'`) stay in `raw_records`; clear or adjust **Promotion filters**, click **Recalculate preview**, and confirm again without re-uploading.
- Failed or interrupted runs resume deterministically from `last_row` in `file_upload_runs` via **Retry or promote selected rows**; already-imported rows (`imported` / `unchanged`) are skipped, and stable `(source_slug, source_id)` and unique email/LinkedIn constraints prevent duplicate operational rows.
