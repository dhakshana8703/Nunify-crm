"""R305-1/2/3 persistence and ownership history contracts on both engines."""

from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
import unittest

from assignment_history_store import add_assignment
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
import test_r208_contact_handoff as fixtures
from workflow_store import save_suppression_rule, timestamp, transaction


NOW = fixtures.NOW


class OutcomeStoreTest(unittest.TestCase):
    database_target = fixtures.ContactHandoffTest.database_target
    clean_directory = staticmethod(fixtures.ContactHandoffTest.clean_directory)
    add_person = fixtures.ContactHandoffTest.add_person
    login = fixtures.ContactHandoffTest.login
    fields = fixtures.ContactHandoffTest.fields

    def setUp(self):
        fixtures.ContactHandoffTest.setUp(self)
        self.db = self.enterContext(closing(connect(self.database)))
        with transaction(self.db):
            self.db.execute("UPDATE account_work SET stage='handed_off' WHERE account_id=?", (self.account,))
            self.pushed = self.handoff(self.manual, status="pushed", deal_id="101", portal="99")
            self.pending = self.handoff(self.locked, status="pending", deal_id="102", portal="99")
        self.prior_handoffs = [tuple(row) for row in self.db.execute("SELECT * FROM handoffs ORDER BY id")]
        from hubspot_outcome_store import SqlHubSpotOutcomeStore, initialize
        initialize(self.db)
        self.store = SqlHubSpotOutcomeStore(self.db)

    def handoff(self, person, *, status, deal_id, portal, claimed_id=None):
        handoff_id = self.db.execute("""
            INSERT INTO handoffs(account_id,person_id,ae_id,requested_by,outcome,context,next_step,
                                 payload,idempotency_key,hubspot_status,hubspot_deal_id,created_at)
            VALUES (?,?,?,?,'demo_requested','Context','Review','{}',?,?,?,?)
        """, (self.account, person, self.ae, self.owner, f"handoff-{person}", status,
              deal_id, timestamp(NOW))).lastrowid
        self.db.execute("INSERT INTO hubspot_deliveries(handoff_id,portal,deal_id) VALUES (?,?,?)",
                        (handoff_id, portal, claimed_id or deal_id))
        return handoff_id

    def snapshot(self, handoff_id):
        return self.db.execute("SELECT * FROM handoff_deal_outcomes WHERE handoff_id=?", (handoff_id,)).fetchone()

    @staticmethod
    def lost():
        return SimpleNamespace(deal_stage="Closed Lost", amount=Decimal("1525.2500"), currency="USD",
                               close_date=date(2026, 8, 31), outcome="lost")

    def test_migration_replays_preserves_prior_rows_and_does_not_enroll_history(self):
        from hubspot_outcome_store import migrate_outcome_sync
        with transaction(self.db):
            migrate_outcome_sync(self.db)
            migrate_outcome_sync(self.db)
        self.assertEqual([tuple(row) for row in self.db.execute("SELECT * FROM handoffs ORDER BY id")],
                         self.prior_handoffs)
        self.assertIsNone(self.snapshot(self.pushed))
        self.assertIsNone(self.snapshot(self.pending))
        self.assertEqual(self.store.sync_state()["status"], "idle")

    def test_only_current_portal_and_confirmed_pushed_ids_are_retrievable(self):
        with transaction(self.db):
            foreign = self.handoff(self.add_person(self.db, "Foreign", "foreign@example.test", "manual"),
                                   status="pushed", deal_id="103", portal="98")
            conflict = self.handoff(self.add_person(self.db, "Conflict", "conflict@example.test", "manual"),
                                    status="pushed", deal_id="104", portal="99", claimed_id="105")
        linked = self.store.linked_handoffs("99")
        self.assertEqual({row["id"]: row["deal_id"] for row in linked},
                         {self.pushed: "101", foreign: None, conflict: None})
        with transaction(self.db):
            self.store.save_outcome(self.pushed, "99", "101", self.lost(), NOW)
            self.store.save_outcome(self.pending, "99", "102", self.lost(), NOW)
            self.store.save_outcome(foreign, "99", "103", self.lost(), NOW)
            self.store.save_outcome(conflict, "99", "104", self.lost(), NOW)
        row = self.snapshot(self.pushed)
        self.assertEqual((row["deal_stage"], row["amount"], row["currency"], row["close_date"], row["outcome"]),
                         ("Closed Lost", "1525.2500", "USD", "2026-08-31", "lost"))
        self.assertEqual((row["portal_id"], row["deal_id"], row["synced_at"]), ("99", "101", timestamp(NOW)))
        for handoff_id in (self.pending, foreign, conflict):
            self.assertIsNone(self.snapshot(handoff_id))

    def test_recycle_releases_existing_assignment_and_coverage_preserving_work(self):
        start = timestamp(NOW - timedelta(days=7))
        now = timestamp(NOW)
        with transaction(self.db):
            add_assignment(self.db, self.account, self.owner, None, start)
            self.db.execute("UPDATE account_work SET assigned_at=? WHERE account_id=?", (start, self.account))
            other_sdr = self.db.execute("SELECT id FROM users WHERE email='jordan@example.test'").fetchone()[0]
            self.db.execute("""
                 INSERT INTO coverages(account_id,owner_id,rep_id,starts_at,ends_at,created_by)
                 VALUES (?,?,?,?,?,?)
            """, (self.account, self.owner, other_sdr, start, timestamp(NOW + timedelta(days=7)), self.owner))
            self.db.execute("INSERT INTO tasks(account_id,owner_id,title,due_on) VALUES (?,?,?,?)",
                            (self.account, self.owner, "Prior follow-up", "2026-12-04"))
            before = self.store.account_state(self.account)
            self.assertTrue(self.store.apply_account_stage(before, "lost", NOW))
            self.assertFalse(self.store.apply_account_stage(before, "nurture", NOW, release=True))
            self.assertTrue(self.store.apply_account_stage(self.store.account_state(self.account), "nurture", NOW,
                                                           release=True))
        account = self.store.account_state(self.account)
        self.assertEqual((account["stage"], account["owner_id"], account["revision"]), ("nurture", None, 3))
        self.assertEqual(self.db.execute("SELECT assigned_at FROM account_work WHERE account_id=?",
                                         (self.account,)).fetchone()[0], None)
        self.assertEqual(tuple(self.db.execute("SELECT user_id,assigned_at,ended_at FROM assignments").fetchone()),
                         (self.owner, start, now))
        self.assertEqual(self.db.execute("SELECT cancelled_at FROM coverages").fetchone()[0], now)
        self.assertEqual(tuple(self.db.execute("SELECT owner_id,title,status FROM tasks").fetchone()),
                         (self.owner, "Prior follow-up", "open"))

    def test_release_rechecks_suppression_and_archival(self):
        old = self.store.account_state(self.account)
        with transaction(self.db):
            save_suppression_rule(self.db, "domain", "r208-handoff.example", "manual", self.owner, NOW)
            self.assertTrue(self.store.account_state(self.account)["suppressed"])
            self.assertFalse(self.store.apply_account_stage(old, "nurture", NOW, release=True))
            self.db.execute("UPDATE accounts SET deleted_at=? WHERE id=?", (timestamp(NOW), self.account))
            self.assertIsNone(self.store.account_state(self.account))
            self.assertFalse(self.store.apply_account_stage(old, "won", NOW))
        self.assertEqual(self.db.execute("SELECT stage FROM account_work WHERE account_id=?",
                                         (self.account,)).fetchone()[0], "handed_off")

    def test_in_progress_outbound_delivery_delays_release_until_lease_expires(self):
        expires = NOW + timedelta(minutes=3)
        with transaction(self.db):
            account = self.store.account_state(self.account)
            self.db.execute("UPDATE hubspot_deliveries SET lease_token='sending',lease_until=? WHERE handoff_id=?",
                            (timestamp(expires), self.pending))
            self.assertFalse(self.store.apply_account_stage(account, "nurture", NOW, release=True))
            self.assertEqual(self.store.account_state(self.account)["owner_id"], self.owner)
            self.assertTrue(self.store.apply_account_stage(account, "nurture", expires, release=True))
        self.assertIsNone(self.store.account_state(self.account)["owner_id"])

    def test_expired_worker_cannot_apply_or_finish_the_replacement_lease(self):
        expires = NOW + timedelta(minutes=3)
        next_run = NOW + timedelta(days=1)
        with transaction(self.db):
            self.assertIsNotNone(self.store.claim_sync("old", NOW, expires))
            self.assertIsNone(self.store.claim_sync("fresh", NOW, expires))
            self.assertTrue(self.store.owns_sync("old", NOW))
            self.assertFalse(self.store.owns_sync("old", expires))
        with transaction(self.db):
            self.assertIsNotNone(self.store.claim_sync("fresh", expires, expires + timedelta(minutes=3)))
            self.store.finish_sync("old", expires, updated=42, recycled=42, missing=42, next_run_at=next_run)
            self.store.fail_sync("old", expires, "stale", attempts=2, next_run_at=next_run)
            self.assertTrue(self.store.owns_sync("fresh", expires))
            self.assertEqual(self.store.sync_state()["status"], "running")
            self.store.finish_sync("fresh", expires, updated=1, recycled=2, missing=3, next_run_at=next_run)
        state = self.store.sync_state()
        self.assertEqual((state["status"], state["updated"], state["recycled"], state["missing"]), ("ok", 1, 2, 3))


@unittest.skipUnless(TEST_URL, "Disposable PostgreSQL URL is required")
class PostgresOutcomeStoreTest(PostgresDatabase, OutcomeStoreTest):
    pass
