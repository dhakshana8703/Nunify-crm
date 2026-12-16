"""Stage 3 tests for creation-time classification, Apollo industry tie-breaking, and qualification signals."""

import io
import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from account_classification_store import SqlAccountClassificationStore, initialize_classification
from account_store import SqlAccountProfile
from apollo_name_import import import_saved_apollo_names
from apollo_provider import ApolloProvider
from app import create_app
from crm_core.growth import enrich_next, queue_enrichment
from crm_core.ingest import evaluate_intake, evaluate_saved
from crm_store import connect
from growth_store import SqlGrowthStore
from ingest_store import SourceStore
from test_postgres_pilot import PostgresDatabase, TEST_URL
from test_source_core import POLICY, event, listing
from workflow_store import transaction


OBSERVED = datetime(2026, 4, 20, 12, 0, tzinfo=timezone.utc)


def _cvent_row(domain, organizer, source_id, *, event_name="Annual Conference", organization_type=None):
    row = event(domain=domain, organizer=organizer, source_id=source_id)
    row["details"]["event_name"] = event_name
    if organization_type is not None:
        row["raw"]["organization_type"] = organization_type
    return row


def _directory_row(domain, name, source_id):
    return listing(domain=domain, name=name, source_id=source_id)


class ClassificationCreationAndApolloTest(unittest.TestCase):
    def _temp_dir(self):
        folder = Path(__file__).resolve().parents[1] / "instance" / f"r107-stage3-{uuid4().hex[:10]}"
        folder.mkdir(parents=True, exist_ok=True)
        self.addCleanup(shutil.rmtree, folder, True)
        return folder

    def database_target(self):
        return str(self._temp_dir() / "stage3.sqlite3")

    def test_creation_time_classification_across_cvent_directory_and_intake(self):
        target = self.database_target()
        create_app(target, demo=True)
        with closing(connect(target)) as conn:
            store = SourceStore(conn)
            classifier = SqlAccountClassificationStore(conn)
            with transaction(conn):
                admin_id = conn.execute("SELECT id FROM users WHERE email = 'admin@example.test'").fetchone()["id"]
                conn.execute("INSERT INTO ingest_sources(slug, name, adapter) VALUES ('upload_feed', 'Upload Feed', 'upload')")

                # 1. Cvent untyped .edu -> University
                self.assertEqual(evaluate_saved(store, "cvent", _cvent_row("stateu.edu", "State U Events", "cv-u"), POLICY, promote=True)[0], "imported")
                # 2. Cvent explicit Agency -> source:cvent
                self.assertEqual(evaluate_saved(store, "cvent", _cvent_row("explicit.com", "Plain Name", "cv-exp", organization_type="Agency"), POLICY, promote=True)[0], "imported")
                # 3. Cvent "Media Group" -> Organizer because Cvent source_records sets has_event_listings=True
                self.assertEqual(evaluate_saved(store, "cvent", _cvent_row("summitmedia.com", "Summit Media Group", "cv-mg"), POLICY, promote=True)[0], "imported")
                # 4. Directory -> Association (source:directory)
                self.assertEqual(evaluate_saved(store, "directory", _directory_row("guild.com", "Builders Group", "dir-1"), POLICY, promote=True)[0], "imported")
                # 5. Flat intake .org fallback -> Association pending
                self.assertEqual(evaluate_intake(store, "upload_feed", {"name": "Helpful Group", "domain": "helpful.org", "source_id": "up-1"})[0], "imported")
                # 6. Flat intake with og:site_name agency signal -> Agency
                self.assertEqual(evaluate_intake(store, "upload_feed", {"name": "Blue Ridge", "domain": "blueridge.com", "og:site_name": "Blue Ridge Productions", "source_id": "up-2"})[0], "imported")

                accounts_by_domain = {acc["domain"]: acc for acc in classifier.accounts()}
                self.assertEqual((accounts_by_domain["stateu.edu"]["organization_type"], accounts_by_domain["stateu.edu"]["type_rule"]),
                                 ("University", "tld:university"))
                self.assertEqual((accounts_by_domain["explicit.com"]["organization_type"], accounts_by_domain["explicit.com"]["type_rule"]),
                                 ("Agency", "source:cvent"))
                self.assertEqual((accounts_by_domain["summitmedia.com"]["organization_type"], accounts_by_domain["summitmedia.com"]["type_rule"]),
                                 ("Organizer", "keyword:organizer"))
                self.assertEqual((accounts_by_domain["guild.com"]["organization_type"], accounts_by_domain["guild.com"]["type_rule"]),
                                 ("Association", "source:directory"))
                self.assertEqual((accounts_by_domain["helpful.org"]["organization_type"], accounts_by_domain["helpful.org"]["type_rule"],
                                  accounts_by_domain["helpful.org"]["type_review_status"]),
                                 ("Association", "org_tld:association", "pending"))
                self.assertEqual((accounts_by_domain["blueridge.com"]["organization_type"], accounts_by_domain["blueridge.com"]["type_rule"]),
                                 ("Agency", "keyword:agency"))

                # Manual override survives subsequent evidence link
                manual_id = accounts_by_domain["blueridge.com"]["id"]
                SqlAccountProfile(conn).save_type(manual_id, admin_id, "Agency", "Corporate", OBSERVED)
                self.assertEqual(evaluate_intake(store, "upload_feed", {"name": "Blue Ridge", "domain": "blueridge.com", "og:site_name": "Blue Ridge Events", "source_id": "up-3"})[0], "imported")
                kept = classifier.account(manual_id)
                self.assertEqual((kept["organization_type"], kept["type_rule"]), ("Corporate", "manual"))

    def test_apollo_search_and_offline_cache_industry_tie_breaker_and_qualification_update(self):
        target = self.database_target()
        create_app(target, demo=True)
        cache_path = self._temp_dir() / "apollo_cache.sqlite3"
        with closing(sqlite3.connect(cache_path)) as cache:
            cache.execute("""
                CREATE TABLE apollo_org_cache (
                    domain TEXT PRIMARY KEY, org_id TEXT NOT NULL, name TEXT NOT NULL,
                    raw_json TEXT NOT NULL, cached_at TEXT NOT NULL
                )
            """)
            cache.execute("INSERT INTO apollo_org_cache VALUES (?, ?, ?, ?, ?)", (
                "cachedbiz.com", "60f1a2b3c4d5e6f7a8b9c0d1", "Cached Events Co",
                json.dumps({
                    "id": "60f1a2b3c4d5e6f7a8b9c0d1", "name": "Cached Events Co",
                    "primary_domain": "cachedbiz.com", "industry": "Nonprofit Organization Management",
                }),
                OBSERVED.isoformat(),
            ))
            cache.commit()

        with closing(connect(target)) as conn:
            growth = SqlGrowthStore(conn)
            classifier = SqlAccountClassificationStore(conn)
            with transaction(conn):
                admin = dict(conn.execute("SELECT id, role, active, timezone FROM users WHERE email = 'admin@example.test'").fetchone())
                conn.execute("INSERT INTO ingest_sources(slug, name, adapter) VALUES ('upload_feed', 'Upload Feed', 'upload')")
                ingest = SourceStore(conn)
                # Account 1: low-confidence fallback Corporate -> Apollo search industry upgrades to Association
                evaluate_intake(ingest, "upload_feed", {"name": "Northstar Global", "domain": "northstar.com", "source_id": "n-1"})
                # Account 2: Agency + Expo tie -> Apollo "Events Services" breaks tie to Agency
                evaluate_intake(ingest, "upload_feed", {"name": "Apex Events Expo", "domain": "apexevents.com", "source_id": "n-2"})
                # Account 3: Manual override protected from Apollo search industry
                evaluate_intake(ingest, "upload_feed", {"name": "Manual Protected", "domain": "manualprot.com", "source_id": "n-3"})
                # Account 4: Offline Apollo cache match -> Nonprofit Organization Management -> Association
                evaluate_intake(ingest, "upload_feed", {"name": "Cached Biz", "domain": "cachedbiz.com", "source_id": "n-4"})
                # Account 5: "Harbor Media Group" Corporate fallback -> qualification conference event upgrades to Organizer
                evaluate_intake(ingest, "upload_feed", {"name": "Harbor Media Group", "domain": "harbormedia.com", "source_id": "n-5"})

                by_domain = {acc["domain"]: acc for acc in classifier.accounts()}
                SqlAccountProfile(conn).save_type(by_domain["manualprot.com"]["id"], admin["id"], "Corporate", "Government", OBSERVED)

                for dom in ("northstar.com", "apexevents.com", "manualprot.com"):
                    acc = growth.account(by_domain[dom]["id"], OBSERVED.date().isoformat())
                    growth.save_qualification(acc["id"], 65, [{"label": "Event - Annual Summit", "points": 20}], OBSERVED)
                    queue_enrichment(growth, growth.account(acc["id"], OBSERVED.date().isoformat()), None, admin, observed=OBSERVED, manual_request=True)

            # Dispatch 3 search jobs with fake HTTP transport returning organization.industry
            bodies = [
                json.dumps({"people": [{"id": "p1", "first_name": "Alex", "last_name_obfuscated": "S***h",
                                         "title": "Head of Events",
                                         "organization": {"primary_domain": "northstar.com", "industry": "Nonprofit Organization Management"}}]}).encode(),
                json.dumps({"people": [{"id": "p2", "first_name": "Sam", "last_name_obfuscated": "L**",
                                         "title": "Head of Events",
                                         "organization": {"primary_domain": "apexevents.com", "industry": "Events Services"}}]}).encode(),
                json.dumps({"people": [{"id": "p3", "first_name": "Pat", "last_name_obfuscated": "K**",
                                         "title": "Head of Events",
                                         "organization": {"primary_domain": "manualprot.com", "industry": "Nonprofit Organization Management"}}]}).encode(),
            ]
            idx = {"i": 0}

            def fake_transport(request, timeout=None):
                resp = io.BytesIO(bodies[idx["i"]])
                idx["i"] += 1
                resp.status = 200
                return resp

            provider = ApolloProvider("test-key", transport=fake_transport)
            for _ in range(3):
                enrich_next(growth, provider, clock=lambda: OBSERVED)

            northstar = classifier.account(by_domain["northstar.com"]["id"])
            apex = classifier.account(by_domain["apexevents.com"]["id"])
            manual_acc = classifier.account(by_domain["manualprot.com"]["id"])

            self.assertEqual((northstar["organization_type"], northstar["type_rule"], northstar["apollo_industry"]),
                             ("Association", "industry:tie_breaker", "Nonprofit Organization Management"))
            self.assertEqual((apex["organization_type"], apex["type_rule"], apex["apollo_industry"]),
                             ("Agency", "industry:tie_breaker", "Events Services"))
            self.assertEqual((manual_acc["organization_type"], manual_acc["type_rule"], manual_acc["apollo_industry"]),
                             ("Government", "manual", "Nonprofit Organization Management"))

            # Offline cache import sets industry and reclassifies
            counts = import_saved_apollo_names(conn, cache_path, apply=True)
            self.assertEqual(counts["imported"], 1)
            cached = classifier.account(by_domain["cachedbiz.com"]["id"])
            self.assertEqual((cached["organization_type"], cached["type_rule"], cached["apollo_industry"]),
                             ("Association", "industry:tie_breaker", "Nonprofit Organization Management"))

            # Qualification event listing upgrades Media Group -> Organizer
            harbor_id = by_domain["harbormedia.com"]["id"]
            self.assertEqual(classifier.account(harbor_id)["organization_type"], "Corporate")
            with transaction(conn):
                growth.save_qualification(harbor_id, 55, [{"label": "Event - Annual Summit", "points": 20}], OBSERVED)
            harbor = classifier.account(harbor_id)
            self.assertEqual((harbor["organization_type"], harbor["type_rule"]), ("Organizer", "keyword:organizer"))


@unittest.skipUnless(TEST_URL, "Set CRM_TEST_POSTGRES_URL for disposable PostgreSQL.")
class PostgresClassificationCreationAndApolloTest(PostgresDatabase, ClassificationCreationAndApolloTest):
    pass


if __name__ == "__main__":
    unittest.main()
