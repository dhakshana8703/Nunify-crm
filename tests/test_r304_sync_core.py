"""Pure hexagonal core tests for R3-04 HubSpot inbound suppression sync."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import unittest

from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_core.hubspot_sync import sync_hubspot_suppression
from crm_core.suppression_metadata import rule_reason_text


NOW = datetime(2026, 12, 11, 2, 5, tzinfo=timezone.utc)


class FakeInboundGateway:
    def __init__(self, *, customers=(), open_deals=(), fail=None):
        self.customers = list(customers)
        self.open_deals = list(open_deals)
        self.fail = fail

    def customer_domains(self):
        if self.fail == "customers":
            raise SafeHubSpotFailure("unavailable")
        return list(self.customers)

    def open_deal_domains(self):
        if self.fail == "open_deals":
            raise SafeHubSpotFailure("rate_limit")
        return list(self.open_deals)


class FakeInboundProvider:
    def __init__(self, gateway):
        self.gateway = gateway
        self.sessions = []

    @contextmanager
    def session(self, key, expected_account_id):
        self.sessions.append((key, expected_account_id))
        yield self.gateway


class FakeSyncStore:
    def __init__(self, *, connected=True, portal="248280177", rules=None, protected=None, busy=False):
        self.is_connected = connected
        self.portal = portal
        self.rules = dict(rules or {})
        self.next_id = max(self.rules, default=0) + 1
        self.protected = set(protected or ())
        self.busy = busy
        self.refreshed = 0
        self.audits = []
        self.state = {
            "status": "idle", "last_sync_at": None, "last_success_at": None,
            "last_error": None, "added": 0, "updated": 0, "removed": 0,
            "attempts": 0, "next_run_at": None,
        }

    def atomic(self):
        return nullcontext()

    def connected(self):
        return self.is_connected

    def portal_id(self):
        return self.portal

    def credentials(self):
        return "synthetic-key"

    def sync_state(self):
        return dict(self.state)

    def claim_sync(self, token, at, lease_until):
        if self.busy:
            return None
        self.busy = True
        self.state["status"] = "running"
        return dict(self.state)

    def finish_sync(self, token, at, *, added, updated, removed, next_run_at):
        self.busy = False
        self.state.update(
            status="ok", last_sync_at=at.isoformat(), last_success_at=at.isoformat(),
            last_error=None, added=added, updated=updated, removed=removed,
            attempts=0, next_run_at=next_run_at.isoformat(),
        )

    def fail_sync(self, token, at, message, *, attempts, next_run_at):
        self.busy = False
        self.state.update(
            status="failed", last_sync_at=at.isoformat(), last_error=message,
            attempts=attempts, next_run_at=next_run_at.isoformat(),
        )

    def active_hubspot_rules(self):
        return [dict(row, id=rule_id) for rule_id, row in self.rules.items()]

    def upsert_hubspot_rule(self, domain, reason, at):
        for rule_id, row in self.rules.items():
            if row["value"] == domain:
                if row["reason"] == reason:
                    return "unchanged"
                row["reason"] = reason
                return "updated"
        self.rules[self.next_id] = {"value": domain, "reason": reason}
        self.next_id += 1
        return "added"

    def remove_hubspot_rule(self, rule_id, at):
        return self.rules.pop(rule_id, None) is not None

    def refresh_suppressed_accounts(self):
        self.refreshed += 1

    def audit(self, actor_id, account_id, action, details, at):
        self.audits.append((actor_id, account_id, action, details, at))


class HubSpotSyncCoreTest(unittest.TestCase):
    def test_normalizes_domains_prioritizes_customer_and_preserves_manual_rules(self):
        store = FakeSyncStore(protected={"manual-customer.example", "cvent.com"})
        provider = FakeInboundProvider(FakeInboundGateway(
            customers=["WWW.Acme.COM", "manual-customer.example", "invalid", ""],
            open_deals=["events.acme.com", "sub.open-deal.co.uk", "cvent.com"],
        ))
        outcome = sync_hubspot_suppression(store, provider, "248280177", actor={"id": 1, "role": "admin"}, clock=lambda: NOW)
        self.assertEqual(outcome["status"], "ok")
        self.assertEqual(outcome["added"], 4)
        self.assertEqual(
            {row["value"]: row["reason"] for row in store.active_hubspot_rules()},
            {
                "acme.com": "customer", "open-deal.co.uk": "open_deal",
                "manual-customer.example": "customer", "cvent.com": "open_deal",
            },
        )
        self.assertEqual(store.protected, {"manual-customer.example", "cvent.com"})
        self.assertEqual(store.refreshed, 1)
        self.assertEqual(len(store.audits), 1)
        self.assertEqual(store.audits[0][2], "hubspot_suppression_synced")

    def test_removes_expired_hubspot_entries_and_updates_changed_reasons(self):
        store = FakeSyncStore(
            rules={
                1: {"value": "churned.example", "reason": "customer"},
                2: {"value": "won-or-lost.example", "reason": "open_deal"},
                3: {"value": "upgraded.example", "reason": "open_deal"},
            },
            protected={"kept-manual.example"},
        )
        provider = FakeInboundProvider(FakeInboundGateway(
            customers=["upgraded.example"],
            open_deals=["new-deal.example"],
        ))
        outcome = sync_hubspot_suppression(store, provider, "248280177", clock=lambda: NOW)
        self.assertEqual((outcome["added"], outcome["updated"], outcome["removed"]), (1, 1, 2))
        self.assertEqual(
            {row["value"]: row["reason"] for row in store.active_hubspot_rules()},
            {"upgraded.example": "customer", "new-deal.example": "open_deal"},
        )
        self.assertEqual(store.audits, [])

    def test_failed_provider_read_preserves_existing_rules_and_schedules_retry(self):
        store = FakeSyncStore(rules={1: {"value": "keep.example", "reason": "open_deal"}})
        provider = FakeInboundProvider(FakeInboundGateway(customers=["new.example"], fail="open_deals"))
        outcome = sync_hubspot_suppression(store, provider, "248280177", clock=lambda: NOW)
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(store.rules, {1: {"value": "keep.example", "reason": "open_deal"}})
        self.assertEqual(store.refreshed, 0)
        self.assertEqual(store.state["attempts"], 1)
        self.assertEqual(store.state["next_run_at"], (NOW + timedelta(seconds=60)).isoformat())

    def test_banner_text_matches_story_only_for_hubspot_customer_and_open_deal(self):
        self.assertEqual(
            rule_reason_text({"source": "hubspot", "reason": "customer", "reason_note": ""}),
            "Customer / open deal in HubSpot - do not contact",
        )
        self.assertEqual(
            rule_reason_text({"source": "hubspot", "reason": "open_deal", "reason_note": ""}),
            "Customer / open deal in HubSpot - do not contact",
        )
        self.assertEqual(
            rule_reason_text({"source": "manual", "reason": "customer", "reason_note": ""}),
            "Customer",
        )
