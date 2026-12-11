"""Admin setup for the HubSpot developer test account, independent of transport and storage."""

from string import Formatter
from typing import Protocol


DEFAULT_DEAL_TEMPLATE = "{account} - Outbound - {type}"


class HubSpotCatalog(Protocol):
    def catalog(self, key, expected_account_id): ...

    def ensure_properties(self, key, expected_account_id): ...


class HubSpotStore(Protocol):
    def public_state(self): ...

    def require_vault(self): ...

    def stored_key(self): ...

    def save_connection(self, revision, key, catalog, actor_id, at): ...

    def save_settings(self, revision, pipeline_id, stage_id, deal_template, mappings, actor_id, at): ...

    def save_default_ae(self, revision, ae_id, actor_id, at): ...

    def record_properties(self, revision, result, actor_id, at): ...


def require_admin(actor):
    if not actor or actor["role"] != "admin" or not actor.get("active", True):
        raise PermissionError("Only an active Admin can manage HubSpot settings.")


def valid_template(value):
    value = value.strip()
    if not value or len(value) > 255 or not value.isprintable():
        raise ValueError("Enter a single-line deal name template of up to 255 characters.")
    try:
        parts = list(Formatter().parse(value))
    except ValueError:
        raise ValueError("Check the braces in the deal name template.") from None
    for _, name, spec, conversion in parts:
        if name is not None and (name not in {"account", "type"} or spec or conversion):
            raise ValueError("Use {account} and {type} for deal name fields.")
    return value


def current_mappings(state):
    return {ae["id"]: (ae["owner_id"], ae["region"]) for ae in state["aes"] if ae["owner_id"]}


class HubSpotSettings:
    def __init__(self, store: HubSpotStore, provider: HubSpotCatalog, expected_account_id):
        self.store = store
        self.provider = provider
        self.expected_account_id = str(expected_account_id or "").strip()

    def state(self, actor):
        require_admin(actor)
        return self.store.public_state()

    def _current(self, actor, revision, *, require_connection=True):
        state = self.state(actor)
        if revision != state["revision"]:
            raise ValueError("HubSpot settings changed. Reload the page and try again.")
        expected = self.expected_account_id
        if not expected.isascii() or not expected.isdecimal() or int(expected) <= 0:
            raise ValueError("Set CRM_HUBSPOT_TEST_ACCOUNT_ID to the developer test account ID.")
        if state["connected"] and str(state["account_id"]) != expected:
            raise ValueError("The saved connection belongs to a different account. Check the server configuration.")
        if require_connection and not state["connected"]:
            raise ValueError("Test the HubSpot connection first.")
        return state

    def connect(self, actor, revision, key, at):
        self._current(actor, revision, require_connection=False)
        self.store.require_vault()
        if not key:
            key = self.store.stored_key()
        if not key or not key.isascii() or len(key) > 8192 or any(c.isspace() or not c.isprintable() for c in key):
            raise ValueError("Enter a valid HubSpot Service Key.")
        catalog = self.provider.catalog(key, self.expected_account_id)
        if str(catalog["account_id"]) != self.expected_account_id:
            raise ValueError("HubSpot returned a different account. Check the test account and key.")
        self.store.save_connection(revision, key, catalog, actor["id"], at)

    def settings(self, actor, revision, pipeline_id, stage_id, deal_template, at):
        state = self._current(actor, revision)
        pipeline = next((p for p in state["pipelines"] if p["id"] == pipeline_id), None)
        if not pipeline or not any(stage["id"] == stage_id for stage in pipeline["stages"]):
            raise ValueError("Choose a listed pipeline and one of its stages.")
        self.store.save_settings(revision, pipeline_id, stage_id, valid_template(deal_template),
                                 current_mappings(state), actor["id"], at)

    def mapping(self, actor, revision, user_id, owner_id, region, at):
        state = self._current(actor, revision)
        if not any(ae["id"] == user_id for ae in state["aes"]):
            raise ValueError("Choose an active CRM account executive.")
        mappings = current_mappings(state)
        region = region.strip()
        if not owner_id and not region:
            mappings.pop(user_id, None)
        else:
            if not any(owner["id"] == owner_id for owner in state["owners"]):
                raise ValueError("Choose an active HubSpot owner.")
            if not region or len(region) > 100 or not region.isprintable():
                raise ValueError("Enter a region of up to 100 characters.")
            mappings[user_id] = (owner_id, region)
        self.store.save_settings(revision, state["pipeline_id"], state["stage_id"], state["deal_template"],
                                 mappings, actor["id"], at)

    def default_ae(self, actor, revision, ae_id, at):
        state = self._current(actor, revision)
        if ae_id is not None and ae_id not in current_mappings(state):
            raise ValueError("Choose an active AE with a HubSpot owner mapping.")
        self.store.save_default_ae(revision, ae_id, actor["id"], at)

    def properties(self, actor, revision, at):
        self._current(actor, revision)
        key = self.store.stored_key()
        result = self.provider.ensure_properties(key, self.expected_account_id)
        self.store.record_properties(revision, result, actor["id"], at)
        return result
