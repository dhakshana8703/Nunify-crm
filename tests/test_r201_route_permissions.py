"""R2-01.2/.4: independent inventory of Flask route access and denial behavior."""

import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from flask import g, request

from app import create_app
from crm_store import connect
from import_demo import import_demo
from source_fixtures import write_demo_fixtures
from workflow_store import DEMO_PASSWORD


# Each public or integration route is listed explicitly. Other routes must use
# the current active user's session and CSRF for browser mutations.
ROUTE_POLICIES = {
    "public": (
        "GET /healthz",
        "GET /static/<path:filename>",
        "GET /login",
        "POST /login",
    ),
    "integration": (
        "POST /api/sequencer/events",
        "POST /api/sources/<slug>/ingest",
        "POST /api/ingest/<slug>/runs",
        "GET /api/ingest/<slug>/runs/<int:run_id>",
        "POST /api/ingest/<slug>/runs/<int:run_id>/records",
        "POST /api/ingest/<slug>/runs/<int:run_id>/complete",
    ),
    "signed_in": ("GET /", "POST /logout"),
    "admin": (
        "GET /admin/hubspot",
        "POST /admin/hubspot/connection",
        "POST /admin/hubspot/settings",
        "POST /admin/hubspot/routing",
        "POST /admin/hubspot/mappings/<int:user_id>",
        "POST /admin/hubspot/properties",
        "GET /admin/sequencer",
        "POST /admin/sequencer/connection",
        "POST /admin/sequencer/preferences",
        "POST /handoffs/<int:handoff_id>/hubspot/retry",
        "GET /audit-log",
        "GET /team",
        "POST /team/users/<int:user_id>/role",
        "GET /team/memberships",
        "POST /team/memberships/<int:manager_id>",
        "POST /accounts/<int:account_id>/delete",
        "POST /accounts/<int:account_id>/contacts/<int:person_id>/delete",
        "GET /sources",
        "GET /sources/runs/<int:run_id>",
        "GET /sources/runs/<int:run_id>/status",
        "POST /sources/upload",
        "POST /sources/runs/<int:run_id>/mapping",
        "POST /sources/runs/<int:run_id>/preview",
        "POST /sources/<slug>/queue",
        "POST /sources/directory/policy",
        "POST /sources/runs/<int:run_id>/queue",
        "GET /sources/runs/<int:run_id>/errors.csv",
        "POST /sources/<slug>/schedule",
        "POST /sources/<slug>/stop",
        "POST /sources/<slug>/enabled",
        "POST /sources/<slug>/collector-settings",
        "POST /sources/<slug>/full-refresh",
        "POST /sources/<slug>/resume/<int:run_id>",
        "POST /sources/keys",
        "POST /sources/<slug>/keys/revoke",
        "POST /sources/<slug>/promotion",
        "POST /operations/source-report",
        "GET /overview",
        "POST /overview/export/<table_name>",
        "POST /operations/users/<int:user_id>/quota",
        "POST /operations/qualification-settings",
        "POST /operations/scoring-toggle",
        "POST /operations/personas",
        "POST /operations/personas/<int:persona_id>",
        "POST /operations/personas/<int:persona_id>/toggle",
        "POST /operations/planning-window",
        "GET /suppression",
        "POST /suppression",
        "POST /suppression/<int:rule_id>/remove",
        "POST /suppression/hubspot-sync",
        "POST /account-classification/settings",
        "POST /account-classification/rerun",
        "POST /account-classification/<int:account_id>/confirm",
        "POST /source-review/<int:run_id>/<int:row_number>/edit-linked",
    ),
    "staff": (
        "GET /review",
        "GET /assignment",
        "GET /assignment/requests",
        "POST /assignment/<int:account_id>",
        "POST /assignment/bulk",
        "POST /assignment/bulk-action",
        "POST /assignment/round-robin",
        "POST /assignment/export",
        "GET /source-review",
        "GET /source-review/<int:run_id>/<int:row_number>",
        "POST /source-review/<int:run_id>/<int:row_number>",
        "GET /account-names",
        "POST /account-names/record-provenance",
        "POST /accounts/<int:account_id>/name",
        "POST /accounts/<int:account_id>/organization-type",
        "GET /account-classification",
        "GET /account-merges",
        "POST /account-merges/preview",
        "POST /account-merges/confirm",
        "GET /operations",
        "POST /operations/qualification-jobs",
        "POST /operations/qualification-jobs/<int:job_id>/retry",
        "POST /operations/crawl-jobs",
        "POST /operations/crawl-jobs/<int:job_id>/retry",
        "POST /operations/enrichment-approvals",
        "POST /operations/credits/<int:job_id>/retry",
        "POST /accounts/<int:account_id>/crawl",
        "POST /accounts/<int:account_id>/qualification-override",
        "POST /accounts/<int:account_id>/coverages",
        "POST /accounts/<int:account_id>/coverages/<int:coverage_id>/cancel",
        "POST /handoffs/<int:handoff_id>/retry",
        "POST /handoffs/<int:handoff_id>/reroute",
        "POST /campaigns/views",
        "GET /campaigns/views/<int:view_id>",
        "POST /campaigns/views/<int:view_id>/play",
        "POST /campaigns",
        "POST /campaigns/<int:campaign_id>/settings",
        "POST /campaigns/<int:campaign_id>/enroll-play",
        "POST /campaigns/<int:campaign_id>/steps",
    ),
    "sales": (
        "GET /today",
        "GET /my-accounts",
        "GET /people",
        "GET /campaigns",
        "GET /campaigns/<int:campaign_id>",
        "GET /events",
        "GET /api/events",
        "GET /api/credits/daily",
    ),
    "sdr": ("POST /my-accounts/requests",),
    "account": (
        "GET /accounts/<int:account_id>",
        "POST /accounts/<int:account_id>/stage",
        "GET /accounts/<int:account_id>/contacts/<int:person_id>",
        "GET /accounts/<int:account_id>/activities/new",
        "POST /accounts/<int:account_id>/activities",
        "GET /accounts/<int:account_id>/contacts/<int:person_id>/activities/new",
        "POST /accounts/<int:account_id>/contacts/<int:person_id>/activities",
        "POST /accounts/<int:account_id>/contacts",
        "POST /accounts/<int:account_id>/contacts/<int:person_id>",
        "POST /accounts/<int:account_id>/contacts/<int:person_id>/status",
        "POST /accounts/<int:account_id>/tasks",
        "POST /accounts/<int:account_id>/enrich",
        "POST /accounts/<int:account_id>/handoffs",
        "POST /tasks/<int:task_id>",
        "POST /replies/<int:activity_id>/acknowledge",
        "POST /campaigns/<int:campaign_id>/members",
        "POST /campaigns/<int:campaign_id>/members/<int:member_id>/status",
        "GET /api/events/<int:event_id>",
        "GET /api/directory/<source_id>",
    ),
    "handoff": ("GET /handoffs", "GET /handoffs/<int:handoff_id>"),
}


class RoutePermissionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.test_dir = Path(__file__).resolve().parents[1] / "instance" / f"r201-route-test-{uuid4().hex}"
        cls.test_dir.mkdir(parents=True)
        cls.addClassCleanup(cls.remove_test_files)
        cls.database = cls.test_dir / "crm.sqlite3"
        write_demo_fixtures(cls.test_dir)
        result = import_demo(cls.database, cls.test_dir, cls.test_dir)
        cls.account_id = next(row["id"] for row in result["accounts"] if row["identity_key"] == "aarp")
        cls.other_account_id = next(row["id"] for row in result["accounts"] if row["identity_key"] == "ctaa")
        cls.app = create_app(cls.database, demo=True)
        cls.app.config.update(TESTING=True, SOURCE_CONNECTORS={}, CRM_SEQ_WEBHOOK_SECRET="offline-route-test-signature")
        with closing(connect(cls.database)) as connection, connection:
            owner_id = connection.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            peer_id = connection.execute("SELECT id FROM users WHERE email = 'jordan@example.test'").fetchone()[0]
            connection.executemany("""
                INSERT INTO account_work(account_id, owner_id) VALUES (?, ?)
                ON CONFLICT(account_id) DO UPDATE SET owner_id = excluded.owner_id
            """, [(cls.account_id, owner_id), (cls.other_account_id, peer_id)])
            cls.person_id = connection.execute("""
                INSERT INTO people(account_id, name, email, origin)
                VALUES (?, 'Route Fixture Contact', 'route-fixture@example.test', 'demo') RETURNING id
            """, (cls.account_id,)).fetchone()[0]
            cls.event_id = connection.execute("SELECT id FROM cvent_read WHERE company_id = ?", (cls.account_id,)).fetchone()[0]
            cls.directory_id = connection.execute("""
                SELECT source_id FROM source_records WHERE account_id = ? AND source = 'directory'
            """, (cls.account_id,)).fetchone()[0]
            cls.task_id = connection.execute("""
                INSERT INTO tasks(account_id, owner_id, person_id, title, due_on, status)
                VALUES (?, ?, ?, 'Route fixture task', '2026-11-29', 'open') RETURNING id
            """, (cls.account_id, owner_id, cls.person_id)).fetchone()[0]
            cls.campaign_id = connection.execute("""
                INSERT INTO campaigns(name, created_by, created_at)
                VALUES ('Route fixture campaign', ?, '2026-11-29T09:00:00+00:00') RETURNING id
            """, (owner_id,)).fetchone()[0]
            cls.member_id = connection.execute("""
                INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at)
                VALUES (?, ?, ?, '2026-11-29T09:00:00+00:00') RETURNING id
            """, (cls.campaign_id, cls.person_id, owner_id)).fetchone()[0]
            cls.activity_id = connection.execute("""
                INSERT INTO activities(account_id, person_id, actor_id, channel, outcome, direction, note, occurred_at)
                VALUES (?, ?, ?, 'email', 'replied', 'inbound', '', '2026-11-29T09:00:00+00:00') RETURNING id
            """, (cls.account_id, cls.person_id, owner_id)).fetchone()[0]

    @classmethod
    def remove_test_files(cls):
        for path in cls.test_dir.iterdir():
            path.unlink()
        cls.test_dir.rmdir()

    def request_parts(self, route):
        method, path = route.split(" ", 1)
        values = {
            "account_id": self.account_id, "person_id": self.person_id, "event_id": self.event_id,
            "source_id": self.directory_id, "task_id": self.task_id, "user_id": 1, "manager_id": 1,
            "run_id": 1, "job_id": 1, "rule_id": 1, "coverage_id": 1, "handoff_id": 1,
            "view_id": 1, "persona_id": 1, "campaign_id": self.campaign_id, "member_id": self.member_id, "row_number": 1, "activity_id": self.activity_id,
        }
        for name, value in values.items():
            path = path.replace(f"<int:{name}>", str(value)).replace(f"<{name}>", str(value))
        return method, path.replace("<slug>", "fixture-source").replace("<table_name>", "source_overlap").replace("<path:filename>", "crm.css")

    def login(self, actor, *, app=None):
        client = (app or self.app).test_client()
        self.assertEqual(client.get("/login").status_code, 200)
        response = client.post("/login", data={
            "csrf_token": self.csrf(client), "email": f"{actor}@example.test", "password": DEMO_PASSWORD,
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(client.get("/handoffs" if actor == "ae" else "/today").status_code, 200)
        return client

    @staticmethod
    def csrf(client):
        with client.session_transaction() as session:
            return session["csrf"]

    def test_every_registered_method_and_route_has_an_independent_policy(self):
        routes = [route for group in ROUTE_POLICIES.values() for route in group]
        actual = {
            f"{method} {rule.rule}"
            for rule in self.app.url_map.iter_rules()
            for method in rule.methods - {"HEAD", "OPTIONS"}
        }
        self.assertEqual(len(routes), len(set(routes)))
        self.assertSetEqual(actual, set(routes))

    def test_anonymous_access_and_browser_csrf_for_all_routes(self):
        anonymous = self.app.test_client()
        admin = self.login("admin")
        for group, routes in ROUTE_POLICIES.items():
            if group in {"public", "integration"}:
                continue
            for route in routes:
                with self.subTest(route=route):
                    method, path = self.request_parts(route)
                    response = anonymous.open(path, method=method)
                    if path.startswith("/api/"):
                        self.assertEqual(response.status_code, 401)
                    else:
                        self.assertEqual((response.status_code, response.location), (302, "/login"))
                    if method not in {"GET", "HEAD", "OPTIONS"}:
                        self.assertEqual(admin.open(path, method=method).status_code, 400)
        for path in ("/login", "/healthz", "/static/crm.css"):
            with self.subTest(path=path), closing(anonymous.get(path)) as response:
                self.assertEqual(response.status_code, 200)
        self.assertEqual(anonymous.post("/login").status_code, 400)

    def test_browser_csrf_protects_all_write_methods(self):
        # Test future Flask write methods without installing CRM routes for them.
        app = create_app(self.database, demo=True)
        methods = ("POST", "PUT", "PATCH", "DELETE")
        path = "/offline-csrf-fixture"
        app.add_url_rule(path, view_func=lambda: ("", 204), methods=methods)
        admin = self.login("admin", app=app)
        for method in methods:
            with self.subTest(method=method):
                self.assertEqual(admin.open(path, method=method).status_code, 400)
                self.assertEqual(admin.open(path, method=method, headers={"X-CSRF-Token": "invalid"}).status_code, 400)
                self.assertEqual(admin.open(path, method=method, headers={"X-CSRF-Token": self.csrf(admin)}).status_code, 204)

    def test_integration_routes_reject_browser_session_without_machine_credentials(self):
        for actor in (self.app.test_client(), self.login("admin")):
            for route in ROUTE_POLICIES["integration"]:
                with self.subTest(route=route):
                    method, path = self.request_parts(route)
                    self.assertEqual(actor.open(path, method=method, json={}).status_code, 401)

    def test_authenticated_roles_cannot_bypass_admin_staff_or_sales_guards(self):
        for actor, restricted_groups in (
            ("admin", ("sdr",)),
            ("manager", ("admin", "sdr")),
            ("jordan", ("admin", "staff")),
            ("ae", ("admin", "staff", "sales", "sdr")),
        ):
            client = self.login(actor)
            headers = {"X-CSRF-Token": self.csrf(client)}
            for group in restricted_groups:
                for route in ROUTE_POLICIES[group]:
                    with self.subTest(actor=actor, route=route):
                        method, path = self.request_parts(route)
                        self.assertEqual(client.open(path, method=method, headers=headers).status_code, 403)

    def test_sdr_peer_account_export_delete_and_config_return_403_without_changes(self):
        peer = self.login("jordan")
        owner = self.login("riya")
        headers = {"X-CSRF-Token": self.csrf(peer)}
        account = f"/accounts/{self.account_id}"
        person = f"{account}/contacts/{self.person_id}"

        def snapshot():
            queries = (
                ("SELECT * FROM accounts WHERE id = ?", (self.account_id,)),
                ("SELECT * FROM people WHERE id = ?", (self.person_id,)),
                ("SELECT * FROM account_work WHERE account_id = ?", (self.account_id,)),
                ("SELECT * FROM activities WHERE account_id = ? ORDER BY id", (self.account_id,)),
                ("SELECT * FROM tasks WHERE account_id = ? ORDER BY id", (self.account_id,)),
                ("SELECT * FROM workflow_settings WHERE key = 'qualification'", ()),
                ("SELECT * FROM audit_events ORDER BY id", ()),
            )
            with closing(connect(self.database, read_only=True)) as connection:
                return [list(map(tuple, connection.execute(sql, params))) for sql, params in queries]

        before = snapshot()
        for path in (account, person, f"{person}/activities/new", f"/api/events?account_id={self.account_id}",
                     f"/api/events/{self.event_id}", f"/api/directory/{self.directory_id}"):
            with self.subTest(path=path):
                self.assertEqual(owner.get(path).status_code, 200)
                self.assertEqual(peer.get(path).status_code, 403)
        forbidden_writes = {
            "/assignment/export": {},
            f"{account}/delete": {},
            f"{person}/delete": {},
            f"{person}/activities": {"channel": "call", "outcome": "no_answer", "action_key": "denied-contact-activity",
                                     "due_tomorrow": "1", "next_step": "Denied follow-up"},
            "/operations/qualification-settings": {"terms": "conference", "daily_auto_budget": "10"},
            "/operations/scoring-toggle": {"scoring_enabled": "0"},
        }
        for path, payload in forbidden_writes.items():
            with self.subTest(path=path):
                self.assertEqual(peer.post(path, headers=headers, data=payload).status_code, 403)
        self.assertEqual(snapshot(), before)

    def test_sdr_writes_use_persisted_account_and_contact_scope(self):
        peer = self.login("jordan")
        ae = self.login("ae")
        account = f"/accounts/{self.account_id}"
        person = f"{account}/contacts/{self.person_id}"
        with closing(connect(self.database, read_only=True)) as connection:
            ae_id = connection.execute("SELECT id FROM users WHERE email = 'ae@example.test'").fetchone()[0]
        payloads = {
            f"{account}/stage": {"stage": "nurture"},
            f"{account}/activities": {"channel": "call", "outcome": "no_answer", "action_key": "offline-scope-test"},
            f"{person}/activities": {"channel": "call", "outcome": "no_answer", "action_key": "offline-contact-activity"},
            f"{account}/contacts": {"name": "Synthetic denied contact"},
            person: {"name": "Synthetic denied edit"},
            f"{person}/status": {"status": "do_not_contact"},
            f"{account}/tasks": {"title": "Synthetic denied task", "due_on": "2026-11-29", "action_key": "offline-task"},
            f"{account}/enrich": {"person_id": self.person_id},
            f"{account}/handoffs": {"person_id": self.person_id, "ae_id": ae_id, "outcome": "demo_requested",
                                    "context": "Synthetic denied handoff", "next_step": "Synthetic next step"},
            f"/tasks/{self.task_id}": {"action": "complete"},
            f"/replies/{self.activity_id}/acknowledge": {},
            f"/campaigns/{self.campaign_id}/members": {"person_id": self.person_id},
        }
        with patch("growth_ops.web_enrichment_provider", side_effect=AssertionError("Unexpected offline provider call")):
            for client in (peer, ae):
                headers = {"X-CSRF-Token": self.csrf(client)}
                for path, payload in payloads.items():
                    with self.subTest(path=path):
                        self.assertEqual(client.post(path, headers=headers, data=payload).status_code, 403)

        # The peer owns this URL's account. Substituting a contact ID from
        # another account must still leave the private record inaccessible.
        wrong_context = f"/accounts/{self.other_account_id}/contacts/{self.person_id}"
        self.assertEqual(peer.get(wrong_context).status_code, 404)
        self.assertEqual(peer.post(wrong_context, data={"csrf_token": self.csrf(peer)}).status_code, 404)

    def test_web_writes_honor_role_change_after_session_authentication(self):
        app = create_app(self.database, demo=True)
        app.config.update(TESTING=True, SOURCE_CONNECTORS={})

        @app.before_request
        def change_role_after_session_load():
            role = request.headers.get("X-Fixture-Role")
            if role:
                with closing(connect(self.database)) as connection, connection:
                    connection.execute("UPDATE users SET role = ? WHERE id = ?", (role, g.crm_user["id"]))

        with closing(connect(self.database)) as connection, connection:
            self.addCleanup(self.restore_fixture_roles)
            connection.execute("UPDATE people SET unlocked = 1, email_verified = 1 WHERE id = ?", (self.person_id,))
            peer_id = connection.execute("SELECT id FROM users WHERE email = 'jordan@example.test'").fetchone()[0]
            revision = connection.execute("SELECT revision FROM account_work WHERE account_id = ?",
                                          (self.account_id,)).fetchone()[0]

        cases = (
            ("manager", "sdr", "/campaigns", {"name": "Role changed campaign"}),
            ("manager", "sdr", f"/accounts/{self.account_id}/coverages", {
                "rep_id": peer_id, "revision": revision, "starts_at": "2099-01-01T09:00",
                "ends_at": "2099-01-02T09:00",
            }),
            ("riya", "ae", f"/campaigns/{self.campaign_id}/members", {"person_id": self.person_id}),
            ("riya", "ae", f"/accounts/{self.account_id}/enrich", {}),
            ("admin", "manager", "/sources/keys", {"name": "Role changed source", "slug": "role-changed-fixture"}),
            ("admin", "manager", "/sources/upload", {}),
            ("admin", "manager", "/sources/directory/policy", {}),
            ("admin", "manager", "/sources/directory/collector-settings", {"delay_min_seconds": "2", "delay_max_seconds": "5"}),
            ("admin", "manager", "/sources/runs/1/mapping", {}),
            ("admin", "manager", "/admin/hubspot/properties", {"revision": 0}),
            ("admin", "manager", "/operations/qualification-settings", {"terms": "conference", "daily_auto_budget": 0}),
            ("admin", "manager", "/operations/scoring-toggle", {"scoring_enabled": "0"}),
            ("admin", "manager", "/operations/source-report", {}),
            ("admin", "manager", "/suppression", {"kind": "email", "value": "role-change@example.test",
                                                  "reason": "opt_out"}),
            ("manager", "sdr", "/operations/crawl-jobs", {"scope": "all"}),
            ("manager", "sdr", "/operations/crawl-jobs/1/retry", {}),
            ("manager", "sdr", "/operations/enrichment-approvals", {"account_ids": [self.account_id]}),
            ("manager", "sdr", f"/accounts/{self.account_id}/crawl", {}),
            ("manager", "sdr", f"/assignment/{self.account_id}", {"owner_id": peer_id, "revision": revision}),
        )

        def snapshot():
            with closing(connect(self.database, read_only=True)) as connection:
                return (
                    tuple(connection.execute("SELECT owner_id, revision FROM account_work WHERE account_id = ?",
                                             (self.account_id,)).fetchone()),
                    [tuple(row) for row in connection.execute("SELECT key, value FROM workflow_settings ORDER BY key")],
                    [connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in (
                        "audit_events", "campaigns", "campaign_members", "coverages", "credit_jobs", "credit_ledger",
                        "ingest_sources", "suppression",
                    )],
                )

        for actor, new_role, path, fields in cases:
            with self.subTest(actor=actor, path=path):
                self.restore_fixture_roles()
                client = self.login(actor, app=app)
                before = snapshot()
                response = client.post(path, headers={"X-Fixture-Role": new_role,
                                                      "X-CSRF-Token": self.csrf(client)}, data=fields)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(snapshot(), before)

    def restore_fixture_roles(self):
        with closing(connect(self.database)) as connection, connection:
            connection.executemany("UPDATE users SET role = ? WHERE email = ?", (
                ("admin", "admin@example.test"), ("manager", "manager@example.test"), ("sdr", "riya@example.test"),
            ))


if __name__ == "__main__":
    unittest.main()
