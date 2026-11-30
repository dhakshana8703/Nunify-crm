# R2-03 Activity log

Goutham's acceptance source is `docs/stories/02_R2a_sdr_core.md`, R2-03. R2-02 supplies the contact outreach status. R2-04 owns the wider task lifecycle. This story creates the linked follow-up when an SDR logs an activity with a date.

| Check | Observable acceptance |
|---|---|
| R2-03.1 | Activity history retains its activity, person, company and actor IDs, channel, direction, outcome, note and occurrence time. Each row records `manual` or `webhook` in `activities.source`. Signed sequencer events write `webhook`; user submissions write `manual`. Upgrade classifies existing sequencer activities using the durable `sequence_events.activity_id` link. Existing records and links survive, invalid source values are rejected, and a repeat startup makes no further changes. |
| R2-03.2 | The server and form support the six requested call outcomes, three email outcomes and four LinkedIn outcomes. The server rejects a mismatched channel and outcome. Existing meeting, note and other supported outcomes remain available. |
| R2-03.3 | An authorized user can open the same **Log activity** dialog from an assigned company, a contact, and an actionable Today row. Contact context is preselected when available and scoped to the company. Type and outcome are required. Note and follow-up date are optional. Peer, read-only and out-of-scope users cannot open or submit the form, and suppressed contacts and expired coverage retain their existing protections. The entry point works as a standalone form when the dialog cannot open. |
| R2-03.4 | The available outcomes are visibly selectable buttons with native keyboard selection. An SDR can open, choose **No answer**, save, or dismiss with the keyboard. The active engineering brief removes the original ten-second threshold. |
| R2-03.5 | Saving reply, connected, bounced and not interested applies the corresponding outreach status and preserves R2-02 restrictions. A recorded booked meeting prompts **Mark Positive**. The action opens the existing positive handoff flow with the known contact and booked-meeting outcome selected when eligible. Logging the meeting alone does not advance it to Positive. Existing qualification, coverage and handoff validation still apply. |
| R2-03.6 | Providing a valid next-action date creates one task linked to the new activity, assigned to the permanent account owner. The activity and task commit together, a replay adds no duplicate, and an invalid date or blocked follow-up produces no partial write. |
| R2-03.7 | The first outbound activity moves an eligible account to Working. A reply or connected call moves it to Engaged. Later or restricted states retain the existing transition rules. |

## Implementation decisions

- Keep the existing persisted column names `actor_id`, `channel` and `note`. They hold the story's user, type and body. Keep `internal` for notes and conversation bookkeeping so they do not count as inbound or outbound touches.
- Use a checked, additive provenance column. Historical callbacks are identified by the stored sequencer activity link. The manual form never accepts a source value from a client. A signed webhook owns its own source value. The store adapters own SQL and the shared activity core still controls validation, restrictions, follow-up and status transitions.
- Reuse the same form and POST command from all three entry points. Flask, templates and browser code own the dialog, keyboard behavior and navigation. An already existing booked meeting can also show the action in its timeline when eligible.
- Exercise existing contact status, campaign, coverage, role checks, and repeated saves against disposable fixtures. Rehearse the schema upgrade on isolated PostgreSQL and on a designated Neon branch before any authorized live rollout.

## Verification on 30 November 2026

| Check | Result and evidence |
|---|---|
| R2-03.1 | Pass on disposable SQLite and PostgreSQL. `test_r203_migration` verifies both write paths, source validation, historical links, rollback and repeat startup. An additional PostgreSQL upgrade started with published release `d144bba`, logged a manual activity with a task and a signed sequencer event, then verified migration rollback, successful retry and preservation. |
| R2-03.2 | Pass. `test_r203_activity_dialog` checks all 13 required radio options and saves each through the SDR form. Invalid channel and outcome combinations are rejected. |
| R2-03.3 | Pass. Flask tests exercised all three screens, the standalone form, scoped contact selection and user permissions. Desktop Edge opened the shared dialog on Account, Contact and Today and preselected the contact on the contact page. |
| R2-03.4 | Pass. Desktop Edge verified keyboard opening, first-outcome focus, arrow-key selection, Escape with focus restored, and saving by keyboard. The numeric target is superseded by the active brief. |
| R2-03.5 | Pass. Verified the automatic status transitions and existing stop rules. `test_sales_extensions` verifies the booked-meeting prompt, selected contact and outcome, and explicit Positive transition on valid handoff submission. |
| R2-03.6 | Pass. `test_workflow` verifies a dated follow-up and duplicate replay. Dialog tests reject a past date without saving an extra activity or task. The browser check logged one no-answer call and found its follow-up under Tomorrow. |
| R2-03.7 | Pass. The prior signed-in form audit and activity tests verify Working on an outbound action, Engaged on the first reply or connected call, and protection for later outreach states. |

The integrated local suite passed 66 tests with no skips. The final dialog suite passed all four tests. Five focused tests passed on disposable PostgreSQL 17.12, with the exact published-schema upgrade verified separately.

The designated Neon rehearsal passed on release `3dff95a`. Startup preserved the existing CRM records, and repeat startup made zero changes. All five PostgreSQL tests passed in 118.561 seconds, including the simulated signed webhook path and rollback. Temporary fixture schemas were removed.

The R2-03 release was published to `crm-pilot` at `2f51eab`. Render returned HTTP 200 and ready, served the matching R2-03 JavaScript, and routed an anonymous activity form request to sign-in. The production checks used public reads.

## Contact-page form refinement

This is a UX refinement to R2-03.3. The contact page and its standalone activity form show the current contact as text. They submit to the activity route for that company and contact. The company page and Today keep their existing selector, including preselection from a linked task.

- The contact-specific form saves the activity and any follow-up against the contact in its URL. A submitted contact field is rejected on that route.
- The server checks write access to the company at save time and validates that the contact is active and belongs to it. A cross-company contact, an unauthorized SDR, or an expired coverage grant cannot create an activity or follow-up. These checks apply even when submitting directly to a route.
- The two form entry points share activity validation, status and stage transitions, suppression, and replay protection. Use a disposable fixture to verify the rendered form, valid save and replay, and rejected requests with zero side effects.

The existing released dialog passed its original four tests. Before the refinement, the four new or updated dialog tests for the fixed contact flow failed as expected. The route inventory also flagged the two absent routes. With the refinement, all seven dialog and seven permission tests passed, as did 20 workflow, activity, contact and handoff tests. A separate repeat verified that a contact set to Do Not Contact after the form opens blocks saving an outbound activity and follow-up.

Desktop Edge verified the company selector, the contact dialog and standalone form, and a saved follow-up whose Today dialog still preselects the contact. Disposable PostgreSQL 17.12 verified an authorized save plus replay produced one activity and task, and rejected peer, cross-company and submitted-ID mismatches without writes. Render rollout is pending.
