"""Authenticated assignment, account activity, and rep queues."""

import hmac
import secrets
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

from flask import (
    Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for,
)
from itsdangerous import BadSignature, URLSafeSerializer
from werkzeug.security import check_password_hash

from account_redirects import canonical_account_id
from account_request_store import SqlAccountRequestStore
from account_store import SqlAccountAccess, active_session_user, user_for_login
from activity_store import SqlActivityStore
from assignment_store import SqlAssignmentStore
from crm_core.account_requests import AccountRequestConflict, InvalidAccountRequest, request_more_accounts
from crm_core.account_stage import (
    DISQUALIFICATION_DISPLAY_REASONS, DISQUALIFICATION_REASONS, AccountStageConflict, InvalidAccountStage,
    can_change_account_stage, change_account_stage,
)
from crm_core.activity import (
    ActivityConflict, ActivitySubmission, InvalidActivity, OutreachBlocked,
    contact_for_submission, record_activity,
)
from crm_core.agenda import delegated_followups, open_followups, queue_items
from crm_core.assignment import (
    AllocationDenied, AssignmentBlocked, InvalidAssignment, StaleAssignment, apply_round_robin, assign_account,
    assignment_fact_matches,
    assign_selected, assignment_rows, bulk_selection, pool_accounts, require_active_owner, require_preview_owner,
    require_revision, round_robin_plan,
)
from crm_core.access import (
    AccountNotFound, AccountUnassigned, SalesQueueDenied, STAFF, require_account, require_sales_queue,
    uses_unassigned_pool, visible_accounts,
)
from crm_core.contacts import (
    CONTACT_STATUSES, ContactConflict, ContactMissing, ContactRestricted, InvalidContact, add_contact as add_contact_rule,
    can_handoff_contact, contact_for_view, contact_history, contact_rows, edit_contact as edit_contact_rule, email_locked,
    find_contact, normalized_linkedin_profile, require_status, update_status,
)
from crm_core.my_accounts import filter_my_accounts
from crm_core.outreach_status import BLOCKED_OUTREACH_STATUSES, OUTREACH_STATUSES
from crm_core.task_fields import task_is_overdue
from crm_core.tasks import (
    InvalidTask, MissingWork, TaskAccessDenied, TaskConflict, TaskSubmission, account_date,
    acknowledge_reply as acknowledge_reply_rule, can_manage_task, create_task as create_task_rule,
    find_reply, find_task, reassign_task, update_task as update_task_rule,
)
from crm_core.timing_triggers import IN_WINDOW_UNASSIGNED_LABEL, in_planning_window
from crm_core.today_counts import today_counters
from crm_store import connect
from my_accounts_store import SqlMyAccountMetrics
from source_ops import account_sources
from timing_trigger_store import load_planning_window
from work_store import SqlWorkStore
from workflow_store import account_rows, local_date, transaction, utcnow


bp = Blueprint("workflow", __name__)
ROLE_HOME = {
    "admin": "source_ops.index",
    "manager": "workflow.assignment",
    "sdr": "workflow.today",
    "ae": "sales_extensions.handoffs",
}
ASSIGNMENT_SOURCES = (
    ("all", "All sources"), ("cvent", "Cvent"), ("directory", "Directory of Associations"),
    ("both", "Both Cvent and Directory"), ("multi", "2+ sources"), ("other", "Other sources"),
)
ASSIGNMENT_FILTERS = ("filter", "source", "org_type", "owner", "stage", "show_suppressed",
                      "region", "platform", "scoring_filter", "contact_discovery", "event_window",
                      "score_min", "score_max", "company", "search", "sort", "page_size", "page")
ASSIGNMENT_PLATFORMS = (("cvent", "Cvent"), ("other_detected", "Other detected"), ("none", "None"), ("unknown", "Unknown"))
LABELS = {
    "call": "Call", "email": "Email", "linkedin": "LinkedIn", "note": "Note",
    "not_contacted": "Not contacted", "do_not_contact": "Do not contact",
    "apollo": "Apollo", "apollo_offline": "Offline enrichment", "cvent": "Cvent event",
    "cvent_event": "Cvent event", "directory": "Directory of Associations",
    "demo": "Demo", "manual": "Manual entry", "source": "Imported source",
    "zero_records": "Zero records", "low_yield": "Low yield", "skipped": "Skipped", "failed": "Failed",
}


def db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def now():
    return current_app.config.get("CRM_CLOCK", utcnow)()


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(32)
    return session["csrf"]


def authenticate_request():
    g.crm_user = None
    unauthenticated = {None, "static", "source_ops.ingest", "campaigns.receive_event"}
    if request.endpoint in unauthenticated or request.endpoint in current_app.config.get("MACHINE_ENDPOINTS", ()):
        return
    g.crm_user = active_session_user(db(), session.get("user_id"))
    if not g.crm_user and request.endpoint != "workflow.login":
        if request.path.startswith("/api/"):
            abort(401)
        return redirect(url_for("workflow.login"))
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        received = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
        if not hmac.compare_digest(received.encode(), csrf_token().encode()):
            abort(400, "This form expired. Reload the page and try again.")


def staff_required(*, connection=None):
    user = current_user_for_write(connection) if connection is not None else g.crm_user
    if user["role"] not in STAFF:
        abort(403)
    return user


def user_day():
    return local_date(g.crm_user, now())


def account_day(account, at=None):
    return account_date(account, g.crm_user["timezone"], at if at is not None else now())


def account_required(account_id, *, write=False):
    user = g.crm_user
    observed = now()
    try:
        return require_account(SqlAccountAccess(db()), user, account_id, local_date(user, observed).isoformat(),
                               observed, write=write)
    except AccountNotFound:
        abort(404)
    except PermissionError:
        abort(403)
    except AccountUnassigned as error:
        abort(409, str(error))


def current_user_for_write(connection):
    user = active_session_user(connection, g.crm_user["id"])
    if user is None:
        abort(403)
    g.crm_user = user
    return user


def show_suppressed():
    return request.args.get("show_suppressed") == "1"


def readable_accounts(*, include_suppressed=False, observed=None):
    user = g.crm_user
    if not user:
        return []
    observed = now() if observed is None else observed
    return visible_accounts(SqlAccountAccess(db()), user, local_date(user, observed).isoformat(), observed,
                            include_suppressed=include_suppressed)


def label(value):
    return LABELS.get(value, value.replace("_", " ").capitalize())


def contact_origin_label(origin):
    if origin in {"cvent", "cvent_event"}:
        return "Event page contact"
    return label(origin) if origin else "Source unavailable"


def page_items(rows):
    size = request.args.get("page_size", 25, type=int)
    if size not in {25, 50, 100}:
        size = 25
    total = len(rows)
    pages = max(1, (total + size - 1) // size)
    page = min(pages, max(1, request.args.get("page", 1, type=int)))
    return rows[(page - 1) * size:page * size], {
        "page": page, "pages": pages, "size": size, "total": total,
    }


def list_params(rows, get_text, sort_keys, default_sort, *, search=None):
    if search is None:
        search = request.args.get("search", "").strip()
    sort = request.args.get("sort", default_sort)
    if sort not in sort_keys:
        sort = default_sort
    if search:
        rows = [row for row in rows if search.casefold() in get_text(row).casefold()]
    rows.sort(key=sort_keys[sort])
    items, pagination = page_items(rows)
    return {"items": items, "pagination": pagination, "search": search, "query": search, "sort": sort}


def account_list(rows, *, include_fit_score=False, search=None, pool=False, default_sort="name"):
    def by_name(row):
        return row["name"].casefold()

    sort_keys = {
        "name": by_name,
        "next_event": lambda row: (row["next_event"] or "9999", by_name(row)),
    }
    if pool:
        return list_params(rows, lambda row: row["name"], sort_keys, "name", search=search)
    sort_keys["stage"] = lambda row: (row["stage"], by_name(row))
    if include_fit_score:
        sort_keys["fit_score"] = lambda row: (
            row["fit_score"] is None, -(row["fit_score"] or 0), row["next_event"] or "9999", by_name(row), row["id"],
        )
    return list_params(
        rows, lambda row: f"{row['name']} {row['domain']} {row['owner_name'] or ''}",
        sort_keys, default_sort, search=search,
    )


def _activity_form_context(account, store, *, include_suppressed=False):
    account_id = account["id"]
    contacts, has_suppressed = contact_rows(store, {account_id: account}, store.people_on_account(account_id),
                                            include_suppressed)
    for contact in contacts:
        contact["origin_label"] = contact_origin_label(contact["origin"])
    return {
        "work": dict(account, can_work=bool(account["owner_id"]), blocked=store.restriction_for(account_id)),
        "contacts": contacts, "has_suppressed_contacts": has_suppressed, "show_suppressed": include_suppressed,
        "action_key": uuid4().hex, "local_day": account_day(account).isoformat(),
        "due_timezone": account["owner_timezone"] or g.crm_user["timezone"],
    }


def activity_context(account):
    store = SqlWorkStore(db())
    context = _activity_form_context(account, store, include_suppressed=show_suppressed())
    grant = store.coverage_for(account, now())
    context["work"]["active_coverage"] = dict(grant) if grant else None
    context["work"]["can_change_stage"] = can_change_account_stage(account)
    context["disqualification_reasons"] = DISQUALIFICATION_REASONS
    if account["stage"] == "disqualified":
        reason = store.manual_disqualification_reason(account["id"])
        context["disqualification_reason"] = DISQUALIFICATION_DISPLAY_REASONS.get(reason)
    account_id = account["id"]
    activities = store.account_timeline(account_id)
    last_touches = {}
    for activity in activities:
        if activity["direction"] in ("inbound", "outbound") and activity["person_id"] is not None:
            last_touches.setdefault(activity["person_id"], activity["occurred_at"])
    contact_groups = {"P1": [], "P2": [], "Other": []}
    for contact in context["contacts"]:
        tier = (contact["persona"] or "").strip().upper()
        group = contact_groups.get(tier, contact_groups["Other"])
        group.append(dict(contact, last_touch=last_touches.get(contact["id"]),
                          linkedin_url=normalized_linkedin_profile(contact["linkedin_url"])))
    tasks = [dict(task, overdue=task_is_overdue(task, context["local_day"])) for task in store.account_tasks(account_id)]
    return dict(context, activities=activities, tasks=tasks, contact_groups=contact_groups,
                task_action_key=uuid4().hex, activity_person_id=request.args.get("person_id", type=int))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = user_for_login(db(), request.form.get("email", "").strip())
        if user is None or not check_password_hash(user["password_hash"], request.form.get("password", "")):
            flash("Check your email and password.", "error")
            return render_template("login.html"), 401
        session.clear()
        session["user_id"] = user["id"]
        return redirect(url_for(ROLE_HOME[user["role"]]), code=303)
    if g.crm_user:
        return redirect(url_for("home"))
    return render_template("login.html")


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("workflow.login"), code=303)


def _queue_sdr_id(options, value):
    if not value:
        return None
    for option in options:
        if str(option["id"]) == value:
            return option["id"]
    abort(400, "Choose an SDR from the Team queue filter.")


TODAY_SECTIONS = (
    ("replies", "Replies and inbound needing response"),
    ("tasks", "Tasks due today and overdue"),
    ("timing", "Accounts in the timing window"),
    ("assignments", "Newly assigned accounts"),
)
TODAY_SECTION_ORDER = {kind: rank for rank, (kind, _) in enumerate(TODAY_SECTIONS)}


@bp.get("/today")
def today():
    with _work_request():
        require_sales_queue(g.crm_user)
    bucket = request.args.get("bucket", "today")
    if bucket == "all_open":
        staff_required()
    elif bucket not in {"today", "tomorrow"}:
        bucket = "today"
    user = g.crm_user
    observed = now()
    day = local_date(user, observed)
    queue_day = day + timedelta(days=1) if bucket == "tomorrow" else day
    accounts = readable_accounts(observed=observed)
    store = SqlWorkStore(db())
    sdr_id = user["id"] if user["role"] == "sdr" else None
    sdr_options, selected_sdr = (), None
    if bucket == "all_open":
        sdr_options = store.sdr_queue_options()
        selected_sdr = _queue_sdr_id(sdr_options, request.args.get("sdr"))
        rows = open_followups(store, accounts, selected_sdr, user["timezone"], observed)
    else:
        min_months, max_months = load_planning_window(
            db(), current_app.config["PLANNING_MONTHS_MIN"], current_app.config["PLANNING_MONTHS_MAX"],
        )
        rows = queue_items(store, accounts, bucket, day, user["timezone"], observed,
                           min_months, max_months,
                           sdr_id=sdr_id)
        if sdr_id is not None:
            visible_ids = {account["id"] for account in accounts}
            delegated = [task for task in store.open_tasks(sdr_id) if task["account_id"] not in visible_ids]
            task_accounts = {account_id: account_rows(db(), day.isoformat(), account_id)
                             for account_id in {task["account_id"] for task in delegated}}
            rows.extend(delegated_followups(store, delegated, task_accounts, bucket, user["timezone"], observed))
    owned_account_ids = {account["id"] for account in accounts if account["owner_id"]}
    for row in rows:
        row["can_log_activity"] = row["account_id"] in owned_account_ids
        if row["reply_id"] is not None:
            outcome = label(row["outcome"])
            row["title"] = f"{outcome} from {row['contact_name']}" if row["contact_name"] else outcome
    personal_today = sdr_id is not None and bucket == "today"

    def section_rank(row):
        return TODAY_SECTION_ORDER[row["section"]] if personal_today else 0

    def queue_search_text(row):
        contact_name = row.get("contact_name") if personal_today and not row.get("task_only") else None
        return f"{row['title']} {row['account_name']} {row['reason']} {row.get('owner_name', '')} {contact_name or ''}"

    context = list_params(rows, queue_search_text, {
        "priority": lambda row: (section_rank(row), row["priority"], row["due_on"] or "", row["account_name"]),
        "account": lambda row: (section_rank(row), row["account_name"].casefold(), row["priority"]),
        "due": lambda row: (section_rank(row), row["due_on"] or "9999", row["priority"]),
    }, "priority")
    sections, counters = [], None
    if personal_today:
        groups = {kind: [] for kind, _ in TODAY_SECTIONS}
        for item in context["items"]:
            groups[item["section"]].append(item)
        sections = [(kind, heading, groups[kind]) for kind, heading in TODAY_SECTIONS if groups[kind]]
        counters = today_counters(store, sdr_id, user["timezone"], observed)
    task_assignees = [row for row in store.sdr_queue_options() if row["active"]] if user["role"] == "manager" else ()
    return render_template("today.html", **context, local_day=day.isoformat(), queue_day=queue_day.isoformat(),
                           bucket=bucket, has_work_accounts=bool(accounts), sections=sections, counters=counters,
                           sdr_options=sdr_options, selected_sdr=selected_sdr, task_assignees=task_assignees)


@bp.get("/my-accounts")
def my_accounts():
    user = g.crm_user
    with _work_request():
        require_sales_queue(user)
    is_sdr = user["role"] == "sdr"
    selected = request.args.get("filter", "").casefold()
    pool = uses_unassigned_pool(user, selected)
    if selected not in {"owned", "coverage"} and not pool:
        selected = "owned" if is_sdr else "all"
    include_suppressed = show_suppressed() and not pool
    observed = now()
    day = local_date(user, observed)
    if pool:
        rows = pool_accounts(account_rows(db(), day.isoformat()), SqlWorkStore(db()).qualification_scores())
    else:
        rows = readable_accounts(include_suppressed=include_suppressed, observed=observed)
    if selected in {"owned", "coverage"}:
        rows = [row for row in rows if row["relation"] == selected.capitalize()]
    sdr_list = is_sdr and not pool
    if sdr_list:
        visible_sources = account_sources(db(), (row["id"] for row in rows))
        metrics = SqlMyAccountMetrics(db()).for_accounts((row["id"] for row in rows), observed)
        rows, context = filter_my_accounts(
            rows, metrics, request.args, day=day, timezone_name=user["timezone"],
            sources_by_account=visible_sources, source_options=ASSIGNMENT_SOURCES,
        )
        context["items"], context["pagination"] = page_items(rows)
        visible_sources = {row["id"]: visible_sources.get(row["id"], ()) for row in context["items"]}
    else:
        context = account_list(rows, pool=pool)
        visible_sources = {} if pool else account_sources(db(), (row["id"] for row in context["items"]))
    from crm_core.growth import scoring_is_enabled
    from growth_store import SqlGrowthStore
    scoring_enabled = scoring_is_enabled(SqlGrowthStore(db()).rules())
    return render_template("my_accounts.html", **context, selected=selected, filter=selected,
                           show_suppressed=include_suppressed, sources_by_account=visible_sources,
                           sdr_list=sdr_list, scoring_enabled=scoring_enabled,
                           account_request_key=uuid4().hex if is_sdr else None)


@bp.get("/people")
def people():
    with _work_request():
        require_sales_queue(g.crm_user)
    outreach_status = request.args.get("outreach_status", "")
    if outreach_status and outreach_status not in OUTREACH_STATUSES:
        abort(400, "Choose a valid outreach status.")
    include_suppressed = show_suppressed()
    accounts = {account["id"]: account for account in readable_accounts(include_suppressed=include_suppressed)}
    store = SqlWorkStore(db())
    visible, _ = contact_rows(store, accounts, store.people_on_accounts(accounts), include_suppressed)
    if outreach_status:
        visible = [person for person in visible if person["outreach_status"] == outreach_status]
    for person in visible:
        person["origin_label"] = contact_origin_label(person["origin"])
        if person["blocked"] or (person["origin"] == "apollo" and not person["unlocked"]):
            person["email"] = ""
    return render_template(
        "people.html", show_suppressed=include_suppressed, outreach_status=outreach_status,
        outreach_statuses=OUTREACH_STATUSES, **list_params(
            visible, lambda row: f"{row['name']} {row['title']} {row['email']} {row['account_name']}",
            {
                "name": lambda row: (row["name"].casefold(), row["id"]),
                "account": lambda row: (row["account_name"].casefold(), row["name"].casefold(), row["id"]),
            }, "name",
        )
    )


@bp.get("/assignment")
def assignment():
    staff_required()
    import json as _json
    from campaign_store import CampaignStore
    from growth_store import SqlGrowthStore
    campaign_store = CampaignStore(db())
    saved_views = campaign_store.views()
    active_view = None
    view_params = {}
    requested_view = request.args.get("view", type=int)
    if requested_view:
        row = campaign_store.view(requested_view)
        if row is not None:
            active_view = row
            try:
                view_params = _json.loads(row["filters_json"] or "{}") if "filters_json" in row.keys() else {}
            except (TypeError, ValueError):
                view_params = {}
            if not view_params:
                if row["organization_type"]:
                    view_params["org_type"] = row["organization_type"]
                if row["platform"]:
                    view_params["platform"] = row["platform"]
                if row["event_window"]:
                    view_params["event_window"] = row["event_window"]

    def param(key, default=""):
        return request.args[key] if key in request.args else view_params.get(key, default)

    from crm_core.growth import CONTACT_DISCOVERY_OPTIONS, scoring_is_enabled
    growth_store = SqlGrowthStore(db())
    growth_rules = growth_store.rules()
    platform_domains = growth_rules.get("platform_domains")
    scoring_enabled = scoring_is_enabled(growth_rules)
    default_filter = "qualified_unassigned" if scoring_enabled else "unassigned"
    selected = str(param("filter", default_filter)).casefold()
    if selected not in {"all", "unassigned", "qualified_unassigned", "in_window_unassigned", "assigned"}:
        selected = default_filter
    include_suppressed = show_suppressed() or str(param("show_suppressed", "")) == "1"
    rows = readable_accounts(include_suppressed=include_suppressed)
    reps = SqlAssignmentStore(db()).rep_workloads(now())
    owners = {str(rep["id"]): rep["name"] for rep in reps}
    owners.update({str(row["owner_id"]): row["owner_name"] for row in rows if row["owner_id"] and row["owner_name"]})
    owner_options = [("", "Any owner"), ("unassigned", "Unassigned"),
                     *sorted(owners.items(), key=lambda option: option[1].casefold())]
    owner = str(param("owner", ""))
    if owner not in dict(owner_options):
        owner = ""
    stage_options = sorted({row["stage"] for row in rows})
    stage = str(param("stage", ""))
    if stage not in stage_options:
        stage = ""
    organization_types = sorted({row["organization_type"] for row in rows if row["organization_type"]},
                                key=str.casefold)
    organization_type = str(param("org_type", ""))
    if organization_type not in organization_types:
        organization_type = ""
    source = str(param("source", "all"))
    if source not in dict(ASSIGNMENT_SOURCES):
        source = "all"
    sources_by_account = account_sources(db(), (row["id"] for row in rows))
    row_filter = "all" if selected == "in_window_unassigned" else selected
    filtered_rows = assignment_rows(rows, sources_by_account, SqlWorkStore(db()).qualification_scores(),
                                    row_filter, source, owner, stage, organization_type)
    min_months, max_months = load_planning_window(
        db(), current_app.config["PLANNING_MONTHS_MIN"], current_app.config["PLANNING_MONTHS_MAX"],
    )
    today_day = user_day()
    for row in filtered_rows:
        row["in_window_unassigned"] = (
            not row["owner_id"]
            and not row.get("blocked")
            and in_planning_window(row["next_event"], today_day, min_months, max_months)
        )
    if selected == "in_window_unassigned":
        filtered_rows = [row for row in filtered_rows if row["in_window_unassigned"]]
    regions = sorted({row["region"] for row in rows if row["region"]}, key=str.casefold)
    facts = {key: str(param(key, "")) for key in ("region", "platform", "event_window", "scoring_filter")}
    contact_discovery = str(param("contact_discovery", ""))
    if contact_discovery not in dict(CONTACT_DISCOVERY_OPTIONS):
        contact_discovery = ""
    facts["contact_discovery"] = contact_discovery
    for key in ("score_min", "score_max"):
        raw_score = param(key, "")
        if raw_score not in ("", None):
            try:
                parsed_score = int(raw_score)
            except (TypeError, ValueError):
                abort(400, "Enter a nonnegative fit score.")
            if parsed_score < 0:
                abort(400, "Enter a nonnegative fit score.")
            facts[key] = parsed_score
        else:
            facts[key] = None
    if all(facts[key] is not None for key in ("score_min", "score_max")) and facts["score_min"] > facts["score_max"]:
        abort(400, "The minimum fit score must be less than or equal to the maximum.")
    discovery_by_account = growth_store.contact_discovery_by_account(row["id"] for row in filtered_rows)
    filtered_rows = list(assignment_fact_matches(
        filtered_rows, today_day, platform_domains=platform_domains,
        discovery_by_account=discovery_by_account, **facts,
    ))

    company_options = sorted(
        filtered_rows, key=lambda row: (row["name"].casefold(), row["domain"], row["id"]),
    )
    requested_company = request.args.get("company", type=int)
    company = next((row for row in company_options if row["id"] == requested_company), None)
    filters = _assignment_filters()
    if company:
        filters["company"] = str(company["id"])
        filters.pop("search", None)
    else:
        filters.pop("company", None)
    results = account_list([company] if company else filtered_rows, include_fit_score=True,
                           default_sort=str(param("sort", "fit_score")),
                           search="" if company else None)
    page_accounts = {account["id"]: account for account in results["items"]}
    work_store = SqlWorkStore(db())
    contacts, _ = contact_rows(work_store, page_accounts, work_store.people_on_accounts(page_accounts), False)
    for account in page_accounts.values():
        account["lead_total"] = account["lead_unlocked"] = 0
    for contact in contacts:
        account = page_accounts[contact["account_id"]]
        account["lead_total"] += 1
        account["lead_unlocked"] += int(bool(contact["unlocked"]))
    return render_template(
        "assignment.html", **results,
        company_options=company_options, selected_company=company["id"] if company else None,
        reps=reps, selected=selected, source=source, source_options=ASSIGNMENT_SOURCES,
        assignment_filters=filters, organization_types=organization_types,
        organization_type=organization_type, owner_options=owner_options, owner=owner,
        stage_options=stage_options, stage=stage, show_suppressed=include_suppressed,
        account_request_count=SqlAccountRequestStore(db()).count(),
        regions=regions, platform_options=ASSIGNMENT_PLATFORMS, scoring_enabled=scoring_enabled,
        contact_discovery_options=CONTACT_DISCOVERY_OPTIONS,
        disqualification_reasons=DISQUALIFICATION_REASONS, saved_views=saved_views, active_view=active_view,
        planning_window=(min_months, max_months),
        in_window_unassigned_label=IN_WINDOW_UNASSIGNED_LABEL, **facts,
    )


@bp.get("/assignment/requests")
def account_requests():
    staff_required()
    return render_template("account_requests.html", **list_params(
        SqlAccountRequestStore(db()).inbox(), lambda row: f"{row['sender']} {row['note']}",
        {"recent": lambda row: -row["id"]}, "recent",
    ))


@bp.post("/my-accounts/requests")
def submit_account_request():
    connection = db()
    try:
        with transaction(connection):
            request_more_accounts(SqlAccountRequestStore(connection), g.crm_user["id"],
                                  request.form.get("action_key", ""), request.form.get("note", ""), now())
    except PermissionError as error:
        abort(403, str(error))
    except InvalidAccountRequest as error:
        abort(400, str(error))
    except AccountRequestConflict as error:
        abort(409, str(error))
    flash("Account request sent.", "success")
    filters = {"filter": "pool"} if request.form.get("filter") == "pool" else {}
    return redirect(url_for("workflow.my_accounts", **filters), code=303)


def _assignment_filters():
    return {key: request.args[key] for key in ASSIGNMENT_FILTERS if key in request.args}


def _selected_sdr(connection):
    owner_id = request.form.get("owner_id", type=int)
    require_active_owner(SqlAssignmentStore(connection), owner_id)
    return owner_id


@contextmanager
def _work_request():
    try:
        yield
    except (InvalidAccountStage, InvalidAssignment, InvalidContact, InvalidTask) as error:
        abort(400, str(error))
    except (AllocationDenied, ContactRestricted, OutreachBlocked, SalesQueueDenied, TaskAccessDenied) as error:
        abort(403, str(error) or None)
    except (AccountStageConflict, AssignmentBlocked, ContactConflict, StaleAssignment, TaskConflict) as error:
        abort(409, str(error))
    except (ContactMissing, MissingWork):
        abort(404)


@bp.post("/assignment/<int:account_id>")
def assign(account_id):
    connection = db()
    with _work_request(), transaction(connection):
        user = staff_required(connection=connection)
        account = account_required(account_id)
        require_revision(account, request.form.get("revision", type=int))
        owner_id = _selected_sdr(connection)
        assign_account(SqlAssignmentStore(connection), account, user["id"], owner_id, now())
    flash(f"Assignment saved for {account['name']}.", "success")
    return redirect(url_for("workflow.assignment", **_assignment_filters()), code=303)


def _bulk_selection():
    return bulk_selection(
        request.form.getlist("account"),
        request.form.getlist("unassigned_on_page") if request.form.get("assign_page") == "yes" else [],
    )


@bp.post("/assignment/bulk")
def assign_bulk():
    staff_required()
    connection = db()
    with _work_request():
        changes, explicit = _bulk_selection()
        with transaction(connection):
            user = staff_required(connection=connection)
            selection = ((account_required(account_id), rev) for account_id, rev in changes.items())
            count = assign_selected(SqlAssignmentStore(connection), selection, explicit,
                                    request.form.get("allow_transfer") == "yes", _selected_sdr(connection), user["id"], now())
    flash(
        f"Updated ownership for {count} {'account' if count == 1 else 'accounts'}."
        if count else "The selected accounts already have that owner.",
        "success",
    )
    return redirect(url_for("workflow.assignment", **_assignment_filters()), code=303)


@bp.post("/assignment/bulk-action")
def assign_bulk_action():
    staff_required()
    bulk_action = (request.form.get("bulk_action") or "").strip().casefold()
    reason = (request.form.get("disqualification_reason") or "").strip()
    if bulk_action not in {"nurture", "disqualified", "enrich"}:
        abort(400, "Choose Nurture, Disqualify, or Enrich contacts.")
    if bulk_action == "disqualified" and reason not in DISQUALIFICATION_REASONS:
        abort(400, "Choose a disqualification reason.")
    connection = db()
    updated = skipped = 0
    with _work_request():
        changes, _ = _bulk_selection()
        if not changes:
            abort(400, "Select at least one account first.")
        from crm_core.account_stage import PROTECTED_STAGES
        from crm_core.growth import GrowthConflict, GrowthInvalid, GrowthMissing, GrowthRestricted, request_enrichment
        from growth_store import SqlGrowthStore

        with transaction(connection):
            user = staff_required(connection=connection)
            observed = now()
            work_store = SqlWorkStore(connection)
            growth_store = SqlGrowthStore(connection)
            for account_id, expected_revision in changes.items():
                account = account_required(account_id)
                require_revision(account, expected_revision)
                if work_store.restriction_for(account_id):
                    skipped += 1
                    continue
                if bulk_action == "enrich":
                    try:
                        if request_enrichment(growth_store, account, None, user, observed=observed):
                            updated += 1
                        else:
                            skipped += 1
                    except (GrowthConflict, GrowthInvalid, GrowthMissing, GrowthRestricted, PermissionError, ValueError):
                        skipped += 1
                else:
                    if account["stage"] in PROTECTED_STAGES:
                        skipped += 1
                        continue
                    stored_reason = reason if bulk_action == "disqualified" else ""
                    if account["stage"] == bulk_action and (
                        bulk_action != "disqualified" or work_store.manual_disqualification_reason(account_id) == stored_reason
                    ):
                        skipped += 1
                        continue
                    work_store.save_account_stage(account, user["id"], bulk_action, stored_reason, observed)
                    updated += 1
    verb = "Queued contact search for" if bulk_action == "enrich" else (
        "Disqualified" if bulk_action == "disqualified" else "Moved to Nurture"
    )
    suffix = f" ({skipped} skipped due to suppression, protected stage, or eligibility.)" if skipped else ""
    flash(f"{verb} {updated} {'account' if updated == 1 else 'accounts'}.{suffix}", "success")
    return redirect(url_for("workflow.assignment", **_assignment_filters()), code=303)


@bp.post("/assignment/round-robin")
def assign_round_robin():
    user = staff_required()
    signer = URLSafeSerializer(current_app.secret_key, salt="round-robin-assignment-v2")
    confirmation = request.form.get("allocation")
    with _work_request():
        if confirmation:
            try:
                previous = signer.loads(confirmation)
            except BadSignature:
                abort(400, "Preview the round-robin allocation again before confirming.")
            require_preview_owner(previous, user["id"])
            selection, rep_ids, cap = previous["selection"], previous["rep_ids"], previous["cap"]
            rules = previous.get("rules")
            if not isinstance(rules, dict) or set(rules) != {"region", "organization_type"}:
                abort(400, "Preview the round-robin allocation again before confirming.")
        else:
            selected, _ = _bulk_selection()
            selection = [[account_id, revision] for account_id, revision in selected.items()]
            rep_ids = request.form.getlist("rep_id", type=int)
            if not rep_ids or len(rep_ids) != len(request.form.getlist("rep_id")):
                abort(400, "Choose the SDRs for the round-robin allocation.")
            rep_ids = sorted(set(rep_ids))
            cap = request.form.get("cap", type=int)
            rules = {
                "region": request.args.get("region", "").strip(),
                "organization_type": request.args.get("org_type", "").strip(),
            }
            if any(len(value) > 128 for value in rules.values()):
                abort(400, "Choose valid region and organization type rules.")

        connection = db()
        store = SqlAssignmentStore(connection)
        from crm_core.growth import scoring_is_enabled
        from growth_store import SqlGrowthStore
        with transaction(connection):
            user = staff_required(connection=connection)
            # Serialized under BEGIN IMMEDIATE (SQLite) / pg_advisory_xact_lock (PG) with toggle_scoring().
            scoring_enabled = scoring_is_enabled(SqlGrowthStore(connection).rules())
            if confirmation and "scoring_enabled" in previous and previous["scoring_enabled"] != scoring_enabled:
                raise StaleAssignment("Scoring policy changed. Preview the round-robin allocation again.")
            allow_discovered = not scoring_enabled
            accounts = ((account_required(account_id), rev) for account_id, rev in selection)
            groups, unallocated, snapshot = round_robin_plan(store.rep_workloads(now()), accounts, rep_ids, cap,
                                                             store.restriction_for, allow_discovered=allow_discovered,
                                                             **rules)
            count = len(selection) - unallocated
            if confirmation:
                apply_round_robin(store, groups, snapshot, previous["snapshot"], user["id"], now())

    if confirmation:
        flash(f"Distributed {count} {'account' if count == 1 else 'accounts'} across SDRs.", "success")
        return redirect(url_for("workflow.assignment", **_assignment_filters()), code=303)

    allocation = signer.dumps({
        "actor_id": user["id"], "selection": selection, "rep_ids": rep_ids, "cap": cap, "rules": rules,
        "snapshot": snapshot, "scoring_enabled": scoring_enabled,
    })
    return render_template(
        "assignment.html", allocation=allocation, allocation_groups=groups, allocation_count=count,
        allocation_unallocated=unallocated, allocation_cap=cap, assignment_filters=_assignment_filters(),
    )


def submitted(field, *, max_length, required=False):
    value = request.form.get(field, "").strip()
    if len(value) > max_length or (required and not value):
        abort(400, f"Enter a valid {field.replace('_', ' ')}.")
    return value


@bp.post("/accounts/<int:account_id>/stage")
def update_account_stage(account_id):
    connection = db()
    with _work_request(), transaction(connection):
        user = current_user_for_write(connection)
        account = account_required(account_id, write=True)
        changed = change_account_stage(
            SqlWorkStore(connection), account, actor_id=user["id"], occurred_at=now(),
            revision=request.form.get("revision", type=int), expected_stage=request.form.get("expected_stage"),
            stage=request.form.get("stage"), reason=request.form.get("reason"),
        )
    flash("Account stage saved." if changed else "The account already has that stage and reason.", "success")
    return redirect(url_for("account_detail", account_id=account_id), code=303)


@bp.get("/accounts/<int:account_id>/activities/new")
@bp.get("/accounts/<int:account_id>/contacts/<int:person_id>/activities/new", endpoint="contact_activity_form")
def activity_form(account_id, person_id=None):
    account = account_required(account_id, write=True)
    store = SqlWorkStore(db())
    person_key = str(person_id) if person_id is not None else request.args.get("person_id", "")
    try:
        person = contact_for_submission(SqlActivityStore(db()), account_id, person_key)
    except InvalidActivity as error:
        abort(400, str(error))
    if person and (reason := store.restriction_for(account_id, person["id"])):
        abort(403, f"Outreach is blocked. {reason}.")
    template = "activity_form.html" if request.args.get("dialog") == "1" else "activity_entry.html"
    task_id = request.args.get("task_id", type=int)
    return render_template(template, account=account, activity_person_id=person["id"] if person else None,
                           activity_contact=person if person_id is not None else None,
                           activity_task_id=task_id if task_id and task_id > 0 else None,
                           **_activity_form_context(account, store))


@bp.post("/accounts/<int:account_id>/activities")
@bp.post("/accounts/<int:account_id>/contacts/<int:person_id>/activities", endpoint="log_contact_activity")
def log_activity(account_id, person_id=None):
    connection = db()
    try:
        with transaction(connection):
            user = current_user_for_write(connection)
            account = account_required(account_id, write=True)
            if person_id is not None and "person_id" in request.form:
                abort(400, "This form uses the contact from the contact page.")
            task_id = request.form.get("task_id", type=int)
            data = ActivitySubmission(
                actor_id=user["id"], actor_timezone=user["timezone"],
                key=submitted("action_key", max_length=64, required=True), revision=request.form.get("revision", type=int),
                channel=submitted("channel", max_length=20, required=True),
                outcome=submitted("outcome", max_length=30, required=True), note=submitted("note", max_length=4000),
                person_key=str(person_id) if person_id is not None else request.form.get("person_id", ""),
                due_on=submitted("due_on", max_length=10), due_tomorrow=request.form.get("due_tomorrow") == "1",
                next_step=submitted("next_step", max_length=180),
                complete_task_id=task_id if task_id and task_id > 0 else None,
            )
            record_activity(SqlActivityStore(connection), account, data, now())
    except InvalidActivity as error:
        abort(400, str(error))
    except OutreachBlocked as error:
        abort(403, str(error))
    except (ActivityConflict, StaleAssignment) as error:
        abort(409, str(error))
    flash("Activity saved.", "success")
    anchor = "activity-heading" if data.outcome == "meeting_booked" else None
    return redirect(url_for("account_detail", account_id=account_id, _anchor=anchor), code=303)


@bp.get("/accounts/<int:account_id>/contacts/<int:person_id>")
def contact_detail(account_id, person_id):
    active_id = canonical_account_id(db(), account_id)
    account = account_required(active_id)
    store = SqlWorkStore(db())
    with _work_request():
        row, blocked = contact_for_view(store, active_id, person_id, show_suppressed())
    if active_id != account_id:
        options = {"show_suppressed": 1} if show_suppressed() else {}
        return redirect(url_for("workflow.contact_detail", account_id=active_id, person_id=person_id, **options))
    contact = dict(row, origin_label=contact_origin_label(row["origin"]),
                   linkedin_href=normalized_linkedin_profile(row["linkedin_url"]))
    activities, tasks, evidence = contact_history(store, account_id, person_id, blocked)
    local_day = account_day(account).isoformat()
    tasks = [dict(task, overdue=task_is_overdue(task, local_day)) for task in tasks]
    from campaigns import campaign_context_for_contact
    campaign_ctx = campaign_context_for_contact(db(), account, contact, blocked, user_day())
    return render_template(
        "contact.html", account=account, contact=contact, blocked=blocked, activities=activities, tasks=tasks,
        evidence=evidence, email_locked=email_locked(contact), contact_statuses=CONTACT_STATUSES,
        can_handoff=can_handoff_contact(account, blocked, store.active_ae_exists),
        task_action_key=uuid4().hex, local_day=local_day, campaign_ctx=campaign_ctx,
    )


@bp.post("/accounts/<int:account_id>/contacts")
def add_contact(account_id):
    connection = db()
    with _work_request(), transaction(connection):
        user = current_user_for_write(connection)
        account = account_required(account_id, write=True)
        add_contact_rule(SqlWorkStore(connection), account, user["id"], request.form.get("revision", type=int),
                         request.form.to_dict(), now())
    flash("Contact added.", "success")
    return redirect(url_for("account_detail", account_id=account_id), code=303)


@bp.post("/accounts/<int:account_id>/contacts/<int:person_id>")
def edit_contact(account_id, person_id):
    connection = db()
    store = SqlWorkStore(connection)
    with _work_request(), transaction(connection):
        user = current_user_for_write(connection)
        account = account_required(account_id, write=True)
        contact = find_contact(store, account_id, person_id)
        edit_contact_rule(store, account, contact, user["id"], request.form.get("revision", type=int),
                          request.form.get("details_revision", type=int), request.form.to_dict(), now())
    flash("Contact details saved.", "success")
    return redirect(url_for("workflow.contact_detail", account_id=account_id, person_id=person_id), code=303)


@bp.post("/accounts/<int:account_id>/contacts/<int:person_id>/status")
def update_contact_status(account_id, person_id):
    status = request.form.get("status", "")
    with _work_request():
        require_status(status)
        connection = db()
        store = SqlWorkStore(connection)
        with transaction(connection):
            user = current_user_for_write(connection)
            account = account_required(account_id, write=True)
            contact = find_contact(store, account_id, person_id)
            update_status(store, account, contact, user["id"], request.form.get("revision", type=int),
                          request.form.get("details_revision", type=int), request.form.get("expected_status"), status, now())
    flash("Contact status saved.", "success")
    visibility = {"show_suppressed": 1} if status == "do_not_contact" or status in BLOCKED_OUTREACH_STATUSES else {}
    return redirect(url_for("workflow.contact_detail", account_id=account_id, person_id=person_id, **visibility), code=303)


@bp.post("/accounts/<int:account_id>/tasks")
def create_task(account_id):
    title = submitted("title", max_length=180, required=True)
    due_on = submitted("due_on", max_length=10, required=True)
    key = submitted("action_key", max_length=64, required=True)
    person_key = submitted("person_id", max_length=32)
    connection = db()
    with _work_request(), transaction(connection):
        user = current_user_for_write(connection)
        account = account_required(account_id, write=True)
        data = TaskSubmission(user["id"], user["timezone"], request.form.get("revision", type=int), key, person_key,
                              title, due_on, kind=submitted("kind", max_length=20) or "other",
                              note=submitted("note", max_length=4000))
        person_id = create_task_rule(SqlWorkStore(connection), account, data, now())
    flash("Follow-up added.", "success")
    if request.form.get("return_to") == "contact" and person_id is not None:
        return redirect(url_for("workflow.contact_detail", account_id=account_id, person_id=person_id), code=303)
    return redirect(url_for("account_detail", account_id=account_id, _anchor="account-tasks-heading"), code=303)


@bp.post("/tasks/<int:task_id>")
def update_task(task_id):
    action = request.form.get("action")
    connection = db()
    store = SqlWorkStore(connection)
    return_to = {}
    with _work_request(), transaction(connection):
        user = current_user_for_write(connection)
        bucket = request.form.get("bucket")
        if bucket == "all_open":
            staff_required()
            return_to["bucket"] = bucket
            selected_sdr = _queue_sdr_id(store.sdr_queue_options(), request.form.get("sdr"))
            if selected_sdr is not None:
                return_to["sdr"] = selected_sdr
        elif bucket == "tomorrow":
            return_to["bucket"] = bucket
        task = find_task(store, task_id)
        if user["role"] == "sdr" and task["owner_id"] == user["id"]:
            account = account_rows(connection, user_day().isoformat(), task["account_id"])
            if account is None:
                abort(404)
            if not account["owner_id"]:
                abort(409, "Assign this account before recording work.")
        else:
            account = account_required(task["account_id"], write=True)
        if user["role"] == "sdr" and not can_manage_task(task, account, user["id"]):
            abort(403)
        observed = now()
        if action == "reassign":
            reassign_task(store, task, account, user, request.form.get("owner_id", type=int),
                          request.form.get("expected_owner_id", type=int), observed)
        else:
            update_task_rule(store, task, account, action, request.form.get("due_on"), user["timezone"], observed,
                             snooze_days=request.form.get("snooze_days"))
    return redirect(url_for("workflow.today", **return_to), code=303)


@bp.post("/replies/<int:activity_id>/acknowledge")
def acknowledge_reply(activity_id):
    connection = db()
    store = SqlWorkStore(connection)
    with _work_request(), transaction(connection):
        user = current_user_for_write(connection)
        activity = find_reply(store, activity_id)
        account_required(activity["account_id"], write=True)
        acknowledge_reply_rule(store, activity, user["id"], now())
    return redirect(url_for("workflow.today"), code=303)
