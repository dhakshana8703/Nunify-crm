"""Focused tests for R5-05 solid reporting defaults and Admin Overview."""

import csv
import io
import unittest
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from account_export_ops import _csv_cell
from app import create_app
from crm_core.reporting import (
    aggregate_deal_values,
    credits_per_positive,
    csv_decimal,
    csv_percent,
    format_decimal,
    format_percent,
    parse_deal_amount,
    positives_per_100,
    render_csv,
    rolling_windows,
    stage_conversion,
    validate_breakdown,
    validate_date_range,
)
from crm_store import connect
from reporting_store import SqlReportingStore
from workflow_store import DEMO_PASSWORD, transaction


class ReportingCoreTest(unittest.TestCase):
    def test_zero_denominator_returns_none_dash_and_blank_never_zero_percent(self):
        self.assertIsNone(stage_conversion(5, 0))
        self.assertEqual(format_percent(stage_conversion(5, 0)), "-")
        self.assertEqual(csv_percent(stage_conversion(5, 0)), "")
        self.assertIsNone(credits_per_positive(Decimal("12"), 0))
        self.assertEqual(format_decimal(credits_per_positive(Decimal("12"), 0)), "-")
        self.assertEqual(csv_decimal(credits_per_positive(Decimal("12"), 0)), "")
        self.assertIsNone(positives_per_100(3, 0))
        self.assertEqual(format_percent(stage_conversion(3, 8)), "37.5%")
        self.assertEqual(csv_percent(stage_conversion(3, 8)), "37.5%")
        self.assertEqual(positives_per_100(3, 12), Decimal("25"))

    def test_parse_deal_amount_handles_decimal_missing_and_invalid(self):
        self.assertEqual(parse_deal_amount("1234.50"), (Decimal("1234.50"), "ok"))
        self.assertEqual(parse_deal_amount("  "), (None, "missing"))
        self.assertEqual(parse_deal_amount(None), (None, "missing"))
        self.assertEqual(parse_deal_amount("NaN"), (None, "invalid"))
        self.assertEqual(parse_deal_amount("Infinity"), (None, "invalid"))
        self.assertEqual(parse_deal_amount("abc"), (None, "invalid"))
        self.assertEqual(parse_deal_amount(True), (None, "invalid"))

    def test_aggregate_deal_values_groups_by_currency_without_summing_across(self):
        rows = [
            {"outcome": "open", "amount": "1000.25", "currency": "usd"},
            {"outcome": "open", "amount": "250.75", "currency": "USD"},
            {"outcome": "won", "amount": "500.00", "currency": "USD"},
            {"outcome": "open", "amount": "80000", "currency": "INR"},
            {"outcome": "won", "amount": None, "currency": "INR"},
            {"outcome": "open", "amount": "bad-num", "currency": ""},
            {"outcome": "lost", "amount": "99999", "currency": "USD"},
        ]
        grouped = aggregate_deal_values(rows)
        self.assertEqual([row["currency"] for row in grouped], ["INR", "USD", "Unknown"])
        inr, usd, unknown = grouped
        self.assertEqual(inr["pipeline_total"], Decimal("80000"))
        self.assertEqual(inr["won_total"], Decimal("0"))
        self.assertEqual(inr["won_count"], 1)
        self.assertEqual(inr["missing_amount_count"], 1)
        self.assertEqual(usd["pipeline_total"], Decimal("1251.00"))
        self.assertEqual(usd["pipeline_count"], 2)
        self.assertEqual(usd["won_total"], Decimal("500.00"))
        self.assertEqual(usd["won_count"], 1)
        self.assertEqual(unknown["invalid_amount_count"], 1)
        self.assertEqual(unknown["pipeline_count"], 1)

    def test_validators_and_rolling_windows(self):
        self.assertEqual(validate_breakdown("region"), "region")
        with self.assertRaises(ValueError):
            validate_breakdown("invalid")
        start, end = validate_date_range("2026-12-01", "2026-12-27")
        self.assertEqual((start, end), (date(2026, 12, 1), date(2026, 12, 27)))
        with self.assertRaises(ValueError):
            validate_date_range("2026-12-28", "2026-12-01")
        windows = rolling_windows(date(2026, 12, 27))
        self.assertEqual(windows["last_7_days"], (date(2026, 12, 21), date(2026, 12, 27)))
        self.assertEqual(windows["last_30_days"], (date(2026, 11, 28), date(2026, 12, 27)))

    def test_render_csv_neutralizes_formulas(self):
        output = render_csv(["Name", "Formula"], [["=CMD()", "+1+1"]], _csv_cell)
        rows = list(csv.reader(io.StringIO(output)))
        self.assertEqual(rows, [["Name", "Formula"], ["'=CMD()", "'+1+1"]])


class ReportingIntegrationTest(unittest.TestCase):
    def setUp(self):
        base = Path("instance") / f"test-r505-{uuid4().hex}"
        base.mkdir(parents=True)
        self.test_dir = base
        self.database = base / "crm.sqlite3"
        self.app = create_app(self.database, demo=True)
        with closing(connect(self.database)) as db:
            self.users = {
                row["email"].split("@")[0]: row["id"]
                for row in db.execute("SELECT id, email FROM users")
            }
            with transaction(db):
                self._seed_fixture(db)

    def tearDown(self):
        for path in self.test_dir.iterdir():
            path.unlink()
        self.test_dir.rmdir()

    def _seed_fixture(self, db):
        admin_id = self.users["admin"]
        sdr_id = self.users["riya"]
        ae_id = self.users["ae"]
        self.acc_shared = db.execute(
            "INSERT INTO accounts(identity_key, name, domain) VALUES ('shared', 'Shared Org', 'shared.example.org')"
        ).lastrowid
        self.acc_formula = db.execute(
            "INSERT INTO accounts(identity_key, name, domain) VALUES ('formula', 'Formula Org', 'formula.example.org')"
        ).lastrowid
        self.acc_deleted = db.execute(
            "INSERT INTO accounts(identity_key, name, domain, deleted_at, deleted_by) "
            "VALUES ('deleted', 'Deleted Org', 'deleted.example.org', '2026-12-01T00:00:00+00:00', ?)",
            (admin_id,),
        ).lastrowid
        # Multi-source evidence for shared account + formula source slug
        db.execute(
            "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
            "VALUES ('cvent', 'c1', '', 'f', ?, '{}', '{}')",
            (self.acc_shared,),
        )
        db.execute(
            "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
            "VALUES ('directory', 'd1', '', 'f', ?, '{}', '{}')",
            (self.acc_shared,),
        )
        db.execute(
            "INSERT INTO ingest_sources(slug, name, adapter) VALUES ('=BAD()', 'Bad Formula Source', 'external')"
        )
        db.execute(
            "INSERT INTO imported_source_evidence(source_slug, external_id, account_id, source_url, observed_at, payload_json) "
            "VALUES ('=BAD()', 'f1', ?, '', '2026-12-01T00:00:00+00:00', '{}')",
            (self.acc_formula,),
        )
        db.execute(
            "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
            "VALUES ('cvent', 'del1', '', 'f', ?, '{}', '{}')",
            (self.acc_deleted,),
        )

        # Credits: offline excluded, adjustment separated, historical attributed
        db.execute(
            "INSERT INTO credit_ledger(user_id, account_id, action, credits, on_day, at, source, reference) "
            "VALUES (?, ?, 'email_unlock', 5, '2026-12-10', '2026-12-10T10:00:00+00:00', 'offline', NULL)",
            (sdr_id, self.acc_shared),
        )
        db.execute(
            "INSERT INTO credit_ledger(user_id, account_id, action, credits, on_day, at, source, reference) "
            "VALUES (?, ?, 'email_unlock', 2.5, '2026-12-10', '2026-12-10T10:00:00+00:00', 'historical', 'hist-1')",
            (sdr_id, self.acc_shared),
        )
        db.execute(
            "INSERT INTO credit_ledger(user_id, account_id, action, credits, on_day, at, source, reference) "
            "VALUES (NULL, NULL, 'opening_balance_adjustment', 10, '2026-12-01', '2026-12-01T00:00:00+00:00', 'adjustment', 'adj-1')"
        )

        # People
        p1 = db.execute(
            "INSERT INTO people(account_id, name, email, origin, unlocked, email_verified) "
            "VALUES (?, 'Alice', 'alice@shared.example.org', 'apollo', 1, 1)",
            (self.acc_shared,),
        ).lastrowid
        p2 = db.execute(
            "INSERT INTO people(account_id, name, email, origin, unlocked, email_verified) "
            "VALUES (?, 'Bob', 'bob@formula.example.org', 'apollo', 1, 1)",
            (self.acc_formula,),
        ).lastrowid
        p_del = db.execute(
            "INSERT INTO people(account_id, name, email, origin, unlocked, email_verified) "
            "VALUES (?, 'Gone', 'gone@deleted.example.org', 'apollo', 1, 1)",
            (self.acc_deleted,),
        ).lastrowid

        # Handoffs: p1 post-enrollment, p2 pre-enrollment, p_del on deleted account
        h1 = db.execute(
            "INSERT INTO handoffs(account_id, person_id, ae_id, requested_by, outcome, context, next_step, "
            "payload, idempotency_key, status, created_at) "
            "VALUES (?, ?, ?, ?, 'meeting_booked', 'ctx', 'next', '{}', 'k1', 'delivered', '2026-12-15T10:00:00+00:00')",
            (self.acc_shared, p1, ae_id, sdr_id),
        ).lastrowid
        h2 = db.execute(
            "INSERT INTO handoffs(account_id, person_id, ae_id, requested_by, outcome, context, next_step, "
            "payload, idempotency_key, status, created_at) "
            "VALUES (?, ?, ?, ?, 'demo_requested', 'ctx', 'next', '{}', 'k2', 'delivered', '2026-12-01T10:00:00+00:00')",
            (self.acc_formula, p2, ae_id, sdr_id),
        ).lastrowid
        h_del = db.execute(
            "INSERT INTO handoffs(account_id, person_id, ae_id, requested_by, outcome, context, next_step, "
            "payload, idempotency_key, status, created_at) "
            "VALUES (?, ?, ?, ?, 'meeting_booked', 'ctx', 'next', '{}', 'k3', 'delivered', '2026-12-15T10:00:00+00:00')",
            (self.acc_deleted, p_del, ae_id, sdr_id),
        ).lastrowid

        # HubSpot deal outcomes across currencies + deleted account excluded
        db.execute(
            "INSERT INTO handoff_deal_outcomes(handoff_id, portal_id, deal_id, deal_stage, amount, currency, outcome, synced_at) "
            "VALUES (?, 'p', 'd1', 'sql', '1000.50', 'USD', 'open', '2026-12-20T00:00:00+00:00')",
            (h1,),
        )
        db.execute(
            "INSERT INTO handoff_deal_outcomes(handoff_id, portal_id, deal_id, deal_stage, amount, currency, outcome, synced_at) "
            "VALUES (?, 'p', 'd2', 'closedwon', '50000', 'INR', 'won', '2026-12-20T00:00:00+00:00')",
            (h2,),
        )
        db.execute(
            "INSERT INTO handoff_deal_outcomes(handoff_id, portal_id, deal_id, deal_stage, amount, currency, outcome, synced_at) "
            "VALUES (?, 'p', 'd3', 'closedwon', '9999', 'USD', 'won', '2026-12-20T00:00:00+00:00')",
            (h_del,),
        )

        # Campaign + members + duplicate webhook events + distinct bounce vs unsubscribe
        camp_id = db.execute(
            "INSERT INTO campaigns(name, created_by, created_at, channel, status) "
            "VALUES ('=Camp Test', ?, '2026-12-05T00:00:00+00:00', 'email', 'active')",
            (admin_id,),
        ).lastrowid
        m1 = db.execute(
            "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) "
            "VALUES (?, ?, ?, '2026-12-10T00:00:00+00:00', 'active')",
            (camp_id, p1, admin_id),
        ).lastrowid
        m2 = db.execute(
            "INSERT INTO campaign_members(campaign_id, person_id, added_by, added_at, status) "
            "VALUES (?, ?, ?, '2026-12-10T00:00:00+00:00', 'paused')",
            (camp_id, p2, admin_id),
        ).lastrowid
        # Duplicate events for m1: 2 sent, 3 replied -> must count as 1 member sent, 1 member replied
        for idx, etype in enumerate(("sent", "sent", "replied", "replied", "replied")):
            db.execute(
                "INSERT INTO sequence_events(id, member_id, event_type, payload_hash, occurred_at, received_at) "
                "VALUES (?, ?, ?, ?, '2026-12-12T00:00:00+00:00', '2026-12-12T00:00:00+00:00')",
                (f"ev-m1-{idx}", m1, etype, f"hash-{idx}"),
            )
        # m2 has both bounced and unsubscribed events -> distinct 1 bounce, 1 unsubscribed
        db.execute(
            "INSERT INTO sequence_events(id, member_id, event_type, payload_hash, occurred_at, received_at) "
            "VALUES ('ev-m2-b', ?, 'bounced', 'hb', '2026-12-12T00:00:00+00:00', '2026-12-12T00:00:00+00:00')",
            (m2,),
        )
        db.execute(
            "INSERT INTO sequence_events(id, member_id, event_type, payload_hash, occurred_at, received_at) "
            "VALUES ('ev-m2-u', ?, 'unsubscribed', 'hu', '2026-12-12T00:00:00+00:00', '2026-12-12T00:00:00+00:00')",
            (m2,),
        )

    def _login(self, actor):
        client = self.app.test_client()
        client.get("/login")
        with client.session_transaction() as session:
            token = session["csrf"]
        res = client.post("/login", data={
            "csrf_token": token,
            "email": f"{actor}@example.test",
            "password": DEMO_PASSWORD,
        })
        self.assertEqual(res.status_code, 303)
        self.assertEqual(client.get("/handoffs" if actor == "ae" else "/today").status_code, 200)
        return client, self._csrf(client)

    def _csrf(self, client):
        with client.session_transaction() as session:
            return session["csrf"]

    def test_store_projections_dedupe_and_separate_metrics(self):
        with closing(connect(self.database, read_only=True)) as db:
            store = SqlReportingStore(db)
            credits = store.credit_summary()
            self.assertEqual(credits["attributed_total"], Decimal("2.5"))
            self.assertEqual(credits["adjustment_total"], Decimal("10"))
            self.assertEqual(credits["grand_total"], Decimal("12.5"))

            currency_rows = store.deal_currency_rows()
            self.assertEqual([r["currency"] for r in currency_rows], ["INR", "USD"])
            self.assertEqual(currency_rows[0]["won_total"], Decimal("50000"))
            self.assertEqual(currency_rows[1]["pipeline_total"], Decimal("1000.50"))
            self.assertEqual(currency_rows[1]["won_total"], Decimal("0"))

            campaigns = store.campaign_member_summary()
            self.assertEqual(len(campaigns), 1)
            camp = campaigns[0]
            self.assertEqual(camp["members"], 2)
            self.assertEqual(camp["sent"], 1)
            self.assertEqual(camp["replies"], 1)
            self.assertEqual(camp["positives"], 1)  # m1 post-enrollment only; m2 was pre-enrollment
            self.assertEqual(camp["bounces"], 1)
            self.assertEqual(camp["unsubscribed"], 1)

            sources = {row["source_name"]: row for row in store.source_overlap_rows()}
            self.assertEqual(sources["cvent"]["accounts"], 1)  # deleted account excluded
            self.assertEqual(sources["directory"]["accounts"], 1)  # shared account appears in both
            self.assertEqual(sources["cvent"]["credits"], Decimal("2.5"))
            self.assertEqual(sources["directory"]["credits"], Decimal("2.5"))
            self.assertEqual(sources["=BAD()"]["credits_per_positive"], Decimal("0"))

    def test_overview_and_exports_enforce_admin_csrf_and_audit(self):
        anonymous = self.app.test_client()
        self.assertEqual(anonymous.get("/overview").status_code, 302)
        for role in ("manager", "riya", "ae"):
            client, _ = self._login(role)
            self.assertEqual(client.get("/overview").status_code, 403)
            self.assertEqual(
                client.post("/overview/export/campaigns", headers={"X-CSRF-Token": self._csrf(client)}).status_code,
                403,
            )

        admin, _ = self._login("admin")
        csrf = self._csrf(admin)
        page = admin.get("/overview")
        self.assertEqual(page.status_code, 200)
        body = page.get_data(as_text=True)
        self.assertIn("Credit ledger totals", body)
        self.assertIn("HubSpot deal values by currency", body)
        self.assertIn("Campaign summary (unique members)", body)
        self.assertIn("Source overlap summary", body)
        self.assertIn("Pending product decisions", body)
        self.assertIn("INR", body)
        self.assertIn("USD", body)
        self.assertNotIn("\u2014", body)  # hyphens only in UI copy

        # Missing CSRF rejected
        self.assertEqual(admin.post("/overview/export/campaigns").status_code, 400)
        # Unknown table returns 404
        self.assertEqual(admin.post("/overview/export/unknown", headers={"X-CSRF-Token": csrf}).status_code, 404)

        # Export campaigns escapes formula and sets no-store + writes audit event
        resp = admin.post("/overview/export/campaigns", headers={"X-CSRF-Token": csrf})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        csv_rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
        self.assertEqual(csv_rows[1][0], "'=Camp Test")

        with closing(connect(self.database, read_only=True)) as db:
            audit_row = db.execute(
                "SELECT action, entity, entity_id FROM audit_log WHERE action = 'overview_report_export'"
            ).fetchone()
            self.assertIsNotNone(audit_row)
            self.assertEqual((audit_row["entity"], audit_row["entity_id"]), ("export", "overview:campaigns"))

        audit_page = admin.get("/audit-log")
        self.assertEqual(audit_page.status_code, 200)
        self.assertIn("Exported 1 campaign summary row.", audit_page.get_data(as_text=True))

    def test_funnel_breakdowns_date_filter_rep_table_rates_and_exports(self):
        admin, _ = self._login("admin")
        csrf = self._csrf(admin)

        # Invalid breakdown or reversed date range returns 400.
        self.assertEqual(admin.get("/overview?breakdown=invalid").status_code, 400)
        self.assertEqual(admin.get("/overview?start_date=2026-12-31&end_date=2026-12-01").status_code, 400)

        # Exercise all 6 breakdowns on /overview.
        for key in ("source", "organization_type", "platform", "play", "rep", "region"):
            res = admin.get(f"/overview?breakdown={key}")
            self.assertEqual(res.status_code, 200, key)
            body = res.get_data(as_text=True)
            self.assertIn("Funnel by", body)
            self.assertIn("Rep performance", body)
            self.assertIn("Reply rate", body)
            self.assertIn("Positive rate", body)
            self.assertNotIn("\u2014", body)

        # Campaign rates use sent denominator (1 reply / 1 sent = 100.0%).
        with closing(connect(self.database, read_only=True)) as db:
            camp = SqlReportingStore(db).campaign_member_summary()[0]
            self.assertEqual(camp["reply_rate"], Decimal("1"))
            self.assertEqual(camp["positive_rate"], Decimal("1"))
            # Future date range zeroes event-based credits & campaign events cleanly.
            future = SqlReportingStore(db).campaign_member_summary(
                start_date=date(2030, 1, 1), end_date=date(2030, 1, 31)
            )[0]
            self.assertEqual((future["sent"], future["replies"], future["positives"]), (0, 0, 0))
            self.assertIsNone(future["reply_rate"])
            self.assertIsNone(future["positive_rate"])

        # Export funnel CSV (audited with breakdown + date range) & reps CSV.
        f_resp = admin.post(
            "/overview/export/funnel",
            data={"breakdown": "platform", "start_date": "2026-01-01", "end_date": "2026-12-31"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(f_resp.status_code, 200)
        self.assertEqual(f_resp.headers.get("Cache-Control"), "no-store")
        f_rows = list(csv.reader(io.StringIO(f_resp.get_data(as_text=True))))
        self.assertEqual(f_rows[0][0], "Platform")
        self.assertIn("discovered", f_rows[0])
        self.assertIn("won", f_rows[0])
        self.assertIn("HubSpot pipeline (by currency)", f_rows[0])

        r_resp = admin.post(
            "/overview/export/reps",
            data={"start_date": "2026-01-01", "end_date": "2026-12-31"},
            headers={"X-CSRF-Token": csrf},
        )
        self.assertEqual(r_resp.status_code, 200)
        r_rows = list(csv.reader(io.StringIO(r_resp.get_data(as_text=True))))
        self.assertEqual(r_rows[0][:4], ["Rep", "Accounts owned", "Touches (7d)", "Touches (30d)"])

        with closing(connect(self.database, read_only=True)) as db:
            logged = {
                r["entity_id"]
                for r in db.execute("SELECT entity_id FROM audit_log WHERE action = 'overview_report_export'")
            }
            self.assertIn("overview:funnel", logged)
            self.assertIn("overview:reps", logged)

        # Non-admin denied on new exports too.
        manager, _ = self._login("manager")
        self.assertEqual(
            manager.post("/overview/export/funnel", headers={"X-CSRF-Token": self._csrf(manager)}).status_code,
            403,
        )
        self.assertEqual(
            manager.post("/overview/export/reps", headers={"X-CSRF-Token": self._csrf(manager)}).status_code,
            403,
        )

    def test_existing_source_report_export_escapes_formulas_and_sets_no_store(self):
        admin, _ = self._login("admin")
        resp = admin.post("/operations/source-report", headers={"X-CSRF-Token": self._csrf(admin)})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("Cache-Control"), "no-store")
        csv_rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
        source_names = [row[0] for row in csv_rows[1:]]
        self.assertIn("'=BAD()", source_names)
        self.assertNotIn("=BAD()", source_names)

    def test_def_r505_02_pending_source_review_and_funnel_isolation(self):
        # 1) Baseline: all source_records linked -> pending count is 0.
        with closing(connect(self.database, read_only=True)) as db:
            base_summary = SqlReportingStore(db).pending_review_summary()
            self.assertEqual(base_summary, {"total": 0, "by_source": []})

        # Seed a live account with no source record to confirm "No source" stays intact.
        with closing(connect(self.database)) as db, transaction(db):
            db.execute(
                "INSERT INTO accounts(identity_key, name, domain) VALUES ('nosrc', 'No Source Org', 'nosrc.example.org')"
            )
            before_funnel = {r["label"]: r["stage_counts"]["discovered"] for r in SqlReportingStore(db).funnel_rows("source")}
            self.assertEqual(before_funnel.get("No source"), 1)
            self.assertEqual(before_funnel.get("cvent"), 1)
            self.assertEqual(before_funnel.get("directory"), 1)

        # 2) One unlinked review record -> Overview & CSV return 200, pending total = 1.
        with closing(connect(self.database)) as db, transaction(db):
            db.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, review_reason, details_json, raw_json) "
                "VALUES ('cvent', 'unlinked-c1', 'https://web.cvent.com/event/u1', 'f', NULL, 'Missing domain', '{\"event_name\":\"Alpha Expo\"}', '{}')"
            )
        admin, csrf = self._login("admin")
        resp1 = admin.get("/overview")
        self.assertEqual(resp1.status_code, 200)
        html1 = resp1.get_data(as_text=True)
        self.assertIn("Source records awaiting review", html1)
        self.assertIn("These records require review before they can be linked to CRM companies.", html1)
        self.assertIn("Cvent", html1)
        self.assertIn('href="/review"', html1)

        f_csv = admin.post("/overview/export/funnel", data={"breakdown": "source"}, headers={"X-CSRF-Token": csrf})
        self.assertEqual(f_csv.status_code, 200)
        csv_rows = list(csv.reader(io.StringIO(f_csv.get_data(as_text=True))))
        by_label = {row[0]: row for row in csv_rows[1:]}
        self.assertEqual(int(by_label["No source"][1]), 1)
        self.assertEqual(int(by_label["cvent"][1]), 1)
        self.assertEqual(int(by_label["directory"][1]), 1)

        # 3) Multiple pending records across sources + two records referencing same potential company
        # 4) Plus one excluded/dismissed decision matching source_review_decisions (must NOT count as pending).
        with closing(connect(self.database)) as db, transaction(db):
            admin_id = self.users["admin"]
            db.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, review_reason, details_json, raw_json) "
                "VALUES ('cvent', 'unlinked-c2', 'https://web.cvent.com/event/u2', 'f', NULL, 'Needs review', '{\"event_name\":\"Alpha Expo 2\",\"organizer_company\":\"Same Co\"}', '{}')"
            )
            db.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, review_reason, details_json, raw_json) "
                "VALUES ('directory', 'unlinked-d1', 'https://dir.example/u1', 'f', NULL, 'Shared domain', '{\"name\":\"Same Co\"}', '{}')"
            )
            db.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, review_reason, details_json, raw_json) "
                "VALUES ('cvent', 'excluded-c3', 'https://web.cvent.com/event/ex3', 'f', NULL, 'Rejected duplicate', '{}', '{}')"
            )
            run_id = db.execute(
                "INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at) "
                "VALUES ('cvent', 'f', 'manual', 'partial', '2026-12-01T00:00:00+00:00')"
            ).lastrowid
            db.execute(
                "INSERT INTO source_run_rows(run_id, row_number, payload_json, result, detail, deleted_at) "
                "VALUES (?, 1, '{\"source_id\":\"excluded-c3\"}', 'review', 'Rejected', '2026-12-02T00:00:00+00:00')",
                (run_id,),
            )
            db.execute(
                "INSERT INTO source_review_decisions(decision_key, run_id, row_number, state, reason, evidence_url, account_id, actor_id, decided_at) "
                "VALUES ('cvent:excluded-c3', ?, 1, 'excluded', 'Not relevant', '', NULL, ?, '2026-12-02T00:00:00+00:00')",
                (run_id, admin_id),
            )

        with closing(connect(self.database, read_only=True)) as db:
            raw_null_count = db.execute("SELECT COUNT(*) FROM source_records WHERE account_id IS NULL").fetchone()[0]
            self.assertEqual(raw_null_count, 4)  # 3 pending + 1 excluded in source_review_decisions
            summary = SqlReportingStore(db).pending_review_summary()
            self.assertEqual(summary["total"], 3)
            self.assertEqual(
                [(r["source_slug"], r["source_name"], r["pending_count"]) for r in summary["by_source"]],
                [("cvent", "Cvent", 2), ("directory", "Directory of Associations", 1)],
            )
            self.assertEqual(summary["total"], sum(r["pending_count"] for r in summary["by_source"]))
            # Existing funnel counts remain untouched by pending records (and multi-source shared account intact).
            after_funnel = {r["label"]: r["stage_counts"]["discovered"] for r in SqlReportingStore(db).funnel_rows("source")}
            self.assertEqual(after_funnel, before_funnel)
            overlap = {r["source_name"]: r["accounts"] for r in SqlReportingStore(db).source_overlap_rows()}
            self.assertEqual(overlap["cvent"], 1)
            self.assertEqual(overlap["directory"], 1)

        # Also verify 'held' decision stays pending while 'excluded' does not.
        with closing(connect(self.database)) as db, transaction(db):
            admin_id = self.users["admin"]
            run_id = db.execute("SELECT id FROM source_runs WHERE source_slug = 'cvent' LIMIT 1").fetchone()[0]
            db.execute(
                "INSERT INTO source_run_rows(run_id, row_number, payload_json, result, detail) "
                "VALUES (?, 2, '{\"source_id\":\"unlinked-c2\"}', 'review', 'Held for research')",
                (run_id,),
            )
            db.execute(
                "INSERT INTO source_review_decisions(decision_key, run_id, row_number, state, reason, evidence_url, account_id, actor_id, decided_at) "
                "VALUES ('cvent:unlinked-c2', ?, 2, 'held', 'Researching organizer', '', NULL, ?, '2026-12-02T00:00:00+00:00')",
                (run_id, admin_id),
            )
            self.assertEqual(SqlReportingStore(db).pending_review_summary()["total"], 3)

        # Future date filter does NOT zero out current pending review backlog.
        resp_future = admin.get("/overview?start_date=2030-01-01&end_date=2030-01-31")
        self.assertEqual(resp_future.status_code, 200)
        html_future = resp_future.get_data(as_text=True)
        self.assertIn("Total pending records", html_future)
        self.assertIn("Directory of Associations", html_future)
        self.assertIn("3", html_future)

        # 5) Link one pending record -> pending count drops from 3 to 2 immediately.
        with closing(connect(self.database)) as db, transaction(db):
            db.execute(
                "UPDATE source_records SET account_id = ?, review_reason = NULL WHERE source = 'directory' AND source_id = 'unlinked-d1'",
                (self.acc_shared,),
            )
            updated_summary = SqlReportingStore(db).pending_review_summary()
            self.assertEqual(updated_summary["total"], 2)
            self.assertEqual(
                [(r["source_slug"], r["pending_count"]) for r in updated_summary["by_source"]],
                [("cvent", 2)],
            )

        # Non-admin RBAC unchanged.
        manager, _ = self._login("manager")
        self.assertEqual(manager.get("/overview").status_code, 403)

    def test_def_r505_02_query_failure_does_not_return_zero(self):
        from unittest.mock import MagicMock

        broken_db = MagicMock()
        broken_db.dialect = "sqlite"
        broken_db.execute.side_effect = RuntimeError("simulated database failure")
        with self.assertRaisesRegex(RuntimeError, "simulated database failure"):
            SqlReportingStore(broken_db).pending_review_summary()
