"""Saved account views, plays, campaign membership, and sequencer activity."""

import os
from contextlib import contextmanager

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, url_for

from campaign_store import CampaignStore, initialize
from crm_core.campaign import (
    CAMPAIGN_CHANNELS,
    CAMPAIGN_STATUSES,
    MANUAL_STEP_TYPES,
    MEMBER_STATUSES,
    PERSONA_TIERS,
    STEP_TYPE_LABELS,
    CampaignError,
    campaign_candidates,
    eligibility_reason,
    enroll,
    enroll_from_play,
    matches_view,
    record_sequence_event,
    require_campaign_access,
    save_campaign,
    save_campaign_step,
    save_view,
    update_campaign,
    update_member_status,
    update_play,
)
from crm_core.sequencer import SequencerError
from sequencer_provider import ApolloSequencerAdapter
from sequencer_store import SqlSequencerStore, SqlStopIntentStore
from workflow_store import transaction
from workflow_web import (
    account_required,
    current_user_for_write,
    db,
    list_params,
    now,
    readable_accounts,
    staff_required,
    submitted,
    user_day,
)


bp = Blueprint("campaigns", __name__)


@contextmanager
def _campaign_write():
    connection = db()
    try:
        with transaction(connection):
            yield CampaignStore(connection)
    except CampaignError as error:
        abort(error.status, str(error) or None)


def _allowed():
    try:
        require_campaign_access(g.crm_user)
    except CampaignError as error:
        abort(error.status)


def _view(store, view_id):
    view = store.view(view_id)
    if view is None:
        abort(404)
    return view


def _campaign(store, campaign_id):
    campaign = store.campaign(campaign_id)
    if campaign is None:
        abort(404)
    return campaign


def _cached_sequences(connection):
    try:
        state = SqlSequencerStore(connection).public_state()
    except Exception:
        return [], False
    return state.get("sequences", []), bool(state.get("connected"))


def _parse_min_members(raw):
    text = (raw or "").strip()
    if not text:
        return None
    if not text.isascii() or not text.isdecimal():
        abort(400, "Minimum members must be a non-negative whole number.")
    return int(text)


def _campaign_return_url(campaign_id, account_id, person_id):
    return_to = request.form.get("return_to", "")
    if return_to == "account":
        return url_for("account_detail", account_id=account_id)
    if return_to == "contact":
        return url_for("workflow.contact_detail", account_id=account_id, person_id=person_id)
    return url_for("campaigns.detail", campaign_id=campaign_id)


def campaign_context_for_account(connection, account, contacts, today):
    """Build compact campaign enrollment choices and active badges for the Account page."""
    if not g.get("crm_user") or g.crm_user["role"] not in {"admin", "manager", "sdr"}:
        return None
    store = CampaignStore(connection)
    views_by_id = {row["id"]: row for row in store.views()}
    campaigns = store.campaigns()
    memberships = {}
    active_ids = set()
    for row in store.memberships_for_account(account["id"]):
        memberships.setdefault(row["person_id"], []).append(dict(row))
        if row["status"] == "active":
            active_ids.add(row["person_id"])
    options_by_person = {}
    for person in contacts:
        blocked = bool(person.get("blocked"))
        if person["id"] in active_ids or eligibility_reason(person, account, blocked=blocked) is not None:
            options_by_person[person["id"]] = []
            continue
        options_by_person[person["id"]] = [
            dict(campaign) for campaign in campaigns
            if campaign["status"] != "done"
            and matches_view(store, account, views_by_id.get(campaign["view_id"]), today=today)
        ]
    return {"memberships": memberships, "options": options_by_person}


def campaign_context_for_contact(connection, account, contact, blocked, today):
    """Build compact campaign enrollment choices and membership history for the Contact page."""
    if not g.get("crm_user") or g.crm_user["role"] not in {"admin", "manager", "sdr"}:
        return None
    store = CampaignStore(connection)
    memberships = [dict(row) for row in store.memberships_for_person(contact["id"])]
    active = any(row["status"] == "active" for row in memberships)
    reason = eligibility_reason(contact, account, blocked=bool(blocked))
    options = []
    if not active and reason is None and account.get("owner_id"):
        views_by_id = {row["id"]: row for row in store.views()}
        options = [
            dict(campaign) for campaign in store.campaigns()
            if campaign["status"] != "done"
            and matches_view(store, account, views_by_id.get(campaign["view_id"]), today=today)
        ]
    return {"memberships": memberships, "options": options, "ineligible_reason": reason, "active": active}


@bp.get("/campaigns")
def index():
    _allowed()
    store = CampaignStore(db())
    all_views = store.views()
    plays = [row for row in all_views if row["is_play"]]
    saved_views = [row for row in all_views if not row["is_play"]]
    campaign_rows = store.campaigns()
    view_id = request.args.get("view_id", type=int)
    if view_id is not None:
        campaign_rows = [row for row in campaign_rows if row["view_id"] == view_id]
    status_filter = request.args.get("status", "")
    if status_filter in CAMPAIGN_STATUSES:
        campaign_rows = [row for row in campaign_rows if row["status"] == status_filter]
    context = list_params(campaign_rows, lambda row: f"{row['name']} {row['view_name'] or ''} {row['owner_name'] or ''}", {
        "name": lambda row: row["name"].casefold(), "recent": lambda row: -row["id"],
    }, "recent")
    sequences, sequencer_connected = _cached_sequences(db())
    return render_template(
        "campaigns_index.html",
        views=all_views,
        plays=plays,
        saved_views=saved_views,
        channels=CAMPAIGN_CHANNELS,
        statuses=CAMPAIGN_STATUSES,
        status_filter=status_filter,
        owners=store.active_owners(),
        sequences=sequences,
        sequencer_connected=sequencer_connected,
        **context,
    )


@bp.post("/campaigns/views")
def create_view():
    staff_required()
    name = submitted("name", required=True, max_length=120)
    account_type = submitted("organization_type", max_length=80)
    platform = request.form.get("platform", "")
    is_play = request.form.get("is_play") == "1"
    description = request.form.get("description", "")
    message_angle = request.form.get("message_angle", "")
    min_members = _parse_min_members(request.form.get("min_members"))
    event_window = request.form.get("event_window", "")
    saved_filters = {
        key: request.form.get(f"view_{key}", "")
        for key in (
            "filter", "source", "owner", "stage", "org_type", "region", "platform",
            "event_window", "scoring_filter", "score_min", "score_max", "show_suppressed", "sort",
        )
        if request.form.get(f"view_{key}", "")
    }
    with _campaign_write() as store:
        user = staff_required(connection=store.connection)
        view_id = save_view(
            store, name, account_type, platform, user["id"], now(),
            is_play=is_play, description=description, message_angle=message_angle,
            min_members=min_members, event_window=event_window, filters=saved_filters or None,
        )
    if request.form.get("return_to") == "assignment":
        return redirect(url_for("workflow.assignment", view=view_id), code=303)
    return redirect(url_for("campaigns.view_detail", view_id=view_id), code=303)


@bp.get("/campaigns/views/<int:view_id>")
def view_detail(view_id):
    staff_required()
    store = CampaignStore(db())
    view = _view(store, view_id)
    today = user_day()
    rows = [account for account in readable_accounts() if matches_view(store, account, view, today=today)]
    owner_filter = request.args.get("ownership", "")
    if owner_filter in {"assigned", "unassigned"}:
        rows = [row for row in rows if bool(row["owner_id"]) == (owner_filter == "assigned")]
    context = list_params(rows, lambda row: f"{row['name']} {row['domain']}", {
        "name": lambda row: row["name"].casefold(), "next_event": lambda row: row["next_event"] or "9999",
    }, "name")
    return render_template("campaigns_view.html", view=view, ownership=owner_filter, **context)


@bp.post("/campaigns/views/<int:view_id>/play")
def edit_play(view_id):
    staff_required()
    with _campaign_write() as store:
        user = staff_required(connection=store.connection)
        view = _view(store, view_id)
        update_play(
            store, view,
            name=request.form.get("name", ""),
            description=request.form.get("description", ""),
            message_angle=request.form.get("message_angle", ""),
            is_play=request.form.get("is_play") == "1",
            actor_id=user["id"],
            occurred_at=now(),
        )
    flash("Play settings saved.", "success")
    return redirect(url_for("campaigns.view_detail", view_id=view_id), code=303)


@bp.post("/campaigns")
def create_campaign():
    staff_required()
    name = submitted("name", required=True, max_length=120)
    view_id = request.form.get("view_id", type=int)
    channel = request.form.get("channel", "email")
    sequence_id = request.form.get("sequencer_sequence_id", "")
    owner_id = request.form.get("owner_id", type=int)
    status = request.form.get("status", "draft")
    with _campaign_write() as store:
        user = staff_required(connection=store.connection)
        campaign_id = save_campaign(
            store, name, view_id, user["id"], now(),
            channel=channel, sequencer_sequence_id=sequence_id, owner_id=owner_id, status=status,
        )
    return redirect(url_for("campaigns.detail", campaign_id=campaign_id), code=303)


@bp.get("/campaigns/<int:campaign_id>")
def detail(campaign_id):
    _allowed()
    store = CampaignStore(db())
    campaign = _campaign(store, campaign_id)
    view = _view(store, campaign["view_id"]) if campaign["view_id"] is not None else None
    today = user_day()
    scope = {account["id"]: account for account in readable_accounts()}
    members = [row for row in store.members(campaign_id) if row["account_id"] in scope]
    status = request.args.get("status", "")
    summaries = {key: sum(row[key] for row in members) for key in ("sent", "replies", "blocked")}
    summaries["members"] = len(members)
    summaries["active"] = sum(1 for row in members if row["status"] == "active")
    candidates = campaign_candidates(store, campaign_id, scope, view, today=today)
    tier_counts = {tier: sum(1 for row in candidates if row["persona_tier"] == tier) for tier in PERSONA_TIERS}
    sequences, sequencer_connected = _cached_sequences(db())
    sequence_lookup = {seq["id"]: seq["name"] for seq in sequences}
    context = list_params([row for row in members if not status or row["status"] == status],
                          lambda row: f"{row['person_name']} {row['account_name']}", {
        "name": lambda row: row["person_name"].casefold(), "recent": lambda row: -row["id"],
    }, "recent")
    return render_template(
        "campaigns_detail.html",
        campaign=campaign,
        view=view,
        candidates=candidates,
        tier_counts=tier_counts,
        persona_tiers=PERSONA_TIERS,
        channels=CAMPAIGN_CHANNELS,
        campaign_statuses=CAMPAIGN_STATUSES,
        member_statuses=MEMBER_STATUSES,
        owners=store.active_owners(),
        sequences=sequences,
        sequence_name=sequence_lookup.get(campaign["sequencer_sequence_id"], ""),
        sequencer_connected=sequencer_connected,
        status=status,
        summaries=summaries,
        steps=store.steps_for_campaign(campaign_id),
        manual_step_types=MANUAL_STEP_TYPES,
        step_type_labels=STEP_TYPE_LABELS,
        unresolved_stops=SqlStopIntentStore(db()).campaign_stop_intents(campaign_id),
        **context,
    )


@bp.post("/campaigns/<int:campaign_id>/steps")
def add_step(campaign_id):
    staff_required()
    raw_offset = (request.form.get("day_offset") or "").strip()
    if not raw_offset.isascii() or not raw_offset.isdecimal():
        abort(400, "Day offset must be a non-negative whole number.")
    day_offset = int(raw_offset)
    step_type = request.form.get("step_type", "")
    instruction_text = request.form.get("instruction_text", "")
    with _campaign_write() as store:
        user = staff_required(connection=store.connection)
        campaign = _campaign(store, campaign_id)
        save_campaign_step(
            store, campaign,
            day_offset=day_offset,
            step_type=step_type,
            instruction_text=instruction_text,
            actor_id=user["id"],
            occurred_at=now(),
        )
    flash("Campaign step added.", "success")
    return redirect(url_for("campaigns.detail", campaign_id=campaign_id), code=303)


@bp.post("/campaigns/<int:campaign_id>/settings")
def update_settings(campaign_id):
    staff_required()
    channel = request.form.get("channel", "")
    sequence_id = request.form.get("sequencer_sequence_id", "")
    owner_id = request.form.get("owner_id", type=int)
    status = request.form.get("status", "")
    with _campaign_write() as store:
        user = staff_required(connection=store.connection)
        campaign = _campaign(store, campaign_id)
        update_campaign(
            store, campaign,
            channel=channel,
            sequencer_sequence_id=sequence_id,
            owner_id=owner_id,
            status=status,
            actor_id=user["id"],
            occurred_at=now(),
        )
    flash("Campaign settings saved.", "success")
    return redirect(url_for("campaigns.detail", campaign_id=campaign_id), code=303)


@bp.post("/campaigns/<int:campaign_id>/enroll-play")
def enroll_play(campaign_id):
    staff_required()
    selected_tiers = request.form.getlist("persona_tiers")
    today = user_day()
    with _campaign_write() as store:
        user = staff_required(connection=store.connection)
        campaign = _campaign(store, campaign_id)
        view = _view(store, campaign["view_id"]) if campaign["view_id"] is not None else None
        scope = {account["id"]: account for account in readable_accounts()}
        result = enroll_from_play(
            store, campaign, view, scope, selected_tiers, user["id"], now(), today=today,
        )
    flash(
        f"Local membership updated: {result['added']} added, {result['reactivated']} reactivated, "
        f"{result['skipped']} skipped. Contacts are not automatically pushed to Apollo.",
        "success",
    )
    return redirect(url_for("campaigns.detail", campaign_id=campaign_id), code=303)


@bp.post("/campaigns/<int:campaign_id>/members")
def add_member(campaign_id):
    _allowed()
    person_id = request.form.get("person_id", type=int)
    today = user_day()
    with _campaign_write() as store:
        user = current_user_for_write(store.connection)
        _allowed()
        campaign = _campaign(store, campaign_id)
        person = store.person(person_id)
        if person is None:
            abort(400, "Choose an eligible contact.")
        account = account_required(person["account_id"], write=True)
        view = _view(store, campaign["view_id"]) if campaign["view_id"] is not None else None
        enroll(store, campaign, person, account, view, user["id"], now(), today=today)
    flash("Campaign membership saved locally. Contacts are not automatically pushed to Apollo.", "success")
    return redirect(_campaign_return_url(campaign_id, account["id"], person["id"]), code=303)


@bp.post("/campaigns/<int:campaign_id>/members/<int:member_id>/status")
def change_member_status(campaign_id, member_id):
    _allowed()
    status = request.form.get("status", "")
    removed_reason = request.form.get("removed_reason", "")
    with _campaign_write() as store:
        user = current_user_for_write(store.connection)
        _allowed()
        campaign = _campaign(store, campaign_id)
        member = store.member_by_id(campaign_id, member_id)
        if member is None:
            abort(404)
        account_required(member["account_id"], write=True)
        update_member_status(
            store, campaign, member,
            status=status, removed_reason=removed_reason,
            actor_id=user["id"], occurred_at=now(),
        )
    flash("Campaign member status updated locally.", "success")
    return redirect(url_for("campaigns.detail", campaign_id=campaign_id), code=303)


@bp.post("/api/sequencer/events")
def receive_event():
    try:
        secret = SqlSequencerStore(db()).stored_webhook_secret()
    except SequencerError as error:
        abort(503, str(error))
    if not secret:
        secret = current_app.config.get("CRM_SEQ_WEBHOOK_SECRET") or os.environ.get("CRM_SEQ_WEBHOOK_SECRET")
    if not secret:
        abort(503, "The live sequencer connection is pending.")
    adapter = current_app.config.get("SEQUENCER_ADAPTER") or ApolloSequencerAdapter()
    try:
        events = adapter.verify_and_parse_webhook(request.get_data(cache=True), request.headers, secret)
    except SequencerError as error:
        abort(error.status, str(error))
    recorded_any = False
    with _campaign_write() as store:
        for event in events:
            if record_sequence_event(store, event, now()):
                recorded_any = True
    return (jsonify(status="recorded"), 201) if recorded_any else jsonify(status="already_recorded")
