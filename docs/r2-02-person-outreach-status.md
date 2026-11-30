# R2-02 Person outreach status

The acceptance source is `docs/stories/02_R2a_sdr_core.md` (R2-02). R2-01 governs contact visibility and authorization. R1-01 governs suppression. Validate with disposable SQLite and PostgreSQL data before a separate Neon rehearsal. Use offline provider doubles.

| Check | Observable acceptance |
|---|---|
| R2-02.1 | `people.outreach_status` stores `not_contacted`, `in_sequence`, `replied`, `connected`, `positive`, `not_interested`, `wrong_person`, `bounced`, `opted_out`, or `handed_off`. New contacts start `not_contacted`. Both engines reject unsupported stored values. An eligible newly enrolled contact moves to `in_sequence`. Contact edits, activity, sequence events and handoffs use the shared status model. Repeating enrollment or a signed event does not create duplicate work. |
| R2-02.2 | A bounce or opt-out sets `do_not_contact`, and both campaign enrollment and email unlock refuse the blocked contact. Later outreach events do not clear the block or downgrade an opted-out contact to bounced. Existing company and exact-email suppression continue to apply. |
| R2-02.3 | An explicit opt-out with a known email creates an active email rule in the existing R1-01 list. Preserve the original rule and provenance when an active rule already exists. An opt-out without an email still blocks the contact. |
| R2-02.4 | Contact ID, Apollo unlock and verification, suppression, source links, account ownership, and recorded history survive upgrade and repeat startup. Saving an outreach state does not change unlock or verification, and an Apollo unlock leaves outreach state intact. |
| R2-02.5 | People displays the outreach badge and offers an Outreach status dropdown that composes with search, sort, pagination and Show suppressed. Contact detail shows the same outreach state. Existing access checks and suppression rules still control visibility and contact details. |

## Migration and workflow decisions

- Make `outreach_status` canonical using an additive schema change. Keep the legacy `status` column and mirror supported status changes in the same SQL write for existing readers and snapshots. Use the updated application and worker together for a rollout. A version that predates R2-02 writes the legacy field alone.
- Backfill known legacy statuses once. For an unblocked person with a recorded legacy `not_contacted` state and an active campaign membership, infer `in_sequence` from that membership. Preserve later states. A generic old `do_not_contact` status carries forward its block without claiming an explicit opt-out. If its earlier outreach state is unknown, use the default and preserve its activity and audit history. Apply the same default to unrecognized legacy values while keeping existing restrictions. Proven bounced and opted-out states keep or gain `do_not_contact`.
- Keep the existing manual **Do not contact** operation. It blocks future work and retains the current outreach badge. Manual **Opted out** records an explicit opt-out. **In sequence** and **Handed off** reflect the campaign and handoff workflows. Enrollment leaves advanced statuses intact.
- Routine activity and sequence replies keep a saved **Positive** or **Handed off** status. Explicit bounce and opt-out events still block contact. A late bounce preserves a recorded opt-out.
- Show a separate restriction indicator when opening suppressed contacts through the existing authorized visibility control. Keep contact channels protected.

## Verification on 30 November 2026

- The old release failed the new migration, status-transition, manual opt-out and People-filter checks before implementation.
- The integrated SQLite suite passed all 60 tests, including new status checks, permissions, existing suppression, saved-source transfer, campaigns, handoffs and Apollo with a provider double. The separate migration, R1-01 and source-import regression run passed 29 SQLite checks.
- A fresh loopback PostgreSQL 17.12 instance passed all five selected PostgreSQL checks. They covered the schema, backfill, rollback, blocked unlocks and an unlock that preserved prior outreach status. Five campaign and handoff checks passed in the same run on SQLite.
- Starting the new app twice against a synthetic database created by release `8c42d8e` preserved contact IDs, unlock flags, campaign membership, activity and follow-up links. Both starts passed SQLite integrity and foreign-key checks.
- The designated Neon branch rehearsed release `2a4c9b3`. Both normal startups passed. The first preserved existing records and verified contact states. The second made zero changes to the checked schema and records.
- All five PostgreSQL checks passed on Neon in 192.889 seconds, including rollback and the Apollo checks with offline provider doubles. The final record preservation and temporary-schema cleanup checks passed.
