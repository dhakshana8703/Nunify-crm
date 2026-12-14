"""Pull deal outcomes and determine when a lost account can return to sales."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import ContextManager, Protocol
from uuid import uuid4

from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_core.hubspot_sync import (
    NIGHTLY_SCHEDULE, SYNC_LEASE, matches_sync_portal, next_sync_attempt, nightly_sync_due,
)
from source_schedule import next_calendar_run


@dataclass(frozen=True)
class DealOutcome:
    deal_stage: str
    amount: str | None
    currency: str | None
    close_date: date | None
    outcome: str


class DealOutcomeProvider(Protocol):
    def fetch_deals(self, key: str, portal: str, deal_ids: list[str]) -> dict[str, DealOutcome]: ...


class DealOutcomeStore(Protocol):
    def atomic(self) -> ContextManager: ...
    def connected(self) -> bool: ...
    def portal_id(self) -> str: ...
    def credentials(self) -> str: ...
    def sync_state(self) -> dict: ...
    def claim_sync(self, token: str, at: datetime, lease_until: datetime) -> dict | None: ...
    def owns_sync(self, token: str, at: datetime) -> bool: ...
    def linked_handoffs(self, portal: str) -> list[dict]: ...
    def save_outcome(self, handoff_id: int, portal: str, deal_id: str, result: DealOutcome, at: datetime) -> bool: ...
    def account_state(self, account_id: int) -> dict | None: ...
    def apply_account_stage(self, account: dict, stage: str, at: datetime, *, release: bool) -> bool: ...
    def finish_sync(self, token: str, at: datetime, *, updated: int, recycled: int,
                    missing: int, next_run_at: datetime): ...
    def fail_sync(self, token: str, at: datetime, message: str, *, attempts: int, next_run_at: datetime): ...


def _account_outcome(account, results, today):
    known = [(link, result) for link, result in results if result is not None]
    if any(result.outcome == "won" for _, result in known):
        return "won", False
    if len(known) != len(results):
        return account["stage"], False
    stage = account["stage"]
    if any(result.outcome == "open" for _, result in known):
        reopened = any(result.outcome == "open" and link.get("previous_outcome") in {"won", "lost"}
                       for link, result in known)
        if stage in {"won", "lost"} or (reopened and stage != "disqualified"):
            return "handed_off", False
        return stage, False
    if account.get("latest_delivery_status") in {"pending", "failed"}:
        return stage, False
    if stage != "lost" and all(link.get("previous_outcome") == "lost" for link, _ in known):
        return stage, False
    close_dates = [result.close_date for _, result in known]
    release = (not account["suppressed"] and all(close_dates)
               and today - max(close_dates) >= timedelta(days=90))
    return ("nurture", True) if release else ("lost", False)


def _save_results(store, portal, original, deals, at):
    updated = recycled = missing = 0
    accounts = defaultdict(list)
    for link in store.linked_handoffs(portal):
        deal_id = link["deal_id"]
        identity = (link["account_id"], deal_id)
        result = deals.get(deal_id) if original.get(link["id"]) == identity else None
        if result is not None and store.save_outcome(link["id"], portal, deal_id, result, at):
            updated += 1
        else:
            result = None
            missing += 1
        accounts[link["account_id"]].append((link, result))

    today = at.astimezone(timezone.utc).date()
    for account_id, results in accounts.items():
        account = store.account_state(account_id)
        if account is None:
            continue
        stage, release = _account_outcome(account, results, today)
        if stage != account["stage"] or release:
            changed = store.apply_account_stage(account, stage, at, release=release)
            recycled += int(changed and release)
            if release and not changed and account["stage"] != "lost":
                store.apply_account_stage(account, "lost", at, release=False)
    return dict(updated=updated, recycled=recycled, missing=missing)


def run_scheduled_hubspot_outcomes(store: DealOutcomeStore, provider: DealOutcomeProvider,
                                  expected_portal, *, clock=None):
    clock = clock or (lambda: datetime.now(timezone.utc))
    portal = str(expected_portal or "").strip()
    at = clock()
    if not matches_sync_portal(portal, store.portal_id()) or not store.connected():
        return None

    token = uuid4().hex
    with store.atomic():
        if not nightly_sync_due(store.sync_state(), at):
            return None
        claimed = store.claim_sync(token, at, at + SYNC_LEASE)
        if claimed is None:
            return {"status": "busy"}
        links = store.linked_handoffs(portal)

    original = {link["id"]: (link["account_id"], link["deal_id"]) for link in links}
    identifiers = sorted({link["deal_id"] for link in links if link["deal_id"] is not None})
    failure = None
    try:
        deals = provider.fetch_deals(store.credentials(), portal, identifiers) if identifiers else {}
    except SafeHubSpotFailure as error:
        failure = error
    except Exception:
        failure = SafeHubSpotFailure("unavailable")

    with store.atomic():
        at = clock()
        if not store.owns_sync(token, at):
            return {"status": "busy"}
        if not matches_sync_portal(portal, store.portal_id()) or not store.connected():
            failure = SafeHubSpotFailure("identity")
        if failure is not None:
            attempts, next_run_at = next_sync_attempt(claimed, at)
            store.fail_sync(token, at, str(failure), attempts=attempts, next_run_at=next_run_at)
            return {"status": "failed", "error": str(failure)}
        counts = _save_results(store, portal, original, deals, at)
        store.finish_sync(token, at, **counts, next_run_at=next_calendar_run(NIGHTLY_SCHEDULE, at))
    return {"status": "ok", **counts}
