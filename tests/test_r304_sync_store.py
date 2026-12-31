"""R3-04 persistence, reconciliation and nightly worker schedule on SQLite and PostgreSQL."""
from contextlib import closing, contextmanager
from datetime import timedelta
import unittest

from cryptography.fernet import Fernet
from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_core.hubspot_sync import run_scheduled_hubspot_sync, sync_hubspot_suppression
from crm_store import connect
from hubspot_store import SqlHubSpotStore
from hubspot_sync_store import SqlHubSpotSyncStore, migrate_suppression_sync
from test_postgres_pilot import PostgresDatabase, TEST_URL
import test_r208_contact_handoff as fixtures
from test_r301_storage import CATALOG
import worker
from workflow_store import save_suppression_rule, transaction


class FakeInbound:
    def __init__(self, customers=(), open_deals=(), fail=None):
        self.customers = list(customers)
        self.open_deals = list(open_deals)
        self.fail = fail
        self.calls = 0

    @contextmanager
    def session(self, key, expected_account_id):
        self.calls += 1
        if self.fail == "session":
            raise SafeHubSpotFailure("unavailable")
        yield self

    def customer_domains(self):
        return list(self.customers)

    def open_deal_domains(self):
        if self.fail == "open_deals":
            raise SafeHubSpotFailure("rate_limit")
        return list(self.open_deals)


class SyncStoreTest(unittest.TestCase):
    database_target = fixtures.ContactHandoffTest.database_target
    clean_directory = staticmethod(fixtures.ContactHandoffTest.clean_directory)
    add_person = fixtures.ContactHandoffTest.add_person
    login = fixtures.ContactHandoffTest.login
    fields = fixtures.ContactHandoffTest.fields

    def setUp(self):
        fixtures.ContactHandoffTest.setUp(self)
        self.key = Fernet.generate_key().decode()
        self.enterContext(unittest.mock.patch.dict("os.environ", {"CRM_HUBSPOT_ENCRYPTION_KEY": self.key}))
        self.db = self.enterContext(closing(connect(self.database)))
        with transaction(self.db):
            migrate_suppression_sync(self.db)
            self.admin = self.db.execute("SELECT id FROM users WHERE role='admin' ORDER BY id").fetchone()[0]
        SqlHubSpotStore(self.db).save_connection(0, "offline-fixture", dict(CATALOG, account_id="99"), self.admin, fixtures.NOW)
        with transaction(self.db):
            self.db.execute(
                "INSERT INTO accounts(identity_key, name, domain) VALUES ('manual-keep', 'Manual Keep', 'manual.example')"
            )
            self.manual_acct = self.db.execute("SELECT id FROM accounts WHERE identity_key='manual-keep'").fetchone()[0]
            self.db.execute(
                "INSERT INTO accounts(identity_key, name, domain) VALUES ('deal-acct', 'Deal Acct', 'deal.example')"
            )
            self.deal_acct = self.db.execute("SELECT id FROM accounts WHERE identity_key='deal-acct'").fetchone()[0]
            save_suppression_rule(self.db, "domain", "manual.example", "manual", self.admin, fixtures.NOW, source="manual")

    def test_r101_hubspot_and_manual_holds_are_independent_in_both_orders(self):
        store = SqlHubSpotSyncStore(self.db)
        sync_hubspot_suppression(
            store, FakeInbound(customers=["manual.example", "deal.example"]),
            "99", clock=lambda: fixtures.NOW,
        )
        with transaction(self.db):
            added = save_suppression_rule(self.db, "domain", "deal.example", "manual", self.admin, fixtures.NOW)
            self.assertIsNotNone(added)
            self.db.execute("UPDATE suppression SET removed_at = ? WHERE source = 'manual' AND value = 'manual.example'",
                            (fixtures.NOW.isoformat(),))
            store.refresh_suppressed_accounts()
        reasons = dict(self.db.execute("SELECT id, suppress_reason FROM accounts WHERE id IN (?, ?)",
                                       (self.manual_acct, self.deal_acct)))
        self.assertEqual(reasons, {self.manual_acct: "customer", self.deal_acct: "manual"})

        sync_hubspot_suppression(store, FakeInbound(), "99", clock=lambda: fixtures.NOW + timedelta(hours=1))
        reasons = dict(self.db.execute("SELECT id, suppress_reason FROM accounts WHERE id IN (?, ?)",
                                       (self.manual_acct, self.deal_acct)))
        self.assertEqual(reasons, {self.manual_acct: None, self.deal_acct: "manual"})
        with transaction(self.db):
            self.db.execute("UPDATE suppression SET removed_at = ? WHERE id = ?", (fixtures.NOW.isoformat(), added))
            store.refresh_suppressed_accounts()
        self.assertIsNone(self.db.execute("SELECT suppress_reason FROM accounts WHERE id = ?", (self.deal_acct,)).fetchone()[0])

    def test_sync_adds_updates_and_removes_only_hubspot_rules_and_updates_account_flags(self):
        provider = FakeInbound(customers=["manual.example", "customer.example"], open_deals=["deal.example"])
        store = SqlHubSpotSyncStore(self.db)
        first = sync_hubspot_suppression(store, provider, "99", clock=lambda: fixtures.NOW)
        self.assertEqual((first["status"], first["added"], first["removed"]), ("ok", 3, 0))
        self.assertEqual(tuple(self.db.execute("SELECT suppressed, suppress_reason FROM accounts WHERE id=?",
                                               (self.deal_acct,)).fetchone()), (True, "open_deal"))
        sources = {row[0] for row in self.db.execute("SELECT source FROM suppression WHERE value='manual.example'")}
        self.assertEqual(sources, {"manual", "hubspot"})

        second_provider = FakeInbound(customers=[], open_deals=[])
        second = sync_hubspot_suppression(store, second_provider, "99", clock=lambda: fixtures.NOW + timedelta(hours=1))
        self.assertEqual((second["status"], second["removed"]), ("ok", 3))
        self.assertEqual(tuple(self.db.execute("SELECT suppressed, suppress_reason FROM accounts WHERE id=?",
                                               (self.deal_acct,)).fetchone()), (False, None))
        self.assertEqual(tuple(self.db.execute("SELECT suppressed, suppress_reason FROM accounts WHERE id=?",
                                               (self.manual_acct,)).fetchone()), (True, "manual"))
        self.assertIsNone(self.db.execute("""
            SELECT removed_at FROM suppression WHERE value='manual.example' AND source='manual'
        """).fetchone()[0])

    def test_nightly_schedule_runs_when_due_and_retries_transient_failures(self):
        store = SqlHubSpotSyncStore(self.db)
        provider = FakeInbound(customers=["nightly.example"], fail="open_deals")
        due_time = fixtures.NOW.replace(hour=2, minute=0)
        res = run_scheduled_hubspot_sync(store, provider, "99", clock=lambda: due_time)
        self.assertEqual(res["status"], "failed")
        self.assertEqual(provider.calls, 1)
        # Before the 60s retry backoff expires, another pass does not hit HubSpot.
        self.assertIsNone(run_scheduled_hubspot_sync(store, provider, "99", clock=lambda: due_time + timedelta(seconds=30)))
        self.assertEqual(provider.calls, 1)
        provider.fail = None
        recovered = run_scheduled_hubspot_sync(store, provider, "99", clock=lambda: due_time + timedelta(seconds=61))
        self.assertEqual(recovered["status"], "ok")
        self.assertEqual(provider.calls, 2)
        self.assertIsNotNone(self.db.execute("SELECT id FROM suppression WHERE value='nightly.example' AND removed_at IS NULL").fetchone())

    def test_worker_run_pass_triggers_scheduled_hubspot_sync(self):
        provider = FakeInbound(customers=["worker-sync.example"])
        worker.run_pass(self.db, None, None, connectors={}, hubspot_inbound=provider, hubspot_portal="99")
        self.assertEqual(provider.calls, 1)
        self.assertIsNotNone(self.db.execute("SELECT id FROM suppression WHERE value='worker-sync.example' AND removed_at IS NULL").fetchone())


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresSyncStoreTest(PostgresDatabase, SyncStoreTest):
    pass
