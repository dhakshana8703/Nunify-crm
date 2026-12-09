# R2-01 Roles and server-side permissions

Product references are `docs/stories/02_R2a_sdr_core.md` and `docs/architecture.md` §5.2. Keep the existing architecture and database IDs. Run new tests against a disposable baseline before changing behavior. PostgreSQL rehearsal on the designated Neon branch and production rollout are separate.

| Check | Observable acceptance |
|---|---|
| R2-01.1 | The database accepts Admin, Manager, SDR and AE, rejects invalid roles, and sign-in loads the persisted active role. |
| R2-01.2 | Every registered route has an explicit access expectation. Browser writes require CSRF, integrations require their own authentication, and role or ownership denials come from the server. Check representative allowed operations, cross-account and cross-role denials, and integrate the verification matrix into regression tests. |
| R2-01.3 | The SDR unassigned pool shows only the sales summary fields from the story, including the saved fit score, and excludes suppressed or deleted accounts. Independently of existing Manager access to the account list, Manager CSV exports only include explicitly assigned team data and produce an audit event. Admin CSV exports are audited. An Admin can soft-delete a company or contact. |
| R2-01.4 | An SDR with a valid login and CSRF token receives 403 for a peer account, CSV export, deletion and configuration edits. Use an existing account and check that denied writes leave rows and audit history intact. |
| R2-01.5 | The Admin Team screen can change a user's role with CSRF. The same user ID, sign-in and recorded work survive the change and a hosted restart. Every new request uses the persisted role. A stale edit or removal of the last active Admin is rejected. Audit successful changes once. |

## Decisions for the current CRM

- Existing time-limited account coverage remains valid SDR scope. It ends with expiry or loss of eligibility.
- Explicit Manager-to-SDR links define Manager CSV export and Apollo credit visibility. The migration does not infer memberships from assignments or job history. An Admin sets the links under Team → Manager teams. Account ownership and the Manager's general ability to view accounts are separate.
- Soft delete applies to the CRM's sales records for companies and individual contacts. Keep account IDs, ownership, linked events and source evidence, contact identities, assignments, activities, tasks, handoffs and credit history. Deleted records leave active sales views and write paths. Keep historical references. Re-import cannot re-create an active account or contact with the same known identity. Audit the actor, record ID and time. Repeating the same request adds no audit row. An old merged account ID cannot delete the survivor.
- App and worker storage adapters apply the schema upgrades. Service use cases own role and archive decisions. The local tests use disposable databases and offline provider doubles.

## Local verification

The baseline exposed the missing Team and delete routes, omitted pool score, missing account export, Manager cross-team credit access, and a CSRF gap for browser PUT, PATCH and DELETE. The updated route tests check each registered method and route, separate integration credentials, valid and invalid role scopes, and HTTP 403 for an SDR's peer account, export, delete and config requests.

`python -B -m unittest discover -s tests -p 'test_r201*.py' -v` passed 29 checks, including 11 on an isolated PostgreSQL 17.12 server. Credit reporting and Team Queue passed 24 more checks on the same two engines. A separate migration run booted the current app twice against a SQLite fixture created with `7f6767a`. Both runs preserved the existing account, contact, owner and follow-up IDs and passed integrity checks.

The final `python -B -m unittest discover -s tests` run passed 301 checks, with 117 skipped and zero failures. The separate focused run above exercised the R2-01 PostgreSQL checks.

## Neon rehearsal

The designated `r2-01` branch passed on 29 November 2026. The normal CRM schema initialization ran twice. Both runs preserved the existing records and relationships checked in the branch, including accounts, ownership, source records, users, contacts and follow-ups. All 13 PostgreSQL permission and credit-reporting tests passed. The final preservation check matched the starting records and confirmed removal of the temporary fixture schemas.

Production deployment is a separate step.

## Archived enrichment jobs

R2-01.3 requires archived contacts and companies to leave active sales workflows. A worker must retire a claimable enrichment job for an archived target before checking provider mode or the daily spend limit. A pass leaves the job blocked, releases its pending quota reservation, adds no ledger charge and makes zero provider calls. An active target subject to the same quota or provider restriction continues to wait. An uncertain paid request stays reserved for reconciliation.

On December 9 the original archived-contact test returned no selected job on SQLite. The offline worker had skipped the row before reaching the archive check. A second regression reproduced the same problem for an archived company with a zero-quota SDR. The SQL adapter now includes the target's archive flag when listing claimable jobs. The worker uses it to run the existing archive/access checks even when an active target would wait. All ten sales visibility checks then passed on SQLite and PostgreSQL 17.12, including the reservation-count and reconciliation assertions.

## Transaction-time role enforcement

R2-01.2 and R2-01.3 require protected writes to use the actor's current active role inside the transaction. Loading a staff or SDR session early in the request does not authorize a later write after a role change. Assignment, local campaign management and enrollment, coverage, enrichment, source administration and review, and qualification and suppression operations now recheck the actor before changing records. The existing account, contact, team, and role scopes still govern the operation. A role-change regression must receive 403 and find the protected records and audit events unchanged.
