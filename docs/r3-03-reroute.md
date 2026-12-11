# R3-03 manager rerouting

Goutham’s handoff story, criteria 2 and 3, requires a Manager to change the receiving AE before or after a HubSpot push and log the decision. The architecture permission matrix also grants this action to Admin. R3-02 preserves the owner of an existing open deal during ordinary delivery. An explicit reroute changes the owner of that exact deal.

| Scenario | Observable result |
| --- | --- |
| Manager or Admin selects a different active AE | The handoff and its local notification payload name the new recipient. Record actor, handoff, previous and new AE in the audit log. The old AE loses access to this handoff. |
| No deal exists yet | Persist the receiving AE. A later push applies that AE’s mapped HubSpot owner, including when the delivery discovers an existing open deal. Historical handoffs remain unenrolled. |
| A deal is already recorded, including partial delivery | Require a matching saved developer portal and mapped active AE. Verify the company association, update only the owner on the recorded deal and confirm it by reading the deal. Preserve all other remote records, local mail receipts and prior handoff history. |
| Remote call fails or acknowledgement is lost | Keep the requested local recipient and show an actionable owner-sync error. Retry reads the current owner first so a previously accepted update can be confirmed without another PATCH. The R3-02 delivery status remains independent. |
| A form is stale or the recipient is invalid | Reject before taking action. A repeated successful save is a no-op. A stale form cannot change the AE back after intervening decisions. |
| Two handoffs share a deal | Each handoff retains its own receiving AE and audit history. The deal has one current owner. Serialize explicit changes to the shared deal; prevent uncertain work on one handoff from silently overriding another. |
| A delivery or email send is in flight, or a deal create is unresolved | Defer rerouting until its durable state can be reconciled. Never create a replacement handoff or deal. |
| SDR, AE, inactive staff, archived record or outreach restriction | Reject server-side. No provider call is made. |

