import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from flask import request

from app import create_app
from crm_store import connect
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, timestamp, transaction


class ReplyReviewTest(unittest.TestCase):
    def database_target(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r205-review-{uuid4().hex}"
        folder.mkdir(parents=True)
        self.addCleanup(folder.rmdir)
        database = folder / "crm.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            self.addCleanup(database.with_name(database.name + suffix).unlink, missing_ok=True)
        return database

    def setUp(self):
        self.database = self.database_target()
        self.clock = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
        self.app = create_app(self.database, demo=True)
        self.app.config.update(TESTING=True, CRM_CLOCK=lambda: self.clock)
        self.revoke_on_post = False

        @self.app.before_request
        def revoke_after_initial_authentication():
            if self.revoke_on_post and request.method == "POST" and request.path == self.review_path:
                with closing(connect(self.database)) as db, transaction(db):
                    db.execute("UPDATE users SET active = 0 WHERE id = ?", (self.owner,))

        with closing(connect(self.database)) as db, transaction(db):
            self.owner = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
            account = db.execute("""
                INSERT INTO accounts(identity_key, name, domain) VALUES ('incoming', 'Reply Fixture', 'reply.test')
            """).lastrowid
            db.execute("INSERT INTO account_work(account_id, owner_id, stage) VALUES (?, ?, 'working')",
                       (account, self.owner))
            self.activity = db.execute("""
                INSERT INTO activities(account_id, actor_id, channel, outcome, direction, occurred_at)
                VALUES (?, ?, 'email', 'replied', 'inbound', ?)
            """, (account, self.owner, timestamp(self.clock - timedelta(minutes=1)))).lastrowid
        self.review_path = f"/replies/{self.activity}/acknowledge"
        self.rep = self.sign_in("riya")

    def form(self, client, url, action):
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        form = RenderedForm(action)
        form.feed(response.get_data(as_text=True))
        self.assertTrue(form.found, action)
        self.assertIn("csrf_token", form.hidden)
        return form.hidden

    def sign_in(self, user):
        client = self.app.test_client()
        response = client.post("/login", data={
            **self.form(client, "/login", "/login"),
            "email": f"{user}@example.test", "password": DEMO_PASSWORD,
        })
        self.assertEqual((response.status_code, response.location), (303, "/today"))
        return client

    def review_saved(self):
        with closing(connect(self.database, read_only=True)) as db:
            row = db.execute("SELECT acknowledged_at, acknowledged_by FROM activities WHERE id = ?",
                             (self.activity,)).fetchone()
        return tuple(row)

    def test_r2053_review_action_rechecks_current_sign_in_after_page_load(self):
        form = self.form(self.rep, "/today", self.review_path)
        self.revoke_on_post = True
        self.assertEqual(self.rep.post(self.review_path, data=form).status_code, 403)
        self.assertEqual(self.review_saved(), (None, None))

    def test_r2053_review_action_is_scoped_and_repeat_keeps_original_time(self):
        form = self.form(self.rep, "/today", self.review_path)
        peer = self.sign_in("jordan")
        peer_fields = self.form(peer, "/today", "/logout")
        self.assertEqual(peer.post(self.review_path, data=peer_fields).status_code, 403)
        self.assertEqual(self.rep.post(self.review_path).status_code, 400)
        self.assertEqual(self.review_saved(), (None, None))

        self.assertEqual(self.rep.post(self.review_path, data=form).status_code, 303)
        first_review = self.review_saved()
        self.assertEqual(first_review, (timestamp(self.clock), self.owner))
        self.clock += timedelta(seconds=1)
        self.assertEqual(self.rep.post(self.review_path, data=form).status_code, 303)
        self.assertEqual(self.review_saved(), first_review)
        self.assertNotIn(self.review_path.encode(), self.rep.get("/today").data)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresReplyReviewTest(PostgresDatabase, ReplyReviewTest):
    pass
