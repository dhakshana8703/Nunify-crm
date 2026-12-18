"""Flask adapters for qualification and credit-controlled enrichment."""

import csv
import io
import json
from contextlib import contextmanager
from html.parser import HTMLParser

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for

from crm_core.growth import (
    CRAWL_BATCH_SIZE, DEFAULT_RULES, QUALIFICATION_BATCH_SIZE, QUALIFICATION_SCOPES, WEBSITE_CRAWL_KIND,
    WEIGHT_LABELS, GrowthConflict, GrowthInvalid, GrowthMissing, GrowthRestricted, account_credit_access,
    add_suppression_rules, audited_source_report, change_daily_quota, change_qualification_rules, crawl_single_account,
    enrich_next, fit_satisfies, local_day, manual_qualification, queue_enrichment, queue_qualification_job,
    queue_website_crawl_job, remove_suppression_rule, request_enrichment, require_admin, retry_enrichment,
    retry_qualification_job, retry_website_crawl_job, run_nightly_fit_recalculation, run_qualification_batch,
    run_website_crawl_batch, repeatable_search_id, score_qualification, select_credit_job,
    set_qualification_override, unlock_unavailable,
)
from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_core.hubspot_sync import sync_hubspot_suppression
from crm_core.suppression_metadata import REASON_LABELS
from growth_store import OfflineApollo, SqlGrowthStore, initialize
from hubspot_sync_provider import HubSpotInboundProvider
from hubspot_sync_store import SqlHubSpotSyncStore
from website_crawler import crawl_account_website, crawl_batch_targets
from worker_status import last_pass
from workflow_store import utcnow
from workflow_web import account_required, current_user_for_write, db, list_params, now, staff_required, submitted

bp = Blueprint("growth_ops", __name__)
SUPPRESSION_SOURCE_LABELS = {
    "manual": "Manual entry", "csv": "CSV", "outreach": "CRM outreach",
    "sequencer": "Sequencer", "seed": "Starter rule", "legacy": "Legacy rule",
    "hubspot": "HubSpot",
}


@contextmanager
def _errors():
    try:
        yield
    except GrowthInvalid as error:
        abort(400, str(error))
    except GrowthConflict as error:
        abort(409, str(error))
    except GrowthRestricted as error:
        abort(403, description=str(error) or None)
    except GrowthMissing:
        abort(404)


class PageEvidence(HTMLParser):
    def __init__(self):
        super().__init__()
        self.headings = []
        self.links = []
        self.heading = None

    def handle_starttag(self, tag, attrs):
        if tag in {"title", "h1", "h2", "h3"}:
            self.heading = tag
        if tag == "a":
            link = dict(attrs).get("href", "")
            if link:
                self.links.append(link)

    def handle_endtag(self, tag):
        if tag == self.heading:
            self.heading = None

    def handle_data(self, data):
        if self.heading and data.strip():
            self.headings.append(data.strip())


def qualify(
    connection, account, *, observed, day=None, config, page=None, page_url=None,
    planning=(4, 9), update_stage=True,
):
    parsed = PageEvidence()
    if page:
        parsed.feed(page)
    return score_qualification(SqlGrowthStore(connection), account, observed=observed, day=day, config=config,
                               headings=parsed.headings, links=parsed.links, page_url=page_url,
                               planning=planning, update_stage=update_stage)


def rules(connection):
    return SqlGrowthStore(connection).rules()


def qualify_batch(connection, *, clock=utcnow):
    def scorer(account, **options):
        return qualify(connection, account, **options)

    return run_qualification_batch(SqlGrowthStore(connection), scorer, clock=clock, limit=QUALIFICATION_BATCH_SIZE)


def crawl_batch(connection, *, clock=utcnow, crawler=None, allow_private_hosts=False):
    return run_website_crawl_batch(
        SqlGrowthStore(connection),
        crawler if crawler is not None else crawl_batch_targets,
        clock=clock,
        limit=CRAWL_BATCH_SIZE,
        allow_private_hosts=allow_private_hosts,
    )


def crawl_context(connection, account_id):
    store = SqlGrowthStore(connection)
    return {
        "summary": store.account_crawl_summary(account_id),
        "signals": store.account_signals(account_id),
        "events": store.account_events(account_id),
    }


def meets_fit(connection, account_id, config):
    store = SqlGrowthStore(connection)
    return fit_satisfies(store.qualification(account_id), config, suppressed=bool(store.restriction_for(account_id)))


def credit_usage(connection, user_id, day):
    return SqlGrowthStore(connection).credit_usage(user_id, day)


def auto_usage(connection, day):
    return SqlGrowthStore(connection).auto_usage(day)


def queue_job(connection, account, person_id, user, *, observed, auto=False):
    return queue_enrichment(SqlGrowthStore(connection), account, person_id, user, observed=observed, auto=auto)


def claimable_job(connection, observed):
    return select_credit_job(SqlGrowthStore(connection), observed)


def enrich_one(connection, provider, *, clock=utcnow):
    return enrich_next(SqlGrowthStore(connection), provider, clock=clock)


def apollo_web_status():
    if not current_app.config.get("APOLLO_WEB_ENABLED"):
        return None
    return {"ready": current_app.config.get("APOLLO_PROVIDER") is not None,
            "paid": current_app.config.get("APOLLO_ALLOW_PAID", False)}


def web_enrichment_provider(person_id):
    status = apollo_web_status()
    if status is None:
        return None
    if person_id and not status["paid"]:
        abort(403, "Paid Apollo email unlock is disabled.")
    if not status["ready"]:
        abort(503, "Apollo needs to be configured for this CRM.")
    return current_app.config["APOLLO_PROVIDER"]


def account_context(connection, account_id, user, contacts=()):
    store = SqlGrowthStore(connection)
    qualification = store.qualification(account_id)
    config = store.rules()
    apollo = apollo_web_status()
    latest_search = store.latest_search(account_id) if apollo and apollo["ready"] else None
    suppressed_reason = store.restriction_for(account_id)
    access = account_credit_access(
        store, user, qualification, config,
        observed=now() if user["role"] == "sdr" else None,
        suppressed=bool(suppressed_reason),
    )
    unlocks = {}
    if contacts:
        identities = store.candidate_ids(account_id)
        jobs = store.unlock_jobs(account_id)
        for contact in contacts:
            person_id = contact["id"]
            provider_id = identities.get(person_id)
            if not contact["unlocked"] and (provider_id or contact["origin"] in {"apollo", "apollo_cvent", "apollo_offline"}):
                unlocks[person_id] = unlock_unavailable(contact, provider_id, jobs.get(person_id), access, apollo, user["id"])
    qual_context = None
    if qualification:
        raw_signals = json.loads(qualification["signals"])
        raw_breakdown = (
            json.loads(qualification["breakdown_json"])
            if "breakdown_json" in qualification.keys() and qualification["breakdown_json"]
            else raw_signals
        )
        if not raw_breakdown and raw_signals:
            raw_breakdown = raw_signals
        qual_context = dict(
            qualification,
            signals=raw_signals,
            breakdown=raw_breakdown,
            rules_version=qualification["rules_version"] if "rules_version" in qualification.keys() else 1,
        )
    return {
        "qualification": qual_context,
        "qualified_at": config["qualified_at"],
        "suppressed_reason": suppressed_reason,
        "jobs": store.account_jobs(account_id),
        "apollo": apollo,
        "unlocks": unlocks,
        "previous_search_id": repeatable_search_id(latest_search),
        "search_completed": latest_search is not None and latest_search["state"] == "done",
        **access,
    }


@bp.get("/operations")
def index():
    viewer = staff_required()
    connection = db()
    store = SqlGrowthStore(connection)
    observed = now()
    jobs = store.jobs_for_display()
    selected = request.args.get("filter", "all")
    rows = jobs if selected == "all" else [row for row in jobs if row["state"] == selected]
    context = list_params(rows, lambda row: f"{row['name']} {row['actor']} {row['state']}", {
        "recent": lambda row: -row["id"], "account": lambda row: row["name"].casefold(),
    }, "recent")
    all_jobs = [dict(row) for row in store.qualification_jobs()]
    scoring_jobs = [job for job in all_jobs if job.get("job_kind", "qualification") == "qualification"]
    crawl_jobs = []
    for job in all_jobs:
        if job.get("job_kind") == WEBSITE_CRAWL_KIND:
            job["failed_outcomes"] = [
                item for item in store.job_account_outcomes(job["id"])
                if item["status"] in {"failed", "partial"}
            ]
            crawl_jobs.append(job)
    return render_template(
        "operations.html", **context, selected=selected, workload=store.workload(observed),
        apollo=apollo_web_status(),
        last_worker_pass=last_pass(connection),
        coverage=store.coverage(local_day(viewer, observed).isoformat()), config=store.rules(),
        funnel=store.source_funnel(viewer["id"] if viewer["role"] == "manager" else None),
        qualification_jobs=scoring_jobs,
        crawl_jobs=crawl_jobs,
        weight_labels=WEIGHT_LABELS,
        nightly_fit_status=store.nightly_recalculation_state(),
        qualification_scopes=QUALIFICATION_SCOPES, qualification_active=bool(store.any_active_qualification_job()),
    )


@bp.post("/operations/qualification-jobs")
def queue_qualification():
    connection = db()
    scope = request.form.get("scope", "all")
    planning = (current_app.config["PLANNING_MONTHS_MIN"], current_app.config["PLANNING_MONTHS_MAX"])
    store = SqlGrowthStore(connection)
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        job_id = queue_qualification_job(store, user, scope, now(), planning)
    flash("Qualification queued." if job_id else "A qualification or crawl job is already active.",
          "success" if job_id else "error")
    return redirect(url_for("growth_ops.index"), code=303)


@bp.post("/operations/qualification-jobs/<int:job_id>/retry")
def retry_qualification(job_id):
    connection = db()
    store = SqlGrowthStore(connection)
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        retry_qualification_job(store, user, job_id, now())
    return redirect(url_for("growth_ops.index"), code=303)


@bp.post("/operations/crawl-jobs")
def queue_crawl():
    connection = db()
    scope = request.form.get("scope", "all")
    force_recrawl = request.form.get("force_recrawl") == "1"
    planning = (current_app.config["PLANNING_MONTHS_MIN"], current_app.config["PLANNING_MONTHS_MAX"])
    store = SqlGrowthStore(connection)
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        job_id = queue_website_crawl_job(store, user, scope, now(), planning=planning, force_recrawl=force_recrawl)
    flash("Website crawl queued." if job_id else "A qualification or crawl job is already active.",
          "success" if job_id else "error")
    return redirect(url_for("growth_ops.index"), code=303)


@bp.post("/operations/crawl-jobs/<int:job_id>/retry")
def retry_crawl(job_id):
    connection = db()
    store = SqlGrowthStore(connection)
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        retry_website_crawl_job(store, user, job_id, now())
    flash("Failed websites re-queued for crawl.", "success")
    return redirect(url_for("growth_ops.index"), code=303)


@bp.post("/accounts/<int:account_id>/crawl")
def crawl_account(account_id):
    connection = db()
    store = SqlGrowthStore(connection)
    force_recrawl = request.form.get("force_recrawl") == "1"
    crawler_fn = current_app.config.get("WEBSITE_CRAWLER") or crawl_account_website
    allow_private = bool(current_app.config.get("WEBSITE_ALLOW_PRIVATE_HOSTS", False))
    with _errors():
        user = staff_required(connection=connection)
        account = account_required(account_id)
        outcome = crawl_single_account(
            store, user, account, crawler_fn, clock=now,
            force_recrawl=force_recrawl, allow_private_hosts=allow_private,
        )
    if outcome["status"] == "skipped_fresh":
        flash(outcome["message"], "error")
    elif outcome["status"] == "ok":
        flash(f"Website crawl complete ({len(outcome.get('signals') or ())} signals found).", "success")
    elif outcome["status"] == "partial":
        flash(f"Website crawl completed with subpage issues: {outcome.get('error')}", "error")
    else:
        flash(f"Website crawl failed: {outcome.get('error')}", "error")
    return redirect(url_for("account_detail", account_id=account_id), code=303)


def source_funnel(connection):
    return SqlGrowthStore(connection).source_funnel()


@bp.post("/operations/source-report")
def export_source_funnel():
    connection = db()
    store = SqlGrowthStore(connection)
    with store.atomic():
        user = admin(connection=connection)
        rows = audited_source_report(store, user, now())
        body = io.StringIO()
        writer = csv.writer(body)
        writer.writerow(("Source", "Discovered", "Scored", "Assigned", "Worked", "Positive", "Delivered", "Credits"))
        for row in rows:
            writer.writerow(row.values())
        return Response(body.getvalue(), mimetype="text/csv", headers={
            "Content-Disposition": "attachment; filename=nunify-source-funnel.csv",
        })


@bp.post("/operations/users/<int:user_id>/quota")
def set_quota(user_id):
    quota = request.form.get("quota", type=int)
    connection = db()
    store = SqlGrowthStore(connection)
    with _errors(), store.atomic():
        user = admin(connection=connection)
        change_daily_quota(store, user, user_id, quota, now())
    flash("Daily unlock quota updated.", "success")
    target = "team.index" if request.form.get("return_to") == "team" else "growth_ops.index"
    return redirect(url_for(target), code=303)


@bp.post("/accounts/<int:account_id>/qualify")
def qualify_account(account_id):
    staff_required()
    upload = request.files.get("evidence")
    page_url = submitted("evidence_url", max_length=1000)
    page = None
    if upload and upload.filename:
        raw = upload.read(1_000_001)
        if len(raw) > 1_000_000 or not page_url.startswith(("https://", "http://")):
            abort(400, "Provide an HTTP evidence URL and a saved HTML file up to 1 MB.")
        page = raw.decode("utf-8", errors="replace")
    connection = db()
    store = SqlGrowthStore(connection)

    def scorer(account, **options):
        return qualify(connection, account, page=page, page_url=page_url, **options)

    with store.atomic():
        user = staff_required(connection=connection)
        account = account_required(account_id)
        warning = manual_qualification(store, account, user, scorer, clock=now)
    if warning:
        flash(warning, "error")
    flash("Qualification saved.", "success")
    return redirect(url_for("account_detail", account_id=account_id), code=303)


@bp.post("/accounts/<int:account_id>/qualification-override")
def override_qualification(account_id):
    decision = submitted("decision", max_length=20)
    connection = db()
    store = SqlGrowthStore(connection)
    planning = (current_app.config["PLANNING_MONTHS_MIN"], current_app.config["PLANNING_MONTHS_MAX"])
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        account = account_required(account_id)
        set_qualification_override(store, account, user, decision, observed=now(), planning=planning)
    flash("Qualification stage override saved.", "success")
    return redirect(url_for("account_detail", account_id=account_id), code=303)


@bp.post("/accounts/<int:account_id>/enrich")
def enrich(account_id):
    person_id = request.form.get("person_id", type=int)
    if "person_id" in request.form and (person_id is None or person_id <= 0):
        abort(400, "Choose a contact for email unlock.")
    previous_search_id = request.form.get("previous_search_id", type=int)
    if "previous_search_id" in request.form and (person_id or not previous_search_id or previous_search_id < 0):
        abort(400, "Choose a previous empty search to run again.")
    connection = db()
    store = SqlGrowthStore(connection)
    with _errors(), store.atomic():
        user = current_user_for_write(connection)
        account = account_required(account_id, write=True)
        provider = web_enrichment_provider(person_id)
        if previous_search_id is not None and provider is None:
            abort(403, "Apollo must be configured to repeat a search.")
        observed = now()
        queued = request_enrichment(store, account, person_id, user, observed=observed,
                                    previous_search_id=previous_search_id)
        job_id = store.requested_credit_job_id(account_id, person_id, user["id"], observed) if provider else None
    if job_id is not None:
        enrich_next(store, provider, clock=now, job_id=job_id)
    else:
        flash("Enrichment queued." if queued else "This request is already recorded.", "success")
    return redirect(url_for("account_detail", account_id=account_id), code=303)


@bp.post("/operations/credits/<int:job_id>/retry")
def retry(job_id):
    connection = db()
    store = SqlGrowthStore(connection)
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        retry_enrichment(store, user, job_id, now())
        provider = web_enrichment_provider(store.credit_job(job_id)["person_id"])
    if provider is not None:
        enrich_next(store, provider, clock=now, job_id=job_id)
    return redirect(url_for("growth_ops.index"), code=303)


def admin(*, connection=None):
    user = staff_required(connection=connection)
    with _errors():
        require_admin(user)
    return user


@bp.post("/operations/qualification-settings")
def edit_rules():
    connection = db()
    store = SqlGrowthStore(connection)
    has_weight_fields = "qualified_at" in request.form or any(
        f"weight_{key}" in request.form for key, _ in WEIGHT_LABELS
    )
    weights_input = (
        {key: request.form.get(f"weight_{key}", "") for key, _ in WEIGHT_LABELS}
        if has_weight_fields else None
    )
    qualified_at_input = request.form.get("qualified_at") if has_weight_fields else None
    planning = (current_app.config["PLANNING_MONTHS_MIN"], current_app.config["PLANNING_MONTHS_MAX"])
    with _errors(), store.atomic():
        user = admin(connection=connection)
        change_qualification_rules(
            store, user, request.form.get("terms", ""), request.form.get("platform_domains", ""),
            request.form.get("daily_auto_budget", "0"), request.form.get("auto_enabled") == "1", now(),
            weights_input=weights_input, qualified_at_input=qualified_at_input, planning=planning,
        )
    flash("Qualification settings saved.", "success")
    return redirect(url_for("growth_ops.index"), code=303)


@bp.get("/suppression")
def suppression():
    admin()
    selected = request.args.get("filter", "all")
    rows = [dict(row) for row in SqlGrowthStore(db()).rules_for_display() if selected in {"all", row["kind"]}]
    for row in rows:
        row["reason_label"] = REASON_LABELS[row["reason"]]
        row["source_label"] = SUPPRESSION_SOURCE_LABELS.get(row["source"], row["source"])
    context = list_params(rows, lambda row: " ".join(
        row[field] for field in ("value", "reason", "reason_label", "reason_note", "source_label")
    ), {
        "newest": lambda row: -row["id"], "value": lambda row: row["value"],
    }, "newest")
    sync_store = SqlHubSpotSyncStore(db())
    hubspot_ready = bool(current_app.config.get("CRM_HUBSPOT_TEST_ACCOUNT_ID") and sync_store.connected())
    return render_template(
        "suppression.html", **context, selected=selected, reason_labels=REASON_LABELS,
        hubspot_sync=sync_store.sync_state(), hubspot_ready=hubspot_ready,
    )


@bp.post("/suppression/hubspot-sync")
def sync_hubspot():
    connection = db()
    user = admin(connection=connection)
    provider = current_app.config.get("HUBSPOT_INBOUND_PROVIDER")
    try:
        result = sync_hubspot_suppression(
            SqlHubSpotSyncStore(connection, clock=now),
            provider if provider is not None else HubSpotInboundProvider(),
            current_app.config.get("CRM_HUBSPOT_TEST_ACCOUNT_ID"),
            actor=user, clock=now,
        )
    except SafeHubSpotFailure as error:
        abort(400, str(error))
    if result["status"] == "busy":
        flash("HubSpot suppression sync is already in progress.")
    elif result["status"] == "failed":
        flash(result["error"], "error")
    else:
        flash(f"Synced HubSpot suppression ({result['added']} added, {result['updated']} updated, "
              f"{result['removed']} removed).", "success")
    return redirect(url_for("growth_ops.suppression"), code=303)


@bp.post("/suppression")
def add_rule():
    admin()
    upload = request.files.get("rules")
    if upload and upload.filename:
        source = "csv"
        raw = upload.read(128_001)
        if len(raw) > 128_000:
            abort(400, "Use a suppression CSV under 128 KB.")
        try:
            rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), strict=True)
            fields = rows.fieldnames or []
            expected = {"kind", "value", "reason"}
            if not expected <= set(fields) <= expected | {"reason_note"} or len(fields) != len(set(fields)):
                abort(400, "Use CSV columns kind, value, reason, and an optional reason_note.")
            entries = []
            for row in rows:
                if None in row or None in row.values():
                    abort(400, f"CSV row {rows.line_num} does not match the header.")
                entries.append((row["kind"], row["value"], row["reason"], row.get("reason_note", "")))
        except (UnicodeError, csv.Error):
            abort(400, "Upload a valid UTF-8 suppression CSV.")
        if not entries:
            abort(400, "Include at least one suppression rule in the CSV.")
    else:
        source = "manual"
        entries = [(
            submitted("kind", max_length=10), submitted("value", max_length=254),
            submitted("reason", max_length=180), submitted("reason_note", max_length=180),
        )]
    connection = db()
    store = SqlGrowthStore(connection, clock=now)
    with _errors(), store.atomic():
        user = admin(connection=connection)
        add_suppression_rules(store, user, entries, source=source, clock=now)
    flash("Suppression rules saved.", "success")
    return redirect(url_for("growth_ops.suppression"), code=303)


@bp.post("/suppression/<int:rule_id>/remove")
def remove_rule(rule_id):
    connection = db()
    store = SqlGrowthStore(connection, clock=now)
    with store.atomic():
        user = admin(connection=connection)
        remove_suppression_rule(store, user, rule_id, now())
    return redirect(url_for("growth_ops.suppression"), code=303)
