# R2-10 local Mark Positive technical specification

Goutham's [six acceptance criteria](stories/03_R2b_sdr_completion.md#r2-10-mark-positive-local) depend on R2-02 contact status and R2-03 activity history. The active engineering brief also requires the SDR to record the promised next step.

| Criterion | Observable pass and failure conditions |
| --- | --- |
| R2-10.1 | The account form opens a labelled browser dialog from the account or a contact's Mark Positive link. The click from a contact retains the selected contact. The booked-meeting outcome requires a valid meeting time. The server rejects fewer than 30 trimmed context characters, other accounts' contacts, invalid AEs, and meetings with people outside P1/P2. |
| R2-10.2 | Saving retains the current actor, account, contact, AE, outcome, meeting time, context, promised next step and creation date. HubSpot status begins Pending and remains independent of the local mail queue. Upgrade adds Pending to existing rows without changing local delivery history. |
| R2-10.3 | Contact and eligible account move to Positive. Local email delivery retains Positive because Release 3 owns the HubSpot transition. A prior Handed off state stays intact. |
| R2-10.4 | A separately enabled notification adapter submits the saved handoff immediately after the database commit and preserves the claim/retry model. A test SMTP sink receives selected AE plus all active Managers, with account, visible contact details, selected outcome, meeting time, context, next step and the 10 most recent applicable activities. Rejected recipients prevent DATA acceptance. Stable message ID supports manual reconciliation after uncertain delivery. Existing suppression, ownership and locked Apollo email protections remain. |
| R2-10.5 | Manager and Admin headers surface a count of positive handoffs awaiting HubSpot. It links to the role-scoped Handoffs view. Other roles do not receive the staff notification. |
| R2-10.6 | The Handoffs view displays local delivery and HubSpot status distinctly. Pending HubSpot status carries forward to Release 3. |

After an authorized soft deletion of a contact, its saved handoff is retained as history. Links to it disappear from the account workspace as well as the staff list, and its detail page is unavailable.

The web route sends using SMTP only when `CRM_HANDOFF_EMAIL_ENABLED=1` and the required SMTP settings are configured. The outbox is the existing `handoffs` table. Delivery failure keeps the saved record for staff review or retry. An SMTP server might accept a message even when its response never reaches the CRM. The error asks staff to check the message ID before retrying an uncertain transmission. The automated checks use an offline provider or a dedicated localhost mail sink. HubSpot delivery and real notification provider rollout require separately authorized verification.

SMTP uses `CRM_HANDOFF_SMTP_HOST`, `CRM_HANDOFF_SMTP_FROM`, optional `CRM_HANDOFF_SMTP_PORT` (default 587), and optional paired `CRM_HANDOFF_SMTP_USERNAME` and `CRM_HANDOFF_SMTP_PASSWORD`. The server must support STARTTLS. To process a saved item after a web interruption, use the existing worker with `--send-handoff-email`. This flag and the SMTP setting both have to be enabled for worker email delivery. The worker's Apollo mode remains independent.

## Delivery checks

- With email disabled, a worker running in live Apollo mode must leave the handoff pending with zero delivery attempts and no receipt. The explicit offline trial may place it in the simulated AE inbox. A worker sending actual email requires both the SMTP configuration and the send-email flag.
- Saving a second handoff while an older one is pending immediately delivers only the handoff just saved. Its internal recipients are the selected active AE and every active Manager. The email contains the saved contact details visible to the SDR and the latest ten activities for that contact or the account in newest-first order. A locked contact's email stays hidden.
- An SMTP server may accept the message just before the process stops. If the database still shows an expired delivery in progress, automatic recovery must hold that handoff for staff review and show the stable message reference, including for older attempts with unknown transport. Reloads, repeat form submissions and the worker must not automatically send a second copy. An explicit retry by authorized staff remains available after checking the inboxes. Offline delivery can recover its durable local receipt without sending email.
- Verify actual SMTP commands, STARTTLS, message contents, envelope recipients and saved delivery state using a loopback mail sink and disposable users.
- For the Release 2b demo gate, measure from starting the SDR submission until the test inbox receives the message. Flag a result above 60 seconds.

`tests/test_r210_delivery.py` covers lease expiry, an already accepted offline message, and immediate delivery of a second handoff while an older one is pending. The SQLite baseline at `8e76d41` failed both expiry cases and passed the targeted-delivery case. After the fix, all three passed. The six checks in `MarkPositiveTest` also passed.

Run `python -B tests/verify_r210_smtp.py` with OpenSSL installed to exercise actual STARTTLS on localhost. The signed-in form returned HTTP 303, the sink captured one email to the chosen AE and Manager, and the stored receipt matched its Message-ID. The handoff showed delivered and HubSpot remained pending. This proves the local transport path. Delivery from Render still needs a hosted test mailbox.

## Submission checks

- R2-10.1 accepts an active AE and a contact on the authorized account. Reject missing or out-of-range IDs, and a booked meeting whose local time cannot be stored as a UTC instant. Return a validation message before any handoff, stage change, audit or email. The active engineering brief also calls for the agreed next step.
- R2-10.2 saves the selected account, person, SDR, AE, outcome, note, meeting instant and creation time together. A repeated submission for the same account and contact retains the first handoff and its original contents. Validate stale and simultaneous submissions against the stored record. An audit failure rolls back the submission before any email can start.
- R2-10.3 advances the revisions used by existing account and contact forms when their respective stage or status changes. A form opened before the transition must detect the change. Preserve a person's Handed off status and the existing protected account stages Positive, Handed off and Won. A replay must preserve both the status and revision.

## Screen checks

### Receiving AE access before email delivery

R2-10.2 records the selected AE's user ID when the SDR saves the handoff. The engineering brief requires the AE to see the promised next step. Architecture section 5.2 limits this access to their own handoffs and makes it read-only. R2-10.4 separately requires the notification email.

- An active SDR changed to AE on Team keeps the same user ID. After saving a handoff addressed to that ID, the recipient can open it from Handoffs and by its detail URL, including after refresh while email is pending, in progress or failed.
- A second AE with the same display name cannot see the row or open its details. Access to the handoff grants no write, retry or export permission. Archived contacts and companies stay outside the list. Locked email stays masked and an active outreach restriction remains visible.
- Reading a saved handoff leaves its ID, recipient, delivery attempts and HubSpot status intact. Failed delivery remains visible as a status. Transport diagnostics and delivery receipts are outside the AE view.

For hosted verification, compare the GitHub commit with the `X-CRM-Revision` header on a successful `GET /healthz`. The header accepts a full Render Git SHA. A signed-in recipient opening the existing row is a separate check.

On December 7, 2026, the regression on `335d852` reproduced the missing row for pending, delivering and failed notifications. A signed-in Edge test also reproduced the empty recipient list. The corrected build passed 35 SQLite/core handoff, role and dependency checks, 22 disposable PostgreSQL checks and the signed-in Edge case with email disabled. A different AE using the same display name was denied by user ID. Refreshing preserved the original handoff and its pending mail status. The PostgreSQL run left zero temporary schemas. Five worker and readiness checks also passed.

- R2-10.1. Open Mark Positive from an owned account with the keyboard, dismiss with Escape, and confirm focus returns to the trigger. Open it from the individual contact to confirm the intended contact is selected. Check the three allowed positive types, AE choices, 30-character context minimum and conditional meeting date-time. Show the submitting user's timezone at the meeting field because the browser's local date-time input carries no timezone. At 320, 640, 768 and 1440 CSS pixels the dialog fields and save button must remain readable and reachable.
- R2-10.3. Save one booked meeting from the SDR browser with a test email transport. Refresh the contact and account to verify both display Positive.
- The signed-in screen check at the baseline found that the form touched the modal edge on phone and desktop, clipping the keyboard focus outline. Require enough room at each edge for the full focus indicator.
- Following Mark Positive from a contact selects that contact and leaves keyboard focus on the Outcome control inside the dialog after navigation completes.
- R2-10.5 and R2-10.6. Refresh distinct Admin and Manager sessions, follow their in-app notification, and verify the saved row and both delivery statuses. On a narrow screen the status columns must be reachable by scrolling the table. The receiving AE can view their handoff from Handoffs. SDR and AE headers do not carry the staff notification.

The signed-in Edge run of `tests/browser/check_r210.py` passed both scenarios on disposable SQLite after the UI corrections. The original form omitted the timezone, clipped focus indicators at all four widths, and lost keyboard focus on entry from a contact. The final run confirmed both entry paths, conditional meeting input, context validation, the saved Positive transitions after refresh, one simulated email and the correct notification and list views for all four roles. The run writes its modal and status table screenshots to `instance/r210-visual/`.

## Acceptance evidence

| ID | Implementation | Repeatable check |
| --- | --- | --- |
| .1 | The account and contact entry points submit to `sales_extensions.create_handoff`. The core validates membership, receiving AE, type, context, next step and booking time. | `tests/browser/check_r210.py`, `tests/test_r210_mark_positive.py` and `tests/test_r210_submission.py` exercise the dialog, cancellation, invalid submissions and time handling. |
| .2 | `SqlHandoffStore.add_handoff` stores the SDR in `requested_by`, the positive type in `outcome`, and the note in `context`. It saves the account, person, AE, creation time, meeting time when applicable and a separate pending HubSpot status. | The submission suite verifies persisted fields, one handoff on replay and complete rollback after failure. The upgrade test in `test_r210_mark_positive.py` verifies preservation and repeat execution. |
| .3 | The shared handoff workflow updates the contact and account in the same transaction and advances revisions when their status changes. | The submission suite exercises stale tabs and protected stages. The signed-in browser check reloads the saved contact and account. |
| .4 | The web route submits the saved handoff immediately after commit. The SMTP adapter uses the selected AE and all active managers. A worker can recover pending delivery. | `tests/test_r210_delivery.py` and `tests/test_r210_mark_positive.py` cover recipient rejection, retries, privacy and the ten-activity limit. `python -B tests/verify_r210_smtp.py` measures actual delivery to a disposable STARTTLS inbox. |
| .5 | The staff header links the pending HubSpot count to Handoffs. | The browser check signs in independently as Manager, Admin, SDR and AE and checks who sees the notification. |
| .6 | The staff Handoffs table presents local delivery and HubSpot status in separate columns. | The browser check follows the notification to the saved handoff and reads both statuses. The soft-delete regression checks account links, the staff list, detail access and retained history. |

## December 2, 2026 verification

All six R2-10 criteria passed in the isolated environment. The final SQLite/core runs passed 38 handoff and dependency tests, 19 worker and credit regressions, and 8 route-permission checks. The first combined run exposed an older Do Not Contact fixture that submitted a stale revision. Updating that fixture to submit the current signed-in form preserved the protection, and all 38 checks passed on the rerun.

Disposable PostgreSQL 17.12 passed 28 checks with zero skips and zero temporary schemas left over. These exercised the existing upgrade, retries, concurrent submissions, rollback and the R2-02/R2-03 dependencies. This increment adds no new schema migration.

The two signed-in Edge scenarios passed, covering SDR, Manager, Admin and AE at widths from 320 to 1440 CSS pixels. The separate STARTTLS test inbox captured one message for the selected AE and manager 3.998 seconds after submission began. Release 2b's one-minute demo gate passed on loopback. Verification on Render and delivery through a hosted test inbox are pending.

## Demo on an isolated CRM connected to a test inbox

1. Sign in as the SDR. Open an assigned test account and an eligible P1 or P2 contact. Click **Mark Positive**.
2. Choose **Meeting booked** and a receiving AE. Enter the meeting in the timezone shown, add at least 30 characters describing the conversation, fill in **Promised next step**, and click **Queue AE handoff** once.
3. Refresh the contact and company pages. Both should show **Positive**. Open the test inbox and check the recipients, meeting time, context, and recent activity.
4. Sign in separately as Manager and Admin. Open **Positive handoffs awaiting HubSpot**. Find the fixture account in **AE handoffs**. Successful test email delivery shows **Delivered** under **Local delivery** and **Pending** under **HubSpot status**.
5. Sign in as the selected AE and open **Handoffs**. Open the existing item and read the SDR's promised next step. With email disabled, **Local delivery** shows **Pending delivery**. Refresh the page to confirm the handoff is still visible.
