# R3-03 initial AE routing

The original R3-03 story makes the SDR's explicit suggestion the first choice. Section 7 of the architecture describes regional round robin and a Manager override. The handoff form's existing receiving AE field supplies the suggestion for this particular handoff. Leaving it blank requests automatic routing.

| Criterion | Observable behaviour |
| --- | --- |
| AC1 - suggestion | A valid active AE chosen in the form receives the handoff, even when another AE covers the account region. Existing local handoffs to an active AE remain available before HubSpot mapping. A submitted invalid or inactive choice is rejected. |
| AC1 - region | With no suggestion, use the saved account region and active AE owner mappings in that region. Compare trimmed region names case-insensitively. Order by stable CRM user ID, take the next ID after the last regional selection, and wrap to the first. Each region rotates independently. Removed or inactive AEs drop out of the rotation. |
| AC1 - fallback | If the account region is missing or has no eligible AE, use the configured active default AE. With no usable default, show an actionable error and leave the handoff uncreated. |
| AC1 - one turn per saved handoff | A replay returns the existing handoff. Explicit suggestions, fallback choices, rejected requests and rolled-back transactions consume zero regional turns. Concurrent regional submissions for different contacts share the existing database writer transaction. |
| AC3 - evidence | The existing handoff-created audit entry records who submitted it, the selected AE, the account, contact, saved region and decision reason. The structured audit view preserves these fields; replay creates no second decision. |

The core owns routing priority and selection. The SQL adapter reads users and mappings and persists one cursor per region in existing workflow settings. Choice, cursor, handoff, delivery enrollment and audit share the handoff transaction. No historical handoff needs an inferred reason or an owner change.
