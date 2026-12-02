# R2-09 daily unlock quota technical specification

| Criterion | Observable pass and failure conditions |
| --- | --- |
| R2-09.1 | A new user row defaults to 25. Initialize an old schema containing nondefault values, including zero, and preserve those amounts under `daily_unlock_quota`. Repeat initialization. Admin opens Team and changes an SDR's quota, which persists after a reload. An SDR, Manager or AE cannot do so even with a valid CSRF token. |
| R2-09.2 | When posted and reserved ledger capacity reaches the SDR cap, both eligible search and unlock requests return 409 with remaining capacity and a dated 00:00 reset in the SDR's timezone. One minute before and at local midnight produce different usage buckets. Maintain existing job reconciliation, qualification and suppression protections. |
| R2-09.3 | The SDR's signed-in header shows remaining daily quota and the next local reset. Lifetime confirmed Apollo spend remains separately labelled. Staff and AE headers do not show a personal quota. |
| R2-09.4 | Managers and Admins can request eligible enrichment with personal stored quota zero. Existing permission and qualification tests still pass. |

The database migration renames the existing exact-value quota column, with the original default and constraint. Existing pilot allocations remain unchanged. The Team form uses the existing Admin-only Operations action with a fixed Team return destination. The quota read and denial use the same core calculation. The calculator returns a nonnegative Decimal remaining amount based on the saved credit ledger and queued reservations for the actor's local date. User-facing reset text carries the concrete local date, midnight, and timezone.

Roll out the schema rename only after verifying the candidate on disposable SQLite and PostgreSQL and rehearsing the migration on a designated Neon branch. Rolling back to a build that expects the old internal column requires restoring that column name. The release itself does not authorize production changes.
