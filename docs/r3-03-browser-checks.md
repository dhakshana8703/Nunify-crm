# R3-03 signed-in acceptance scenarios

The [R3-03 story](stories/05_R3_hubspot_handoff.md) specifies the receiving AE decision, Manager overrides and audit history. The following scenarios exercise the hosted application forms on an isolated CRM, with synthetic accounts and an offline HubSpot adapter.

1. An Admin saves the default AE on the HubSpot settings page. A refresh shows the selection. A Manager, SDR and AE cannot change it.
2. An SDR can submit Mark Positive with the receiving AE left at automatic. An account without a regional match uses the configured default. A malformed identifier or missing eligible route produces an actionable error and saves no handoff.
3. A Manager opens a handoff whose initial push failed before a deal existed. Changing the receiving AE immediately transfers CRM visibility. An Admin retries the same handoff and its new deal uses the new AE's mapped HubSpot owner.
4. A Manager changes the receiving AE again after a successful push. The deal keeps its ID, its HubSpot owner changes and the updated CRM recipient survives refresh. Neither the SDR nor an AE sees a reroute control. Direct unauthorized submissions must also fail.
5. An Admin opens the audit log and finds the routing decision and Manager override. All provider and mail activity in this test stays offline.
