# R2-08 Contact page and manual contacts

[Goutham's SDR core story](stories/02_R2a_sdr_core.md#r2-08-contact-page-and-manual-contacts) supplies the four acceptance checks. R2-02 supplies outreach status and R2-03 supplies the fixed-contact activity form. The release baseline is `c3fbfd3`.

| Check | Observable result |
|---|---|
| R2-08.1 | A rep with access sees the contact name, title and persona when known, the email state, available phone and LinkedIn, company link, outreach status, contact-only activity and open tasks. Mark a missing email as unavailable and a locked Apollo email as locked. A recognizable saved LinkedIn variant opens the matching canonical profile. A held or locked contact keeps existing channel restrictions. |
| R2-08.2 | The rep can log activity for this contact, change outreach status, select Wrong person or Do not contact, edit permitted details, and use Mark Positive. A contact's Mark Positive link opens the existing handoff form at the account with this eligible contact selected. Existing opt-out, handoff eligibility and revision checks apply. Recheck active role and current account scope inside the write transaction for contact changes and the handoff. Keep Apollo-locked email out of newly queued handoffs and out of old snapshot views or delivery while the contact remains locked. |
| R2-08.3 | Add contact on the company page accepts name, title, email, LinkedIn, phone and persona, saves `origin = manual`, and shows the new contact for that account. Save uses the current assigned-account permissions and suppression rules. |
| R2-08.4 | A manual create or edit rejects a same-account email or LinkedIn identity already saved on another row, including legacy URL variants and case or surrounding whitespace on saved email. A blank channel does not identify a contact. The check excludes the row being edited and only checks changed identity fields on edit. Existing archive identity reservations and same-account unique indexes remain effective. Other accounts can use the same identity without disclosing any stored contact. |

## Baseline to verify

The page, action forms and standard duplicate checks already exist. Check six suspected gaps before editing behavior.

1. Missing or locked email has no explicit email status.
2. Valid legacy LinkedIn links are absent from Contact details.
3. Contact or handoff writes can use a sign-in that was revoked just before the write.
4. Mark Positive from Contact lands on a collapsed handoff form.
5. A handoff snapshot can surface a legacy email on a still-locked Apollo contact.
6. A new contact can duplicate a legacy same-account email or LinkedIn identity.

Use disposable saved fixtures, different users and offline provider doubles. Leave existing historical rows intact. Apply contact identity decisions in the core, persistence and querying in SQL adapters, and presentation in Flask and its templates. Verify the actual save routes on SQLite and disposable PostgreSQL.

## Verification

The baseline reproduced all six gap groups. The manual entry form already saved the requested fields and manual origin. The new failing tests exercised the saved contact fields and links, the actual create, edit and status routes, and the Mark Positive handoff. The baseline first hit a Windows test-directory cleanup error. A fresh run with test-only sidecar cleanup confirmed that a deactivated actor could create, edit and mark a contact Do not contact.

| Test selection | Verified outcome |
|---|---|
| `test_r208_contact_details.ContactDetailsTest test_contact_workflow test_suppression_visibility` | 9 SQLite checks passed. |
| `test_r208_contact_writes.ContactWriteTest test_r201_route_permissions` | 9 SQLite checks passed. All reviewed writes reject deactivation or loss of scope before saving. |
| `test_r208_contact_duplicates.ContactDuplicateTest test_contact_workflow test_workflow_core` | 20 SQLite checks passed. Includes normalized identities already saved in legacy formats, edits, archives and other companies. |
| `test_r208_contact_handoff.ContactHandoffTest test_sales_extensions test_growth_handoff_core_boundary` | 14 SQLite checks passed. Includes current authorization, the correct selected contact, locked-email visibility and offline delivery. |
| Combined R2-07 and R2-08 checkout with contact, outreach, suppression, activity, route permissions, sales and core regression suites | 73 SQLite and core checks passed in 166.381 seconds. |
| The four R2-08 PostgreSQL test classes in the combined R2-07 and R2-08 checkout | 13 passed on disposable PostgreSQL 17.12. Temporary schemas were cleaned up and the PostgreSQL server stopped. |

Each count is the result of its listed run. GitHub publication and Render verification remain pending.
