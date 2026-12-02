import json
import unittest
from contextlib import closing

from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_r108_credit_reporting import OBSERVED, CreditReportingTest
from workflow_store import initialize, timestamp, transaction


class AuditHistoryTest(unittest.TestCase):
    database_target = CreditReportingTest.database_target
    login = CreditReportingTest.login

    def setUp(self):
        CreditReportingTest.setUp(self)

    def post(self, client, endpoint, **data):
        client.get("/", follow_redirects=True)
        with client.session_transaction() as session:
            token = session["csrf"]
        return client.post(endpoint, data={"csrf_token": token, **data})

    def entries(self, action):
        with closing(connect(self.database, read_only=True)) as db:
            rows = db.execute("""
                SELECT id, user_id, action, entity, entity_id, CAST("before" AS TEXT), CAST("after" AS TEXT), at
                FROM audit_log WHERE action = ? ORDER BY id
            """, (action,)).fetchall()
        return [(*row[:5], *(json.loads(value) if value else None for value in row[5:7]), row[7]) for row in rows]

    def test_recorded_legacy_state_is_projected_once_without_guessed_values(self):
        with closing(connect(self.database)) as db, transaction(db):
            db.execute("""
                INSERT INTO audit_events(actor_id, action, details, created_at) VALUES (?, 'qualification_settings', ?, ?)
            """, (self.users["admin"], json.dumps({"budget": 15, "enabled": True, "password": "must never project"}),
                  timestamp(OBSERVED)))
        with closing(connect(self.database)) as db:
            initialize(db)
            initialize(db)
        entry, = self.entries("qualification_settings")
        self.assertEqual(entry[1:], (self.users["admin"], "qualification_settings", "config", "qualification", None,
                                     {"daily_auto_budget": 15, "auto_enabled": True}, timestamp(OBSERVED)))

    def test_config_audit_captures_before_after_and_ignores_rejected_attempts(self):
        endpoint = "/operations/qualification-settings"
        valid = dict(terms="conference, training", platform_domains="events.example = Example", daily_auto_budget="7",
                     auto_enabled="1")
        self.assertEqual(self.post(self.login("manager"), endpoint, **valid).status_code, 403)
        admin = self.login("admin")
        self.assertEqual(self.post(admin, endpoint, **valid).status_code, 303)
        entry, = self.entries("qualification_settings")
        self.assertEqual(entry[1:5], (self.users["admin"], "qualification_settings", "config", "qualification"))
        self.assertNotEqual(entry[5]["conference_terms"], entry[6]["conference_terms"])
        self.assertEqual(entry[6]["conference_terms"], ["conference", "training"])
        self.assertEqual(entry[6]["daily_auto_budget"], 7)

    def test_suppression_add_remove_audits_preserve_rule_identity(self):
        admin = self.login("admin")
        data = dict(kind="domain", value="unavailable.example", reason="manual", reason_note="Verified review hold")
        self.assertEqual(self.post(admin, "/suppression", **data).status_code, 303)
        added, = self.entries("suppression_add")
        self.assertEqual(added[3], "suppression")
        self.assertIsNone(added[5])
        self.assertEqual(added[6]["value"], data["value"])
        self.assertEqual(self.post(admin, f"/suppression/{added[4]}/remove").status_code, 303)
        removed, = self.entries("suppression_remove")
        self.assertEqual(removed[3:5], added[3:5])
        self.assertEqual(removed[5]["reason"], "manual")
        self.assertEqual(removed[6]["removed_at"], timestamp(OBSERVED))

    def test_export_reassignment_role_edit_and_soft_delete_are_linked_to_the_actor(self):
        admin = self.login("admin")
        manager = self.login("manager")
        with closing(connect(self.database)) as db, transaction(db):
            account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('audit-fixture', 'Audit Fixture', 'audit.example')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id, revision) VALUES (?, ?, 4)",
                       (account, self.users["riya"]))
            contact = db.execute("INSERT INTO people(account_id, name) VALUES (?, 'Audit contact')", (account,)).lastrowid
        self.assertEqual(self.post(manager, f"/assignment/{account}", owner_id=self.users["jordan"], revision=4).status_code, 303)
        change, = self.entries("assignment")
        self.assertEqual(change[1:7], (self.users["manager"], "assignment", "account", str(account),
                                      {"owner_id": self.users["riya"]}, {"method": "manual", "owner_id": self.users["jordan"]}))
        self.assertEqual(self.post(admin, "/assignment/export").status_code, 200)
        export, = self.entries("account_csv_export")
        self.assertEqual(export[5:7], (None, {"scope": "all", "rows": 1}))
        self.assertEqual(self.post(admin, f"/team/users/{self.users['riya']}/role", role="ae", role_revision=0).status_code, 303)
        role, = self.entries("user_role_changed")
        self.assertEqual(role[5:7], ({"role": "sdr"}, {"role": "ae"}))
        self.assertEqual(self.post(admin, f"/accounts/{account}/contacts/{contact}/delete").status_code, 303)
        self.assertEqual(self.post(admin, f"/accounts/{account}/delete").status_code, 303)
        for action, kind, identity in (("contact_deleted", "person", contact), ("account_deleted", "account", account)):
            removed, = self.entries(action)
            self.assertEqual(removed[1:7], (self.users["admin"], action, kind, str(identity),
                                            {"deleted_at": None, "deleted_by": None},
                                            {"deleted_at": timestamp(OBSERVED), "deleted_by": self.users["admin"]}))


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL to run PostgreSQL audit verification.")
class PostgresAuditHistoryTest(PostgresDatabase, AuditHistoryTest):
    pass
