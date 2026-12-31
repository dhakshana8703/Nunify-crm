"""Offline Microsoft Edge business demonstration for Global Scoring ON/OFF Policy.

Uses a disposable SQLite database, loopback Flask server (port 5098), and offline provider doubles.
Zero live Apollo, HubSpot, SMTP, or hosted DB traffic.
"""

import json
import logging
import shutil
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Thread

REPO = Path(__file__).resolve().parents[1]
PW_LIBS = Path(r"C:\Users\hp\.gemini\antigravity\brain\6476668d-0b2a-43b6-88ad-6cab16d82381\scratch\pw_libs")
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(PW_LIBS))

from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

from app import create_app
from crm_core.growth import (
    QUALIFICATION_BATCH_SIZE,
    enrich_next,
    run_qualification_batch,
    score_qualification,
)
from crm_store import connect
from growth_store import SqlGrowthStore
from workflow_store import DEMO_PASSWORD, save_suppression_rule, timestamp

OUT_DIR = Path(__file__).resolve().parent
SHOT_DIR = OUT_DIR / "screenshots"
PORT = 5098
BASE = f"http://127.0.0.1:{PORT}"
FIXED_NOW = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)


class OfflineSearchProvider:
    requires_confirmation = False

    def __init__(self):
        self.calls = []

    def __call__(self, job, *, idempotency_key):
        self.calls.append({"account_id": job["account_id"], "action": job["action"], "key": idempotency_key})
        return {
            "candidates": [
                {"name": "Alex Rivera", "title": "Executive Director"},
                {"name": "Morgan Patel", "title": "Director of Meetings"},
            ]
        }


def seed_db(db_path: Path):
    create_app(db_path, demo=True)
    ids = {}
    with closing(connect(db_path)) as conn, conn:
        admin_id = conn.execute("SELECT id FROM users WHERE email='admin@example.test'").fetchone()[0]
        sdr_id = conn.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]

        def add_acc(key, name, domain, *, org_type="Association", stage=None, owner_id=None,
                    platform="unknown", next_event=None, members=None):
            aid = conn.execute(
                "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type, "
                "platform, next_event_date, members, facts_as_of) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (key, name, domain, domain, org_type, platform, next_event, members, FIXED_NOW.date().isoformat()),
            ).lastrowid
            conn.execute(
                "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                "VALUES ('cvent', ?, ?, 'demo_cvent.json', ?, ?, '{}')",
                (
                    f"EV-{key}",
                    f"https://web.cvent.com/event/{key}",
                    aid,
                    json.dumps({"event_name": f"{name} Annual Conference", "start_date": next_event or ""}),
                ),
            )
            if stage or owner_id is not None:
                conn.execute(
                    "INSERT INTO account_work(account_id, owner_id, stage, revision, assigned_at) VALUES (?, ?, ?, 1, ?)",
                    (aid, owner_id, stage or "discovered", timestamp(FIXED_NOW) if owner_id else None),
                )
            return aid

        # Account 1: Strong Cvent association (scores >= 60 when Scoring ON runs)
        ids["acme"] = add_acc(
            "acme", "Acme Annual Summit Assoc", "acme-summit.example",
            platform="cvent", next_event="2027-06-15", members=12000,
        )
        # Account 2: Unscored Discovered account imported during workflow
        ids["harbor"] = add_acc(
            "harbor", "Harbor Unscored Assoc", "harbor-unscored.example",
        )
        # Account 4: Assigned low-score account (score = 25) to contrast ON vs OFF SDR search
        ids["low_sdr"] = add_acc(
            "low_sdr", "Valley Regional Assoc", "valley-regional.example",
            stage="assigned", owner_id=sdr_id,
        )
        conn.execute(
            "INSERT INTO qualifications(account_id, score, signals, breakdown_json, rules_version, observed_at) "
            "VALUES (?, 25, ?, ?, 1, ?)",
            (
                ids["low_sdr"],
                json.dumps([{"label": "Platform = Cvent confirmed", "points": 25, "url": ""}]),
                json.dumps([{"label": "Platform = Cvent confirmed", "points": 25, "url": ""}]),
                timestamp(FIXED_NOW),
            ),
        )
        # Account 5: Assigned mid-score account (score = 50) for ON approval-required message
        ids["mid_sdr"] = add_acc(
            "mid_sdr", "Summit MidScore Assoc", "summit-mid.example",
            stage="assigned", owner_id=sdr_id,
        )
        conn.execute(
            "INSERT INTO qualifications(account_id, score, signals, breakdown_json, rules_version, observed_at) "
            "VALUES (?, 50, ?, ?, 1, ?)",
            (
                ids["mid_sdr"],
                json.dumps([{"label": "Platform = Cvent confirmed", "points": 30, "url": ""},
                            {"label": "Runs conference", "points": 20, "url": ""}]),
                json.dumps([{"label": "Platform = Cvent confirmed", "points": 30, "url": ""},
                            {"label": "Runs conference", "points": 20, "url": ""}]),
                timestamp(FIXED_NOW),
            ),
        )
        # Account 6: Suppressed account (must remain blocked in BOTH modes)
        ids["suppressed"] = add_acc(
            "suppressed", "Blocked Customer Org", "blocked-cust.example",
            stage="assigned", owner_id=sdr_id,
        )
        save_suppression_rule(conn, "domain", "blocked-cust.example", "customer", admin_id, FIXED_NOW,
                              reason_note="Existing customer")
        ids["sdr_id"] = sdr_id
        ids["admin_id"] = admin_id
    return ids


def login(page, email):
    page.goto(f"{BASE}/login", wait_until="networkidle")
    page.fill('input[name="email"]', email)
    page.fill('input[name="password"]', DEMO_PASSWORD)
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle")


def db_snapshot(db_path: Path, ids: dict):
    with closing(connect(db_path, read_only=True)) as conn:
        scoring = SqlGrowthStore(conn).rules().get("scoring_enabled", False)
        quals = {
            r["account_id"]: {"score": r["score"], "override": r["override"]}
            for r in conn.execute("SELECT account_id, score, override FROM qualifications")
        }
        works = {
            r["account_id"]: {"stage": r["stage"], "owner_id": r["owner_id"]}
            for r in conn.execute("SELECT account_id, stage, owner_id FROM account_work")
        }
        jobs = [
            dict(r) for r in conn.execute("SELECT id, state, job_kind, processed, scored, qualified, error FROM qualification_jobs ORDER BY id")
        ]
        credit_jobs = [
            dict(r) for r in conn.execute("SELECT id, account_id, action, state, auto, error FROM credit_jobs ORDER BY id")
        ]
        ledger_count = conn.execute("SELECT COUNT(*) FROM credit_ledger").fetchone()[0]
        people_count = conn.execute("SELECT COUNT(*) FROM people").fetchone()[0]
        activity_count = conn.execute("SELECT COUNT(*) FROM activities").fetchone()[0]
        return {
            "scoring_enabled": bool(scoring),
            "qualifications": quals,
            "account_work": works,
            "qualification_jobs": jobs,
            "credit_jobs": credit_jobs,
            "credit_ledger_count": ledger_count,
            "people_count": people_count,
            "activity_count": activity_count,
        }


def main():
    SHOT_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="global-scoring-uat-"))
    db_path = tmp / "uat.sqlite3"
    provider = OfflineSearchProvider()
    results = {"checks": [], "console_errors": [], "page_errors": [], "provider_calls": None}
    server = None
    thread = None

    try:
        ids = seed_db(db_path)
        app = create_app(db_path, demo=True)
        app.config.update(TESTING=False, CRM_CLOCK=lambda: FIXED_NOW)
        logging.getLogger("werkzeug").setLevel(logging.ERROR)
        server = make_server("127.0.0.1", PORT, app, threaded=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def record(step_id, title, passed, detail, shot=None):
            results["checks"].append({
                "id": step_id, "title": title, "status": "PASS" if passed else "FAIL",
                "detail": detail, "screenshot": f"screenshots/{shot}" if shot else None,
            })
            if not passed:
                raise AssertionError(f"{step_id} FAILED: {detail}")

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="msedge", headless=True)

            def new_ctx():
                ctx = browser.new_context(viewport={"width": 1280, "height": 800})
                pg = ctx.new_page()
                pg.on("console", lambda m: results["console_errors"].append(m.text) if m.type == "error" else None)
                pg.on("pageerror", lambda e: results["page_errors"].append(str(e)))
                return ctx, pg

            # --- WORKFLOW A: Scoring ON ---
            admin_ctx, admin = new_ctx()
            login(admin, "admin@example.test")
            admin.goto(f"{BASE}/operations", wait_until="networkidle")
            ops_before = admin.content()
            admin.screenshot(path=str(SHOT_DIR / "01_admin_toggle_before_off.png"), full_page=True)
            record(
                "A-01", "Default workspace scoring is OFF (BEFORE)",
                "Paused (OFF)" in ops_before and "Bulk qualification is paused while workspace scoring is OFF" in ops_before,
                "Verified Paused (OFF) badge and paused bulk qualification notice on /operations.",
                "01_admin_toggle_before_off.png",
            )

            with admin.expect_navigation(wait_until="networkidle"):
                admin.click('button:has-text("Turn scoring criteria ON")')
            ops_on = admin.content()
            admin.screenshot(path=str(SHOT_DIR / "02_admin_toggle_after_on.png"), full_page=True)
            record(
                "A-02", "Admin toggles scoring ON (ACTION/AFTER)",
                "Active (ON)" in ops_on and "Queue qualification" in ops_on,
                "Toggled scoring ON; Active (ON) badge and Queue qualification button active.",
                "02_admin_toggle_after_on.png",
            )

            # Queue qualification while ON and score Acme via worker
            with admin.expect_navigation(wait_until="networkidle"):
                admin.click('button:has-text("Queue qualification")')
            with closing(connect(db_path)) as conn:
                growth = SqlGrowthStore(conn)
                run_qualification_batch(
                    growth, lambda acc, **kw: score_qualification(growth, acc, **kw),
                    clock=lambda: FIXED_NOW, limit=QUALIFICATION_BATCH_SIZE,
                )
            snap_after_on = db_snapshot(db_path, ids)
            acme_score_on = snap_after_on["qualifications"].get(ids["acme"], {}).get("score")
            admin.goto(f"{BASE}/accounts/{ids['acme']}", wait_until="networkidle")
            acme_html_on = admin.content()
            admin.screenshot(path=str(SHOT_DIR / "03_on_account_scored_and_qualified.png"), full_page=True)
            record(
                "A-03", "Scoring ON calculates score and qualifies Acme",
                acme_score_on is not None and acme_score_on >= 40 and "(paused)" not in acme_html_on
                and "Automatic stage: Qualified" in acme_html_on,
                f"Acme scored {acme_score_on} points, auto-qualified without (paused) label.",
                "03_on_account_scored_and_qualified.png",
            )

            # Insert brand-new Discovered accounts AFTER the batch so both stay unscored
            with closing(connect(db_path)) as conn, conn:
                ids["new_disc_on"] = conn.execute(
                    "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                    "VALUES ('new_disc_on', 'Cedar Unscored Assoc', 'cedar-unscored.example', 'cedar-unscored.example', 'Association')"
                ).lastrowid
                conn.execute(
                    "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                    "VALUES ('cvent', 'EV-cedar', 'https://web.cvent.com/event/cedar', 'demo.json', ?, '{}', '{}')",
                    (ids["new_disc_on"],),
                )
                ids["meridian"] = conn.execute(
                    "INSERT INTO accounts(identity_key, name, domain, root_domain, organization_type) "
                    "VALUES ('meridian_off', 'Meridian Trade Assoc', 'meridian-trade.example', 'meridian-trade.example', 'Association')"
                ).lastrowid
                conn.execute(
                    "INSERT INTO source_records(source, source_id, source_url, source_file, account_id, details_json, raw_json) "
                    "VALUES ('cvent', 'EV-meridian-off', 'https://web.cvent.com/event/meridian-off', 'demo.json', ?, '{}', '{}')",
                    (ids["meridian"],),
                )

            # Manager /assignment default while ON shows Qualified only
            mgr_ctx, mgr = new_ctx()
            login(mgr, "manager@example.test")
            mgr.goto(f"{BASE}/assignment", wait_until="networkidle")
            assign_on = mgr.content()
            mgr.screenshot(path=str(SHOT_DIR / "04_on_assignment_qualified_only.png"), full_page=True)
            record(
                "A-04", "Scoring ON /assignment defaults to Qualified and unassigned",
                '<option value="qualified_unassigned" selected' in assign_on
                and "Acme Annual Summit Assoc" in assign_on
                and "Cedar Unscored Assoc" not in assign_on,
                "Default ON pool shows Acme Annual Summit Assoc and hides unscored Cedar Unscored Assoc.",
                "04_on_assignment_qualified_only.png",
            )

            # SDR opening mid-score (50) account while ON -> requires manager approval
            sdr_ctx, sdr = new_ctx()
            login(sdr, "riya@example.test")
            sdr.goto(f"{BASE}/accounts/{ids['mid_sdr']}", wait_until="networkidle")
            sdr_mid_on = sdr.content()
            sdr.screenshot(path=str(SHOT_DIR / "05_on_sdr_mid_score_blocked.png"), full_page=True)
            record(
                "A-05", "Scoring ON blocks SDR contact search on score=50 account",
                "Contact search requires manager approval." in sdr_mid_on
                and f'action="/accounts/{ids["mid_sdr"]}/enrich"' not in sdr_mid_on,
                "SDR sees manager approval required message; search button hidden.",
                "05_on_sdr_mid_score_blocked.png",
            )

            # --- TOGGLE TRANSITION: Queue job ON -> switch OFF -> worker pauses job ---
            admin.goto(f"{BASE}/operations", wait_until="networkidle")
            with admin.expect_navigation(wait_until="networkidle"):
                admin.click('button:has-text("Queue qualification")')
            with admin.expect_navigation(wait_until="networkidle"):
                admin.click('button:has-text("Turn scoring criteria OFF")')
            with closing(connect(db_path)) as conn:
                growth = SqlGrowthStore(conn)
                run_qualification_batch(
                    growth, lambda acc, **kw: score_qualification(growth, acc, **kw),
                    clock=lambda: FIXED_NOW, limit=QUALIFICATION_BATCH_SIZE,
                )
            admin.goto(f"{BASE}/operations", wait_until="networkidle")
            ops_paused = admin.content()
            admin.screenshot(path=str(SHOT_DIR / "06_transition_queued_job_paused.png"), full_page=True)
            snap_paused = db_snapshot(db_path, ids)
            record(
                "T-01", "Queued qualification job paused safely on toggle OFF",
                "Paused because workspace scoring was turned OFF" in ops_paused
                and ids["new_disc_on"] not in snap_paused["qualifications"]
                and snap_paused["qualifications"][ids["acme"]]["score"] == acme_score_on
                and "Retry qualification" not in ops_paused,
                f"Job paused cleanly, Cedar remained unscored, Acme score preserved ({acme_score_on}).",
                "06_transition_queued_job_paused.png",
            )

            # --- WORKFLOW B: Scoring OFF ---
            admin.goto(f"{BASE}/accounts/{ids['new_disc_on']}", wait_until="networkidle")
            disc_html = admin.content()
            admin.screenshot(path=str(SHOT_DIR / "07_off_imported_remains_discovered.png"), full_page=True)
            record(
                "B-01", "Unscored account stays Discovered while scoring is OFF",
                "Not scored" in disc_html and "Scoring paused" in disc_html,
                "Cedar Unscored Assoc displays Not scored and paused-scoring guidance.",
                "07_off_imported_remains_discovered.png",
            )

            # Manager /assignment default while OFF includes Discovered + shows (paused) on Acme
            mgr.goto(f"{BASE}/assignment", wait_until="networkidle")
            assign_off = mgr.content()
            mgr.screenshot(path=str(SHOT_DIR / "08_off_assignment_includes_discovered.png"), full_page=True)
            # Assign Cedar Unscored Assoc to Riya Rao via real UI form
            cedar_row = mgr.locator(f'li[data-account-id="{ids["new_disc_on"]}"]')
            cedar_row.locator('select[name="owner_id"]').select_option(str(ids["sdr_id"]))
            with mgr.expect_response(lambda r: f"/assignment/{ids['new_disc_on']}" in r.url and r.request.method == "POST"):
                cedar_row.locator('button:has-text("Assign")').click()
            mgr.wait_for_load_state("networkidle")
            snap_assigned = db_snapshot(db_path, ids)
            record(
                "B-02", "Scoring OFF /assignment defaults to Unassigned with Discovered + (paused) score",
                '<option value="unassigned" selected' in assign_off
                and "Cedar Unscored Assoc" in assign_off
                and "(paused)" in assign_off
                and snap_assigned["account_work"][ids["new_disc_on"]]["owner_id"] == ids["sdr_id"],
                "Manager saw Discovered Cedar and paused Acme score, and assigned Cedar to Riya.",
                "08_off_assignment_includes_discovered.png",
            )

            # Manager manually overrides unscored Meridian Trade Assoc to Qualified while OFF (no forced score!)
            mgr.goto(f"{BASE}/accounts/{ids['meridian']}", wait_until="networkidle")
            with mgr.expect_navigation(wait_until="networkidle"):
                mgr.click('button:has-text("Override: Qualified")')
            meridian_html = mgr.content()
            mgr.screenshot(path=str(SHOT_DIR / "09_off_manual_override_no_forced_score.png"), full_page=True)
            snap_ovr = db_snapshot(db_path, ids)
            record(
                "B-03", "Manual override while OFF does not force automatic scoring",
                snap_ovr["qualifications"][ids["meridian"]]["score"] is None
                and snap_ovr["qualifications"][ids["meridian"]]["override"] == 1
                and "Scoring paused - no fit score calculated" in meridian_html
                and "None points" not in meridian_html,
                "Meridian Trade Assoc stored override=1 with score=NULL (no fake 0 score).",
                "09_off_manual_override_no_forced_score.png",
            )

            # SDR My Accounts shows assigned unscored Cedar + paused scores
            sdr.goto(f"{BASE}/my-accounts", wait_until="networkidle")
            my_html = sdr.content()
            sdr.screenshot(path=str(SHOT_DIR / "10_off_sdr_my_accounts_paused_score.png"), full_page=True)
            record(
                "B-04", "SDR My Accounts shows unscored account and (paused) labels",
                "Cedar Unscored Assoc" in my_html and "(paused)" in my_html,
                "SDR sees Cedar Unscored Assoc alongside previously scored accounts labeled (paused).",
                "10_off_sdr_my_accounts_paused_score.png",
            )

            # SDR opens assigned unscored Cedar -> Queue contact search button visible
            sdr.goto(f"{BASE}/accounts/{ids['new_disc_on']}", wait_until="networkidle")
            cedar_sdr_before = sdr.content()
            sdr.screenshot(path=str(SHOT_DIR / "11_off_sdr_manual_contact_search_before.png"), full_page=True)
            with sdr.expect_navigation(wait_until="networkidle"):
                sdr.click('button:has-text("Queue contact search")')
            with closing(connect(db_path)) as conn:
                enrich_next(SqlGrowthStore(conn), provider, clock=lambda: FIXED_NOW)
            sdr.goto(f"{BASE}/accounts/{ids['new_disc_on']}", wait_until="networkidle")
            # Log a call activity on the enriched account
            sdr.click('a[data-activity-open]')
            sdr.wait_for_selector('#activity-dialog[open]')
            sdr.locator('#activity-dialog input[name="outcome"][value="no_answer"]').check(force=True)
            sdr.locator('#activity-dialog textarea[name="note"]').fill("Initial outreach call while scoring is paused.")
            sdr.locator('#activity-dialog input[name="due_tomorrow"]').check(force=True)
            with sdr.expect_navigation(wait_until="networkidle"):
                sdr.locator('#activity-dialog button[type="submit"]').click()
            cedar_sdr_after = sdr.content()
            sdr.screenshot(path=str(SHOT_DIR / "12_off_sdr_contact_search_and_outreach_after.png"), full_page=True)
            snap_outreach = db_snapshot(db_path, ids)
            record(
                "B-05", "SDR manual contact search (offline) and outreach work while OFF",
                f'action="/accounts/{ids["new_disc_on"]}/enrich"' in cedar_sdr_before
                and "Alex Rivera" in cedar_sdr_after
                and snap_outreach["credit_ledger_count"] == 0
                and snap_outreach["activity_count"] >= 1
                and len(provider.calls) == 1,
                "Offline search saved Alex Rivera with 0 credit charges; call + tomorrow follow-up logged.",
                "12_off_sdr_contact_search_and_outreach_after.png",
            )

            # Suppression & RBAC remain enforced while OFF
            sdr_ops_resp = sdr.goto(f"{BASE}/operations", wait_until="networkidle")
            sdr_ops_status = sdr_ops_resp.status if sdr_ops_resp else None
            sdr.goto(f"{BASE}/accounts/{ids['suppressed']}?show_suppressed=1", wait_until="networkidle")
            supp_html = sdr.content()
            sdr.screenshot(path=str(SHOT_DIR / "13_off_suppression_and_rbac_independent.png"), full_page=True)
            record(
                "B-06", "Suppression and RBAC remain enforced while scoring is OFF",
                sdr_ops_status == 403 and "Excluded (Suppressed)" in supp_html
                and f'action="/accounts/{ids["suppressed"]}/enrich"' not in supp_html,
                f"SDR /operations returned {sdr_ops_status}; suppressed account blocked from enrichment.",
                "13_off_suppression_and_rbac_independent.png",
            )

            # --- TOGGLE BACK ON: History & overrides preserved, no mass jobs launched ---
            admin.goto(f"{BASE}/operations", wait_until="networkidle")
            with admin.expect_navigation(wait_until="networkidle"):
                admin.click('button:has-text("Turn scoring criteria ON")')
            ops_final = admin.content()
            admin.screenshot(path=str(SHOT_DIR / "14_transition_back_on_preserves_history.png"), full_page=True)
            snap_final = db_snapshot(db_path, ids)
            record(
                "T-02", "Toggle back ON preserves scores and overrides without auto-launching jobs",
                "Active (ON)" in ops_final
                and snap_final["qualifications"][ids["acme"]]["score"] == acme_score_on
                and snap_final["qualifications"][ids["meridian"]]["override"] == 1
                and snap_final["qualifications"][ids["meridian"]]["score"] is None
                and len(snap_final["qualification_jobs"]) == len(snap_paused["qualification_jobs"])
                and snap_final["credit_ledger_count"] == 0,
                f"Acme score {acme_score_on} and Meridian override=1/score=NULL preserved; no new jobs queued.",
                "14_transition_back_on_preserves_history.png",
            )

            results["final_snapshot"] = snap_final
            results["provider_calls"] = provider.calls
            admin_ctx.close()
            mgr_ctx.close()
            sdr_ctx.close()
            browser.close()
    finally:
        if server is not None:
            server.shutdown()
        if thread is not None:
            thread.join(timeout=5)
        shutil.rmtree(tmp, ignore_errors=True)

    (OUT_DIR / "browser_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"COMPLETED {len(results['checks'])} checks, console_errors={len(results['console_errors'])}, page_errors={len(results['page_errors'])}")


if __name__ == "__main__":
    main()
