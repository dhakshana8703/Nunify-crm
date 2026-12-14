from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import unittest

from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_core.hubspot_outcomes import DealOutcome, run_scheduled_hubspot_outcomes


NOW = datetime(2026, 12, 14, 2, tzinfo=timezone.utc)


def deal(outcome, age=None, amount=None):
    closed = NOW.date() - timedelta(days=age) if age is not None else None
    return DealOutcome(f"{outcome} stage", amount, "USD", closed, outcome)


class OutcomeStore:
    def __init__(self):
        self.rows = []
        self.accounts = {}
        self.saved = {}
        self.changes = []
        self.portal = "99"
        self.lease = True
        self.state = {}

    def atomic(self):
        return nullcontext()

    def connected(self):
        return True

    def portal_id(self):
        return self.portal

    def credentials(self):
        return "fixture"

    def sync_state(self):
        return self.state

    def claim_sync(self, token, at, lease_until):
        return self.state.copy() if self.lease else None

    def owns_sync(self, token, at):
        return self.lease

    def linked_handoffs(self, portal):
        return [
            dict(row, previous_outcome=previous.outcome if previous else None)
            for row in self.rows
            for previous in [self.saved.get(row["id"])]
        ]

    def save_outcome(self, handoff, portal, deal_id, snapshot, at):
        self.saved[handoff] = snapshot
        return True

    def account_state(self, account):
        return self.accounts.get(account)

    def apply_account_stage(self, account, stage, at, *, release=False):
        self.changes.append((account["id"], stage, release))
        account["stage"] = stage
        if release:
            account["owner_id"] = None
        return True

    def finish_sync(self, token, at, *, next_run_at, **counts):
        self.state = dict(status="ok", next_run_at=next_run_at.isoformat(), attempts=0, **counts)

    def fail_sync(self, token, at, message, *, attempts, next_run_at):
        self.state = dict(status="failed", attempts=attempts, next_run_at=next_run_at.isoformat(), error=message)


class OutcomeProvider:
    def __init__(self):
        self.deals = {}
        self.requests = []
        self.after_read = lambda: None
        self.failure = None

    def fetch_deals(self, key, portal, identifiers):
        self.requests.append((portal, tuple(identifiers)))
        if self.failure:
            raise self.failure
        self.after_read()
        return {identifier: self.deals[identifier] for identifier in identifiers if identifier in self.deals}


class DealOutcomeCoreTest(unittest.TestCase):
    def setUp(self):
        self.store = OutcomeStore()
        self.provider = OutcomeProvider()

    def link(self, handoff_id, deal_id, account=1):
        self.store.rows.append(dict(id=handoff_id, account_id=account, deal_id=deal_id))
        self.store.accounts.setdefault(account, dict(id=account, stage="handed_off", suppressed=False, owner_id=6))

    def run_sync(self, at=NOW):
        return run_scheduled_hubspot_outcomes(self.store, self.provider, "99", clock=lambda: at)

    def test_nightly_run_shares_provider_read_but_saves_each_handoff(self):
        self.link(1, "343")
        self.link(2, "343")
        self.provider.deals["343"] = deal("won", 0, "0.00")
        self.assertIsNone(self.run_sync(NOW - timedelta(seconds=1)))
        self.assertEqual(self.run_sync()["updated"], 2)
        self.assertEqual(self.provider.requests, [("99", ("343",))])
        self.assertEqual(self.store.saved[2].amount, "0.00")
        self.assertEqual(self.store.changes, [(1, "won", False)])
        self.assertIsNone(self.run_sync(NOW + timedelta(hours=5)))
        self.assertEqual(len(self.provider.requests), 1)

    def test_loss_ages_from_latest_close_date_and_recycles_once(self):
        self.link(1, "1")
        self.link(2, "2")
        self.provider.deals.update({"1": deal("lost", 120), "2": deal("lost", 89)})
        self.run_sync()
        self.assertEqual(self.store.changes, [(1, "lost", False)])
        self.run_sync(NOW + timedelta(days=1))
        self.assertEqual(self.store.changes[-1], (1, "nurture", True))
        account = self.store.accounts[1]
        self.assertIsNone(account["owner_id"])
        account.update(stage="working", owner_id=7)
        self.run_sync(NOW + timedelta(days=2))
        self.assertEqual((account["stage"], account["owner_id"]), ("working", 7))
        account["stage"] = "positive"
        self.run_sync(NOW + timedelta(days=3))
        self.assertEqual((account["stage"], account["owner_id"]), ("positive", 7))

    def test_suppressed_missing_and_future_dates_do_not_release(self):
        for account, age in [(1, None), (2, -1), (3, 100)]:
            self.link(account, str(account), account)
            self.provider.deals[str(account)] = deal("lost", age)
        self.store.accounts[3]["suppressed"] = True
        self.run_sync()
        self.assertEqual(self.store.changes, [(1, "lost", False), (2, "lost", False), (3, "lost", False)])
        self.store.accounts[3]["suppressed"] = False
        self.run_sync(NOW + timedelta(days=1))
        self.assertEqual(self.store.changes[-1], (3, "nurture", True))

    def test_won_has_priority_and_reopening_clears_a_previous_loss(self):
        self.link(1, "1")
        self.link(2, "2")
        self.link(3, "3", 2)
        self.provider.deals.update({"1": deal("lost", 120), "2": deal("won", 10), "3": deal("lost", 1)})
        self.run_sync()
        self.provider.deals["3"] = deal("open")
        self.run_sync(NOW + timedelta(days=1))
        self.assertEqual(self.store.changes, [(1, "won", False), (2, "lost", False), (2, "handed_off", False)])
        self.assertEqual(self.store.saved[3].outcome, "open")

    def test_missing_and_newly_linked_deals_preserve_existing_account_stage(self):
        self.link(1, "1")
        self.link(2, None)
        self.link(3, "3", 2)
        self.provider.deals.update({"1": deal("lost", 120), "3": deal("lost", 120)})
        self.provider.after_read = lambda: self.link(4, "4", 2)
        self.assertEqual(self.run_sync()["missing"], 2)
        self.assertEqual(self.store.changes, [])
        self.assertEqual(set(self.store.saved), {1, 3})

    def test_provider_failure_retries_and_keeps_existing_snapshots(self):
        self.link(1, "1")
        self.store.saved[1] = deal("open")
        self.provider.failure = SafeHubSpotFailure("rate_limit")
        self.assertEqual(self.run_sync()["status"], "failed")
        self.assertEqual(self.store.state["attempts"], 1)
        self.assertEqual(self.store.changes, [])
        self.assertEqual(self.store.saved[1].outcome, "open")
        self.assertIsNone(self.run_sync(NOW + timedelta(seconds=59)))
        self.provider.failure = None
        self.provider.deals["1"] = deal("won", 1)
        self.assertEqual(self.run_sync(NOW + timedelta(seconds=60))["status"], "ok")

    def test_expired_lease_and_changed_portal_prevent_any_updates(self):
        self.link(1, "1")
        self.provider.deals["1"] = deal("won")
        self.provider.after_read = lambda: setattr(self.store, "lease", False)
        self.assertEqual(self.run_sync()["status"], "busy")
        self.store.lease = True
        self.provider.after_read = lambda: setattr(self.store, "portal", "123")
        self.assertEqual(self.run_sync()["status"], "failed")
        self.assertEqual(self.store.saved, {})
        self.assertEqual(self.store.changes, [])

    def test_disconnected_portal_skips_provider_and_empty_run_succeeds(self):
        self.store.portal = "123"
        self.assertIsNone(self.run_sync())
        self.store.portal = "99"
        self.assertEqual(self.run_sync()["updated"], 0)
        self.assertEqual(self.provider.requests, [])
