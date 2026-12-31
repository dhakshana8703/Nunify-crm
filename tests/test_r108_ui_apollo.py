"""R1-08.2 hosted Apollo actions through the signed-in account page."""

import unittest
from contextlib import closing
from decimal import Decimal
from unittest.mock import Mock

from app import create_app
from crm_core.growth import enrich_next, request_enrichment
from crm_store import connect
from growth_store import SqlGrowthStore
from legacy_contact_store import APOLLO_LEADS_SCHEMA
from test_postgres_pilot import PostgresDatabase, TEST_URL
import test_r106_stages
import test_r108_credit_reporting
from workflow_store import audit, save_suppression_rule, transaction


OBSERVED = test_r106_stages.OBSERVED


class ApolloUiTest(unittest.TestCase):
    database_target = test_r106_stages.AccountStageTest.database_target
    make_account = test_r106_stages.AccountStageTest.make_account

    def setUp(self):
        self.database = self.database_target()
        self.app = create_app(self.database, demo=True)
        self.provider = Mock(requires_confirmation=True, return_value={
            "credits": 0, "name": "Sam Example", "title": "Head of Events", "apollo_person_id": "result-id",
        })
        self.app.config.update(
            TESTING=True, CRM_CLOCK=lambda: OBSERVED, APOLLO_WEB_ENABLED=True,
            APOLLO_PROVIDER=self.provider, APOLLO_ALLOW_PAID=False,
        )

    def qualified(self, db, key):
        account_id = self.make_account(db, key)
        owner_id = db.execute("SELECT id FROM users WHERE email = 'riya@example.test'").fetchone()[0]
        db.execute("INSERT INTO account_work (account_id, owner_id, stage) VALUES (?, ?, 'assigned')",
                   (account_id, owner_id))
        db.execute("INSERT INTO qualifications (account_id, score, signals, observed_at) VALUES (?, 90, '[]', ?)",
                   (account_id, OBSERVED.isoformat()))
        return account_id

    def candidate(self, db, account_id, provider_id="unlock-id"):
        return db.execute("""
            INSERT INTO people (account_id, name, origin, apollo_person_id)
            VALUES (?, 'Sam Example', 'apollo', ?)
        """, (account_id, provider_id)).lastrowid

    def login(self, name):
        client = test_r108_credit_reporting.CreditReportingTest.login(self, name)
        self.assertEqual(client.get("/today").status_code, 200)
        return client

    def imported_candidate(self, db, account_id, provider_id, name, domain):
        db.execute(APOLLO_LEADS_SCHEMA)
        person_id = db.execute(
            "INSERT INTO people(account_id, name, origin) VALUES (?, ?, 'apollo')", (account_id, name)
        ).lastrowid
        db.execute("""
            INSERT INTO cvent_apollo_leads(apollo_id, person_id, legacy_company_id, company_domain, imported_at)
            VALUES (?, ?, 88, ?, ?)
        """, (provider_id, person_id, domain, OBSERVED.isoformat()))
        return person_id

    def test_saved_candidates_at_50_can_be_unlocked_individually_without_search(self):
        self.app.config["APOLLO_ALLOW_PAID"] = True
        with closing(connect(self.database)) as db, transaction(db):
            settings = SqlGrowthStore(db)
            rules = settings.rules()
            rules["scoring_enabled"] = True
            settings.save_rules(rules)
            target = self.qualified(db, "saved-members")
            db.execute("UPDATE qualifications SET score = 50 WHERE account_id = ?", (target,))
            people = [self.imported_candidate(db, target, f"saved-{i}", name, "team.saved-members.example")
                      for i, name in enumerate(("Avery Ex***e", "Bailey", "Casey", "Devon"))]
        seller = self.login("riya")
        page = seller.get(f"/accounts/{target}").data.decode()
        contacts = page.split('id="contacts-heading"', 1)[1].split("</section>", 1)[0]
        self.assertEqual(contacts.count('name="person_id"'), 4)
        self.assertNotIn("Find contacts with Apollo", page)
        self.assertIn("Find contacts with Apollo", self.login("manager").get(f"/accounts/{target}").data.decode())
        self.assertEqual(self.submit(seller, target).status_code, 403)
        self.provider.assert_not_called()
        self.provider.return_value = {"credits": 1, "name": "Avery Example", "email": "avery@saved-members.example",
                                      "email_verified": True}
        self.assertEqual(self.submit(seller, target, person_id=people[0]).status_code, 303)
        self.assertEqual(self.submit(seller, target, person_id=people[0]).status_code, 303)
        self.provider.assert_called_once()
        self.assertEqual(self.provider.call_args.args[0]["apollo_person_id"], "saved-0")
        page = seller.get(f"/accounts/{target}").data.decode()
        self.assertIn("Avery Example", page)
        self.assertNotIn("Avery Ex***e", page)
        self.assertIn("Unlock Bailey", page)
        with closing(connect(self.database)) as db:
            rows = db.execute("SELECT id, unlocked FROM people WHERE account_id = ? ORDER BY id", (target,)).fetchall()
            self.assertEqual([tuple(row) for row in rows], list(zip(people, (1, 0, 0, 0))))
            self.assertEqual([tuple(row) for row in db.execute("SELECT person_id, credits FROM credit_ledger")],
                             [(people[0], 1)])

    def test_unverified_or_duplicate_identity_and_dnc_cannot_unlock(self):
        self.app.config["APOLLO_ALLOW_PAID"] = True
        with closing(connect(self.database)) as db, transaction(db):
            target = self.qualified(db, "identity-check")
            peer = self.qualified(db, "other-identity")
            wrong = self.imported_candidate(db, target, "wrong", "Wrong employer", "elsewhere.example")
            conflict = self.imported_candidate(db, target, "historical", "Conflicting identity", "identity-check.example")
            db.execute("UPDATE people SET apollo_person_id = 'different' WHERE id = ?", (conflict,))
            duplicate = self.imported_candidate(db, target, "duplicated", "Duplicate", "identity-check.example")
            db.execute("UPDATE people SET apollo_person_id = '' WHERE id = ?", (duplicate,))
            self.candidate(db, peer, "duplicated")
            dnc = self.imported_candidate(db, target, "dnc", "Restricted candidate", "identity-check.example")
            db.execute("UPDATE people SET do_not_contact = 1 WHERE id = ?", (dnc,))
        seller = self.login("riya")
        page = seller.get(f"/accounts/{target}?show_suppressed=1").data.decode()
        self.assertIn("No verified Apollo match", page)
        for person_id in (wrong, conflict, duplicate, dnc):
            self.assertNotIn(f'name="person_id" value="{person_id}"', page)
            self.assertEqual(self.submit(seller, target, person_id=person_id).status_code, 409)
        self.provider.assert_not_called()

    def test_search_keeps_distinct_people_and_reuses_exact_imported_match(self):
        with closing(connect(self.database)) as db, transaction(db):
            target = self.qualified(db, "search-page")
            imported = self.imported_candidate(db, target, "saved", "Saved Name", "search-page.example")
            stale = self.candidate(db, target, "deleted")
            db.execute("UPDATE people SET deleted_at = ? WHERE id = ?", (OBSERVED.isoformat(), stale))
            dnc = self.imported_candidate(db, target, "dnc", "Restricted", "search-page.example")
            db.execute("UPDATE people SET do_not_contact = 1 WHERE id = ?", (dnc,))
        def hit(identifier):
            return {"apollo_person_id": identifier, "name": "Shared Name", "title": "Head of Events"}
        self.provider.return_value = {"credits": 0, "candidates": [
            hit(i) for i in ("saved", "new", "new", "last", "deleted", "dnc")]}
        seller = self.login("riya")
        for _ in range(2):
            self.assertEqual(self.submit(seller, target).status_code, 303)
        self.provider.assert_called_once()
        page = seller.get(f"/accounts/{target}").data.decode()
        self.assertIn("Contact search complete", page)
        self.assertNotIn("Find contacts with Apollo", page)
        with closing(connect(self.database)) as db:
            rows = db.execute("""SELECT id, name, apollo_person_id, unlocked FROM people WHERE account_id = ?
                                 AND deleted_at IS NULL ORDER BY id""", (target,)).fetchall()
            self.assertEqual([r["apollo_person_id"] for r in rows], ["saved", None, "new", "last"])
            self.assertEqual((rows[0]["id"], rows[0]["name"]), (imported, "Saved Name"))
            self.assertFalse(any(r["unlocked"] for r in rows))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)

    def test_reveal_preserves_manual_name_complete_name_and_missing_full_name(self):
        self.app.config["APOLLO_ALLOW_PAID"] = True
        with closing(connect(self.database)) as db, transaction(db):
            target = self.qualified(db, "name-policy")
            people = [self.candidate(db, target, f"name-{i}") for i in range(3)]
            names = ["Chosen", "Complete Name", "Partial Na***e"]
            for person_id, name in zip(people, names):
                db.execute("UPDATE people SET name = ? WHERE id = ?", (name, person_id))
            admin = db.execute("SELECT id FROM users WHERE role = 'admin'").fetchone()[0]
            audit(db, admin, target, "contact_edit", {"person_id": people[0], "fields": ["name"]}, OBSERVED)
        seller = self.login("riya")
        for i, person_id in enumerate(people):
            self.provider.return_value = {"credits": 1, "email": f"fixture{i}@name-policy.example",
                                          "email_verified": True}
            if i < 2:
                self.provider.return_value["name"] = "Provider Name"
            self.assertEqual(self.submit(seller, target, person_id=person_id).status_code, 303)
        with closing(connect(self.database)) as db:
            self.assertEqual([tuple(r) for r in db.execute(
                "SELECT name, unlocked FROM people WHERE account_id = ? ORDER BY id", (target,)
            )], [(n, 1) for n in names])
        self.assertIn("Full name unavailable in saved details", seller.get(f"/accounts/{target}").data.decode())

    def test_change_of_employer_during_paid_request_rejects_publication_and_repeat(self):
        self.app.config["APOLLO_ALLOW_PAID"] = True
        with closing(connect(self.database)) as db, transaction(db):
            target = self.qualified(db, "changed-employer")
            person_id = self.imported_candidate(db, target, "employee", "Avery", "changed-employer.example")

        def employer_changed(job, *, idempotency_key):
            with closing(connect(self.database)) as db, transaction(db):
                db.execute("UPDATE cvent_apollo_leads SET company_domain = 'another.example' WHERE person_id = ?",
                           (person_id,))
            return {"credits": 1, "email": "fixture@changed-employer.example", "email_verified": True,
                    "name": "Avery Example"}

        self.provider.side_effect = employer_changed
        seller = self.login("riya")
        self.assertEqual(self.submit(seller, target, person_id=person_id).status_code, 303)
        self.assertEqual(self.submit(seller, target, person_id=person_id).status_code, 409)
        self.provider.assert_called_once()
        with closing(connect(self.database)) as db:
            person = SqlGrowthStore(db).person(target, person_id)
            self.assertFalse(person["unlocked"] or person["email"])
            self.assertEqual(person["name"], "Avery")
            self.assertEqual(db.execute("SELECT state FROM credit_jobs").fetchone()[0], "blocked")
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 1)

    def test_worker_cannot_substitute_a_changed_imported_id_after_reservation(self):
        with closing(connect(self.database)) as db:
            store = SqlGrowthStore(db)
            with transaction(db):
                target = self.qualified(db, "pending-identity")
                person_id = self.imported_candidate(db, target, "selected", "Avery", "pending-identity.example")
                db.execute("UPDATE people SET apollo_person_id = '' WHERE id = ?", (person_id,))
                actor = db.execute("SELECT * FROM users WHERE email = 'riya@example.test'").fetchone()
                account = store.account(target, OBSERVED.date().isoformat())
                self.assertTrue(request_enrichment(store, account, person_id, actor, observed=OBSERVED))
            with transaction(db):
                db.execute("UPDATE cvent_apollo_leads SET apollo_id = 'different' WHERE person_id = ?", (person_id,))
            job = enrich_next(store, self.provider, clock=lambda: OBSERVED)
            self.assertEqual(store.credit_job(job)["state"], "blocked")
            self.assertFalse(store.person(target, person_id)["unlocked"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 0)
        self.provider.assert_not_called()

    def test_unverified_result_keeps_candidate_locked_explains_outcome_and_counts_confirmed_charge_once(self):
        self.app.config["APOLLO_ALLOW_PAID"] = True
        with closing(connect(self.database)) as db, transaction(db):
            target = self.qualified(db, "no-verified-email")
            person_id = self.candidate(db, target)
        self.provider.return_value = {"credits": 1, "email": "unconfirmed@no-verified-email.example",
                                      "email_verified": False, "name": "Unconfirmed Name"}
        seller = self.login("riya")
        for _ in range(2):
            self.assertEqual(self.submit(seller, target, person_id=person_id).status_code, 303)
        self.provider.assert_called_once()
        page = seller.get(f"/accounts/{target}").data.decode()
        contacts = page.split('id="contacts-heading"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Apollo returned no verified company email.", contacts)
        self.assertNotIn("Unlock Sam Example", contacts)
        self.assertNotIn("unconfirmed@no-verified-email.example", page)
        with closing(connect(self.database)) as db:
            self.assertFalse(SqlGrowthStore(db).person(target, person_id)["unlocked"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0], 1)

    def submit(self, client, account_id, **fields):
        return self.post(client, f"/accounts/{account_id}/enrich", **fields)

    def post(self, client, path, **fields):
        with client.session_transaction() as session:
            token = session["csrf"]
        return client.post(path, data={"csrf_token": token, **fields})

    def test_search_completes_only_submitted_job_and_posts_no_credits(self):
        with closing(connect(self.database)) as db, transaction(db):
            store = SqlGrowthStore(db)
            actor = db.execute("SELECT * FROM users WHERE role = 'manager'").fetchone()
            unrelated_search = self.qualified(db, "other-search")
            unrelated_paid = self.qualified(db, "other-paid")
            for account_id, person_id in ((unrelated_search, None), (unrelated_paid, self.candidate(db, unrelated_paid))):
                account = store.account(account_id, OBSERVED.date().isoformat())
                self.assertTrue(request_enrichment(store, account, person_id, actor, observed=OBSERVED))
            target = self.qualified(db, "selected-search")
        seller = self.login("riya")
        self.assertTrue(b"Find contacts with Apollo" in seller.get(f"/accounts/{target}").data)
        self.assertEqual(self.submit(seller, target).status_code, 303)
        self.assertEqual(self.submit(seller, target).status_code, 303)
        self.provider.assert_called_once()
        self.assertEqual(self.provider.call_args.args[0]["account_id"], target)
        self.assertTrue(b"People search - Done" in seller.get(f"/accounts/{target}").data)
        with closing(connect(self.database)) as db:
            rows = db.execute("SELECT account_id, action, state FROM credit_jobs ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in rows], [
                (unrelated_search, "people_search", "queued"), (unrelated_paid, "email_unlock", "queued"),
                (target, "people_search", "done"),
            ])
            self.assertEqual(db.execute("SELECT count(*) FROM credit_ledger").fetchone()[0], 0)

    def test_empty_association_search_can_be_repeated_once(self):
        with closing(connect(self.database)) as db, transaction(db):
            account_id = self.qualified(db, "association-search")
            db.execute("UPDATE accounts SET organization_type = 'Association' WHERE id = ?", (account_id,))
        self.provider.side_effect = [{"credits": 0}, self.provider.return_value]
        seller = self.login("riya")
        self.assertEqual(self.submit(self.login("admin"), account_id).status_code, 303)
        with closing(connect(self.database)) as db:
            previous = db.execute("SELECT id, error FROM credit_jobs WHERE account_id = ?", (account_id,)).fetchone()
        page = seller.get(f"/accounts/{account_id}").data.decode()
        self.assertIn("Search again with Apollo", page)
        self.assertRegex(page, rf'name="previous_search_id"\s+value="{previous["id"]}"')
        self.assertTrue({"Executive Director", "Director of Meetings"} <= set(self.provider.call_args.args[0]["titles"]))

        fields = {"previous_search_id": previous["id"]}
        self.assertEqual(self.submit(seller, account_id, **fields).status_code, 303)
        self.assertTrue(self.submit(seller, account_id, **fields).status_code in {303, 409})
        self.assertEqual(self.provider.call_count, 2)
        page = seller.get(f"/accounts/{account_id}").data.decode()
        self.assertIn("Sam Example", page)
        self.assertNotIn("Search again with Apollo", page)
        with closing(connect(self.database)) as db:
            jobs = db.execute("SELECT id, state, error FROM credit_jobs WHERE account_id = ? ORDER BY id", (account_id,)).fetchall()
            self.assertEqual(len(jobs), 2)
            self.assertEqual(tuple(jobs[0]), (previous["id"], "done", previous["error"]))
            self.assertEqual(jobs[1]["state"], "done")
            roles = db.execute("""
                SELECT u.role FROM credit_jobs j JOIN users u ON u.id = j.actor_id
                WHERE j.account_id = ? ORDER BY j.id
            """, (account_id,)).fetchall()
            self.assertEqual([row["role"] for row in roles], ["admin", "sdr"])
            self.assertEqual(db.execute("SELECT count(*) FROM credit_ledger").fetchone()[0], 0)

    def test_unknown_type_search_uses_multiple_corporate_titles(self):
        with closing(connect(self.database)) as db, transaction(db):
            account_id = self.qualified(db, "unknown-type-search")
        self.assertEqual(self.submit(self.login("riya"), account_id).status_code, 303)
        self.provider.assert_called_once()
        titles = set(self.provider.call_args.args[0]["titles"])
        self.assertTrue({"CMO", "Head of Events", "Head of Field Marketing"} <= titles)
        self.assertNotIn("Event Lead", titles)

    def test_stale_empty_result_cannot_repeat_newer_empty_search(self):
        with closing(connect(self.database)) as db, transaction(db):
            account_id = self.qualified(db, "repeated-empty-search")
        self.provider.return_value = {"credits": 0}
        seller = self.login("riya")
        self.assertEqual(self.submit(seller, account_id).status_code, 303)
        with closing(connect(self.database)) as db:
            first_id = db.execute("SELECT id FROM credit_jobs WHERE account_id = ?", (account_id,)).fetchone()[0]
        self.assertEqual(self.submit(seller, account_id, previous_search_id=first_id).status_code, 303)
        self.assertTrue(self.submit(seller, account_id, previous_search_id=first_id).status_code in {303, 409})
        self.assertEqual(self.provider.call_count, 2)
        with closing(connect(self.database)) as db:
            jobs = db.execute("SELECT id, state FROM credit_jobs WHERE account_id = ? ORDER BY id", (account_id,)).fetchall()
            self.assertEqual([row["state"] for row in jobs], ["done", "done"])
            self.assertEqual(db.execute("SELECT count(*) FROM credit_ledger").fetchone()[0], 0)
        page = seller.get(f"/accounts/{account_id}").data.decode()
        self.assertRegex(page, rf'name="previous_search_id"\s+value="{jobs[1]["id"]}"')

    def test_paid_unlock_requires_opt_in_and_posts_confirmed_charge_once(self):
        with closing(connect(self.database)) as db, transaction(db):
            account_id = self.qualified(db, "allowed-unlock")
            person_id = self.candidate(db, account_id)
            db.execute("UPDATE people SET status = 'replied', outreach_status = 'replied' WHERE id = ?", (person_id,))
        seller = self.login("riya")
        self.assertFalse(b"Unlock Sam Example" in seller.get(f"/accounts/{account_id}").data)
        self.assertEqual(self.submit(seller, account_id, person_id=person_id).status_code, 403)
        self.provider.assert_not_called()
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM credit_jobs").fetchone()[0], 0)

        self.app.config["APOLLO_ALLOW_PAID"] = True
        self.provider.return_value = {
            "credits": "0.375", "email": "sam@allowed-unlock.example", "email_verified": True,
        }
        self.assertTrue(b"Unlock Sam Example" in seller.get(f"/accounts/{account_id}").data)
        self.assertEqual(self.submit(seller, account_id, person_id=person_id).status_code, 303)
        self.assertEqual(self.submit(seller, account_id, person_id=person_id).status_code, 303)
        self.provider.assert_called_once()
        self.assertEqual(self.provider.call_args.args[0]["apollo_person_id"], "unlock-id")
        with closing(connect(self.database)) as db:
            postings = db.execute("SELECT account_id, person_id, source, credits FROM credit_ledger").fetchall()
            self.assertEqual(len(postings), 1)
            posting = postings[0]
            self.assertEqual((posting["account_id"], posting["person_id"], posting["source"]),
                             (account_id, person_id, "apollo"))
            self.assertEqual(Decimal(str(posting["credits"])), Decimal("0.375"))
            candidate = SqlGrowthStore(db).person(account_id, person_id)
            self.assertEqual(candidate["email"], "sam@allowed-unlock.example")
            self.assertTrue(candidate["email_verified"])
            self.assertEqual(candidate["outreach_status"], "replied")

    def test_peer_account_and_suppression_block_provider_calls(self):
        with closing(connect(self.database)) as db, transaction(db):
            private_account = self.qualified(db, "private-company")
            suppressed = self.qualified(db, "suppressed-company")
            admin_id = db.execute("SELECT id FROM users WHERE role = 'admin'").fetchone()[0]
            save_suppression_rule(db, "domain", "suppressed-company.example", "opt_out", admin_id, OBSERVED,
                                  source="manual", reason_note="")
        self.assertEqual(self.submit(self.login("jordan"), private_account).status_code, 403)
        self.assertEqual(self.submit(self.login("riya"), suppressed).status_code, 409)
        self.provider.assert_not_called()
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM credit_jobs").fetchone()[0], 0)

    def test_queued_search_is_resumed_only_by_the_requester(self):
        with closing(connect(self.database)) as db, transaction(db):
            account_id = self.qualified(db, "queued-company")
            store = SqlGrowthStore(db)
            actor = db.execute("SELECT * FROM users WHERE email = 'riya@example.test'").fetchone()
            account = store.account(account_id, OBSERVED.date().isoformat())
            self.assertTrue(request_enrichment(store, account, None, actor, observed=OBSERVED))
        self.assertEqual(self.submit(self.login("manager"), account_id).status_code, 303)
        self.provider.assert_not_called()
        self.assertEqual(self.submit(self.login("riya"), account_id).status_code, 303)
        self.provider.assert_called_once()
        with closing(connect(self.database)) as db:
            self.assertEqual([row["state"] for row in db.execute("SELECT state FROM credit_jobs")], ["done"])

    def test_missing_apollo_key_hides_search_and_prevents_queueing(self):
        with closing(connect(self.database)) as db, transaction(db):
            account_id = self.qualified(db, "missing-key")
        self.app.config["APOLLO_PROVIDER"] = None
        seller = self.login("riya")
        page = seller.get(f"/accounts/{account_id}").data
        self.assertTrue(b"Apollo needs to be configured for this CRM" in page)
        self.assertFalse(b"Find contacts with Apollo" in page)
        self.assertEqual(self.submit(seller, account_id).status_code, 503)
        with closing(connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM credit_jobs").fetchone()[0], 0)

    def test_operations_retry_dispatches_the_failed_free_job_only(self):
        with closing(connect(self.database)) as db, transaction(db):
            store = SqlGrowthStore(db)
            actor = db.execute("SELECT * FROM users WHERE role = 'manager'").fetchone()
            untouched = self.qualified(db, "old-paid-retry")
            person_id = self.candidate(db, untouched)
            account = store.account(untouched, OBSERVED.date().isoformat())
            self.assertTrue(request_enrichment(store, account, person_id, actor, observed=OBSERVED))
            account_id = self.qualified(db, "failed-free-retry")
        self.provider.side_effect = [TimeoutError, self.provider.return_value]
        self.assertEqual(self.submit(self.login("riya"), account_id).status_code, 303)
        with closing(connect(self.database)) as db:
            failed = db.execute("SELECT id, state FROM credit_jobs WHERE account_id = ?", (account_id,)).fetchone()
            self.assertEqual(failed["state"], "failed")
        admin = self.login("admin")
        retry_path = f"/operations/credits/{failed['id']}/retry"
        self.assertTrue(retry_path.encode() in admin.get("/operations").data)
        self.assertEqual(self.post(admin, retry_path).status_code, 303)
        self.assertEqual(self.provider.call_count, 2)
        self.assertEqual([call.args[0]["id"] for call in self.provider.call_args_list], [failed["id"]] * 2)
        with closing(connect(self.database)) as db:
            rows = db.execute("SELECT account_id, state FROM credit_jobs ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in rows], [(untouched, "queued"), (account_id, "done")])
            self.assertEqual(db.execute("SELECT count(*) FROM credit_ledger").fetchone()[0], 0)

    def test_uncertain_unlock_cannot_send_again_on_repeat(self):
        with closing(connect(self.database)) as db, transaction(db):
            account_id = self.qualified(db, "uncertain-unlock")
            person_id = self.candidate(db, account_id)
        self.app.config["APOLLO_ALLOW_PAID"] = True
        self.provider.side_effect = TimeoutError
        seller = self.login("riya")
        self.assertEqual(self.submit(seller, account_id, person_id=person_id).status_code, 303)
        self.assertEqual(self.submit(seller, account_id, person_id=person_id).status_code, 303)
        self.provider.assert_called_once()
        with closing(connect(self.database)) as db:
            jobs = db.execute("SELECT state, reconciliation_required FROM credit_jobs").fetchall()
            self.assertEqual([tuple(row) for row in jobs], [("failed", 1)])
            self.assertEqual(db.execute("SELECT count(*) FROM credit_ledger").fetchone()[0], 0)


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL tests.")
class PostgresApolloUiTest(PostgresDatabase, ApolloUiTest):
    pass
