"""Explicit changes to the receiving AE, independent of SQL, Flask and HubSpot HTTP."""
from datetime import timedelta
from typing import Protocol
from uuid import uuid4

from crm_core.handoffs import HandoffConflict, HandoffMissing, HandoffRestricted, InvalidHandoff
from crm_core.hubspot_delivery import SafeHubSpotFailure


class RerouteStore(Protocol):
    def atomic(self): ...
    def staff(self, actor_id): ...
    def record(self, handoff_id): ...
    def target(self, ae_id): ...
    def blocked(self, account_id, person_id): ...
    def busy(self, record, at): ...
    def decide(self, record, actor_id, ae_id, state, at): ...
    def claim(self, handoff_id, token, until): ...
    def settle(self, handoff_id, token, error, at): ...
    def credentials(self): ...


def reroute_handoff(store: RerouteStore, provider, expected_portal, *, handoff_id, actor_id, ae_id,
                    expected_ae_id, expected_version, clock):
    """Commit the explicit recipient and durable sync intent before the external owner update."""
    at = clock()
    with store.atomic():
        if not store.staff(actor_id):
            raise HandoffRestricted()
        row = store.record(handoff_id)
        if row is None or row["archived"]:
            raise HandoffMissing()
        if store.blocked(row["account_id"], row["person_id"]):
            raise HandoffRestricted("Outreach restrictions prevent rerouting this handoff.")
        target = store.target(ae_id)
        if not target:
            raise InvalidHandoff("Select an active receiving AE.")
        if expected_ae_id is None or expected_version is None:
            raise InvalidHandoff("Reload the handoff before changing its AE.")
        same = row["ae_id"] == ae_id
        if same and row["state"] not in ("failed", "syncing"):
            return "unchanged"
        if row["ae_id"] != expected_ae_id or row["version"] != expected_version:
            raise HandoffConflict("The receiving AE changed. Refresh the handoff before rerouting it.")
        if row["unknown_deal"] or store.busy(row, at):
            raise HandoffConflict("Delivery or another owner change needs to finish. Refresh and retry.")
        deal = row["deal_id"]
        if row["final_deal"] and row["final_deal"] != deal:
            raise HandoffConflict("The recorded HubSpot deal IDs differ. Review the handoff.")
        if deal and (not row["company_id"] or not expected_portal or str(expected_portal) != row["portal"]
                     or row["portal"] != row["configured_portal"] or not target["owner_id"]):
            raise InvalidHandoff("Verify the developer account and the receiving AE's HubSpot owner mapping.")
        state = "waiting" if row["enrolled"] else "local"
        if not same:
            store.decide(row, actor_id, ae_id, state, at)
        if not deal:
            return "changed"
        token = uuid4().hex
        store.claim(handoff_id, token, at + timedelta(minutes=3))

    error = None
    try:
        with provider.session(store.credentials(), row["portal"]) as gateway:
            gateway.set_deal_owner(deal, row["company_id"], target["owner_id"])
    except SafeHubSpotFailure as exc:
        error = str(exc)
    except Exception:
        error = str(SafeHubSpotFailure("unknown"))
    with store.atomic():
        store.settle(handoff_id, token, error, clock())
    return "failed" if error else "synced"

