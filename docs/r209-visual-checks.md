# R2-09 screen acceptance

Use a disposable SQLite fixture, a fixed user-local clock and offline enrichment. Verify the original four criteria in [the story](stories/03_R2b_sdr_completion.md#r2-09-daily-unlock-quota) and the observable controls below.

1. Open Team as Admin. Riya's quota input, label and Save quota button must fit within her row at desktop (1440 CSS px), tablet (768), narrow phone (320) and a 1280 px desktop's 200% zoom layout (640 CSS px). Scroll the controls into view. Their text and click targets must be visible. Saving zero then reloading must show zero.
2. Sign in as Riya. Today and My Accounts must show zero remaining and the next local midnight in the shared header. The badge must fit inside the viewport at those widths. Staff and AE pages must omit this personal allowance.
3. Submit the eligible account's search and its locked contact's unlock using their forms. Both must show the 409 message with remaining capacity and a dated reset in the SDR's timezone. The denial must be readable on mobile.

The Team quota editor should use the available row width. Where there is room for both words, the Save quota label must stay on one line. A rendered button split across two lines at 768px while most of its row is empty fails this screen check.

Run `tests/browser/check_r209.py` with the repository and `tests` on `PYTHONPATH`, Playwright's Python test driver available and Microsoft Edge installed. Test screenshots use disposable data and go into the ignored `instance/r209-visual` folder.

## Verification on December 2, 2026

The baseline rendered Save quota over two lines at 768px, failing `test_team_responsive_controls`. The quota input and button occupied 75px each. The corrected Team form spans the row. The input measures 123px and its button 112px across all four tested viewport widths.

The final local Edge run passed both screen tests in 309.507 seconds. Admin saved zero and reloaded Team. Riya's Today and My Accounts showed her updated allowance and local reset. The quota badge measured 466px, 454px, 288px and 466px across the four widths. Both search and unlock returned HTTP 409 with a readable balance and reset. Separate Manager and AE logins omitted the SDR balance. Screenshots include `team-tablet.png`, `today-phone.png`, `my-accounts-desktop.png`, `denial-Queue.png` and `denial-Unlock.png`. The 640px check exercises the reflow width corresponding to desktop zoom. The test runs against a loopback service with disposable SQLite data.
