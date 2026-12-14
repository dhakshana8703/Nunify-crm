"""Inbound HubSpot customer and open-deal suppression synchronization core."""

from datetime import datetime, timedelta, timezone
from typing import ContextManager, Iterable, Protocol
from uuid import uuid4

from crm_core.hubspot import require_admin
from crm_core.hubspot_delivery import SafeHubSpotFailure
from organization_identity import normalize_dns_hostname, root_domain
from source_schedule import next_calendar_run

NIGHTLY_SCHEDULE = {"cadence": "daily", "timezone": "UTC", "local_time": "02:00", "schedule_day": None}
RETRY_DELAYS = (60, 300)
SYNC_LEASE = timedelta(minutes=3)


class HubSpotInboundGateway(Protocol):
    def customer_domains(self) -> Iterable[str]: ...
    def open_deal_domains(self) -> Iterable[str]: ...


class HubSpotInboundProvider(Protocol):
    def session(self, key: str, expected_account_id: str) -> ContextManager[HubSpotInboundGateway]: ...


class SuppressionSyncStore(Protocol):
    def atomic(self): ...
    def connected(self) -> bool: ...
    def portal_id(self) -> str: ...
    def credentials(self) -> str: ...
    def sync_state(self) -> dict: ...
    def claim_sync(self, token: str, at: datetime, lease_until: datetime) -> dict | None: ...
    def finish_sync(self, token: str, at: datetime, *, added: int, updated: int, removed: int,
                    next_run_at: datetime) -> None: ...
    def fail_sync(self, token: str, at: datetime, message: str, *, attempts: int, next_run_at: datetime) -> None: ...
    def active_hubspot_rules(self) -> list[dict]: ...
    def existing_non_hubspot_domains(self) -> set[str]: ...
    def upsert_hubspot_rule(self, domain: str, reason: str, at: datetime) -> str: ...
    def remove_hubspot_rule(self, rule_id: int, at: datetime) -> bool: ...
    def refresh_suppressed_accounts(self) -> None: ...
    def audit(self, actor_id: int, account_id: int | None, action: str, details: dict, at: datetime) -> None: ...


def _normalized_domains(raw_domains):
    domains = set()
    for raw in raw_domains or ():
        if not isinstance(raw, str):
            continue
        host = normalize_dns_hostname(raw)
        if not host:
            continue
        domain = root_domain(host)
        if domain:
            domains.add(domain)
    return domains


def matches_sync_portal(expected_portal, configured_portal):
    portal = str(expected_portal or "").strip()
    return bool(portal and portal.isascii() and portal.isdecimal() and str(configured_portal or "") == portal)


def sync_hubspot_suppression(store: SuppressionSyncStore, provider: HubSpotInboundProvider, expected_portal,
                             *, actor=None, clock=None):
    if actor is not None:
        require_admin(actor)
    clock = clock or (lambda: datetime.now(timezone.utc))
    at = clock()
    expected = str(expected_portal or "").strip()
    if not expected or not expected.isascii() or not expected.isdecimal():
        if actor is not None:
            raise SafeHubSpotFailure("configuration")
        return None
    if not store.connected() or str(store.portal_id() or "") != expected:
        if actor is not None:
            raise SafeHubSpotFailure("configuration" if not store.connected() else "identity")
        return None

    token = uuid4().hex
    with store.atomic():
        claimed = store.claim_sync(token, at, at + SYNC_LEASE)
    if claimed is None:
        return {"status": "busy"}

    try:
        with provider.session(store.credentials(), expected) as gateway:
            customers = _normalized_domains(gateway.customer_domains())
            open_deals = _normalized_domains(gateway.open_deal_domains())
    except SafeHubSpotFailure as error:
        return _record_failure(store, claimed, token, str(error), clock())
    except Exception:
        return _record_failure(store, claimed, token, str(SafeHubSpotFailure("unavailable")), clock())

    desired = {domain: "open_deal" for domain in open_deals}
    for domain in customers:
        desired[domain] = "customer"

    finish_at = clock()
    next_run = next_calendar_run(NIGHTLY_SCHEDULE, finish_at)
    with store.atomic():
        protected = store.existing_non_hubspot_domains()
        existing = store.active_hubspot_rules()
        added = updated = removed = 0
        for domain, reason in sorted(desired.items()):
            if domain in protected:
                continue
            outcome = store.upsert_hubspot_rule(domain, reason, finish_at)
            if outcome == "added":
                added += 1
            elif outcome == "updated":
                updated += 1
        for rule in existing:
            if rule["value"] not in desired:
                if store.remove_hubspot_rule(rule["id"], finish_at):
                    removed += 1
        if added or updated or removed:
            store.refresh_suppressed_accounts()
        store.finish_sync(token, finish_at, added=added, updated=updated, removed=removed, next_run_at=next_run)
        if actor is not None:
            store.audit(actor["id"], None, "hubspot_suppression_synced", {
                "added": added, "updated": updated, "removed": removed,
                "matched": len(desired),
            }, finish_at)
    return {"status": "ok", "added": added, "updated": updated, "removed": removed}


def _record_failure(store, claimed, token, message, at):
    attempts, next_run = next_sync_attempt(claimed, at)
    with store.atomic():
        store.fail_sync(token, at, message[:500], attempts=attempts, next_run_at=next_run)
    return {"status": "failed", "error": message}


def next_sync_attempt(state, at):
    attempts = int(state.get("attempts") or 0) + 1
    if attempts <= len(RETRY_DELAYS):
        return attempts, at + timedelta(seconds=RETRY_DELAYS[attempts - 1])
    return 0, next_calendar_run(NIGHTLY_SCHEDULE, at)


def nightly_sync_due(state, at):
    next_run_at = state.get("next_run_at")
    if next_run_at:
        return at >= datetime.fromisoformat(next_run_at)
    window_start = at.astimezone(timezone.utc).replace(hour=2, minute=0, second=0, microsecond=0)
    return at >= window_start


def run_scheduled_hubspot_sync(store: SuppressionSyncStore, provider: HubSpotInboundProvider, expected_portal, *, clock=None):
    clock = clock or (lambda: datetime.now(timezone.utc))
    if (not matches_sync_portal(expected_portal, store.portal_id()) or not store.connected()
            or not nightly_sync_due(store.sync_state(), clock())):
        return None
    return sync_hubspot_suppression(store, provider, expected_portal, clock=clock)
