"""Flask adapters for temporary rep coverage and durable AE handoffs."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for

from crm_core.account_stage import TERMINAL_STAGES
from crm_core.handoffs import (
    MANAGEMENT, POSITIVE_OUTCOMES, DeliveryFailure, HandoffConflict, HandoffMissing, HandoffRestricted,
    InvalidHandoff, deliver_pending_handoff, end_coverage, handoff_payload_for_contact, handoff_scope,
    parse_local_time, prepare_handoff,
    qualifies_booked_meeting,
    queue_handoff, reaching_contacts, requeue_failed_handoff, require_ae_visibility, require_handoff_requester,
    schedule_coverage, validate_coverage_window,
)
from crm_core.hubspot_delivery import HubSpotDelivery
from crm_core.handoff_reroute import reroute_handoff
from handoff_email import configured_email_delivery
from handoff_reroute_store import SqlHandoffRerouteStore
from handoff_store import OfflineAEProvider, SqlHandoffStore, initialize
from hubspot_delivery_provider import HubSpotDeliveryProvider
from hubspot_delivery_store import SqlHubSpotDeliveryStore
from hubspot_store import SqlHubSpotStore
from workflow_store import timestamp, utcnow
from workflow_web import account_required, current_user_for_write, db, now as request_now, staff_required

bp = Blueprint("sales_extensions", __name__)
_hubspot_recovery = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hubspot-handoff")


def _display_local(value, viewer):
    if value is None:
        return None
    return datetime.fromisoformat(value).astimezone(ZoneInfo(viewer["timezone"])).strftime("%b %d, %Y %H:%M %Z")


@contextmanager
def _errors():
    try:
        yield
    except InvalidHandoff as error:
        abort(400, description=str(error))
    except HandoffConflict as error:
        abort(409, description=str(error))
    except HandoffRestricted as error:
        abort(403, description=str(error) or None)
    except HandoffMissing:
        abort(404)


def _handoff_user():
    user = g.get("crm_user")
    if user is None:
        abort(401)
    return user


def workspace_handoff_count(user):
    if user and user["role"] in MANAGEMENT:
        return SqlHandoffStore(db()).pending_hubspot_count()
    return 0


def _deliver_handoff_email(store, handoff_id):
    provider = configured_email_delivery(store)
    if provider is not None:
        deliver_pending_handoff(store, provider, clock=request_now, handoff_id=handoff_id)


def _push_to_hubspot(handoff_id, *, actor=None):
    account_id = current_app.config.get("CRM_HUBSPOT_TEST_ACCOUNT_ID")
    store = SqlHubSpotDeliveryStore(db(), actor_id=actor["id"] if actor is not None else None)
    if not account_id or not store.connected():
        return "unconfigured"
    provider = current_app.config.get("HUBSPOT_DELIVERY_PROVIDER")
    result = HubSpotDelivery(
        store,
        provider if provider is not None else HubSpotDeliveryProvider(),
        account_id, clock=request_now,
    ).push(handoff_id, actor=actor)
    if result in ("pushed", "failed"):
        waiting = store.waiting_after(handoff_id)
        if waiting is not None:
            try:
                _hubspot_recovery.submit(_resume_waiting, current_app._get_current_object(), waiting)
            except RuntimeError:  # The process is shutting down; the waiting row stays retryable.
                current_app.logger.warning("HubSpot handoff recovery was interrupted. Review pending handoffs.")
    return result


def _resume_waiting(app, handoff_id):
    with app.app_context():
        try:
            _push_to_hubspot(handoff_id)
        except Exception:
            app.logger.warning("HubSpot handoff recovery was interrupted. Review pending handoffs.")


def account_context(connection, account, user):
    store = SqlHandoffStore(connection)
    account_id = account["id"]
    at = timestamp(request_now())
    coverages = store.account_coverages(account_id, at)
    contacts = reaching_contacts(store, account_id) if account["stage"] not in TERMINAL_STAGES else []
    return {
        "manage": user["role"] in MANAGEMENT,
        "rep_options": store.users("sdr"),
        "ae_options": store.users("ae"),
        "contacts": contacts,
        "meeting_contact_ids": {contact["id"] for contact in contacts if qualifies_booked_meeting(contact)},
        "coverages": [dict(row, active=row["starts_at"] <= at, starts_local=_display_local(row["starts_at"], user),
                           ends_local=_display_local(row["ends_at"], user)) for row in coverages],
        "handoffs": store.account_handoffs(account_id),
        "positive_outcomes": POSITIVE_OUTCOMES,
    }


@bp.post("/accounts/<int:account_id>/coverages")
def create_coverage(account_id):
    at = request_now()
    connection = db()
    store = SqlHandoffStore(connection)
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        starts_at = parse_local_time(request.form.get("starts_at", ""), user)
        ends_at = parse_local_time(request.form.get("ends_at", ""), user)
        validate_coverage_window(starts_at, ends_at, at)
        account = account_required(account_id, write=True)
        schedule_coverage(store, account, request.form.get("revision", type=int),
                          request.form.get("rep_id", type=int), starts_at, ends_at, user["id"], observed=at)
    flash("Coverage scheduled.")
    return redirect(url_for("account_detail", account_id=account_id), code=303)


@bp.post("/accounts/<int:account_id>/coverages/<int:coverage_id>/cancel")
def cancel_coverage(account_id, coverage_id):
    at = request_now()
    connection = db()
    store = SqlHandoffStore(connection)
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        account = account_required(account_id, write=True)
        end_coverage(store, account, request.form.get("revision", type=int), coverage_id, user["id"], observed=at)
    flash("Coverage ended.")
    return redirect(url_for("account_detail", account_id=account_id), code=303)


@bp.post("/accounts/<int:account_id>/handoffs")
def create_handoff(account_id):
    _handoff_user()
    at = request_now()
    connection = db()
    store = SqlHandoffStore(connection)
    with _errors(), store.atomic():
        user = current_user_for_write(connection)
        require_handoff_requester(user)
        account = account_required(account_id, write=True)
        suggested = request.form.get("ae_id", "")
        suggested_id = request.form.get("ae_id", type=int)
        if suggested and suggested_id is None:
            raise InvalidHandoff("Choose a listed AE or select Route automatically.")
        submission = prepare_handoff(
            request.form.get("person_id", type=int), suggested_id,
            request.form.get("outcome", ""), request.form.get("context", "").strip(),
            request.form.get("next_step", "").strip(), request.form.get("meeting_at", ""), user,
        )
        handoff_id, changed = queue_handoff(
            store, account, request.form.get("revision", type=int), submission, user["id"], observed=at,
        )
    if changed:
        flash("A handoff already exists for this contact. Review its saved next step.")
    elif account["stage"] not in TERMINAL_STAGES:
        _deliver_handoff_email(store, handoff_id)
    if store.created_handoff_id == handoff_id:
        _push_to_hubspot(handoff_id)
    return redirect(url_for("sales_extensions.handoff_detail", handoff_id=handoff_id), code=303)


@bp.get("/handoffs")
def handoffs():
    user = _handoff_user()
    filters = {"search": request.args.get("search", "").strip(), "status": request.args.get("status", ""),
               "hubspot_status": request.args.get("hubspot_status", ""),
               "sort": request.args.get("sort", "recent"), "size": request.args.get("size", 25, type=int)}
    if filters["size"] not in {25, 50, 100}:
        filters["size"] = 25
    with _errors():
        scope = handoff_scope(user)
    records, page, pages = SqlHandoffStore(db()).list_handoffs(
        scope, user["id"], request_now(), filters, request.args.get("page", 1, type=int),
    )
    return render_template("sales_handoffs.html", handoffs=records, filters=filters, page=page, pages=pages,
                           outcomes=POSITIVE_OUTCOMES, deal_stages=SqlHubSpotStore(db()).deal_stage_labels())


@bp.get("/handoffs/<int:handoff_id>")
def handoff_detail(handoff_id):
    user = _handoff_user()
    store = SqlHandoffStore(db())
    handoff = store.handoff_detail(handoff_id)
    if handoff is None:
        abort(404)
    if user["role"] == "ae":
        with _errors():
            require_ae_visibility(handoff, user)
    else:
        account_required(handoff["account_id"])
    contact = store.contact(handoff["account_id"], handoff["person_id"])
    payload = handoff_payload_for_contact(handoff["payload"], contact)
    for activity in payload["conversation"]:
        activity["when_local"] = _display_local(activity["occurred_at"], user)
    manage = user["role"] in MANAGEMENT
    restricted = store.blocked(handoff["account_id"], handoff["person_id"])
    return render_template("sales_handoff.html", handoff=handoff, payload=payload,
                           meeting_local=_display_local(handoff["meeting_at"], user),
                           managed_by_user=manage, outcomes=POSITIVE_OUTCOMES, outreach_restricted=restricted,
                           deal_stages=SqlHubSpotStore(db()).deal_stage_labels(),
                           reroute_options=store.users("ae") if manage and not restricted else (),
                           reroute=SqlHandoffRerouteStore(db()).status(handoff_id) if manage else None)


@bp.post("/handoffs/<int:handoff_id>/reroute")
def change_receiving_ae(handoff_id):
    connection = db()
    actor = staff_required(connection=connection)
    handoff = SqlHandoffStore(connection).handoff_detail(handoff_id)
    if handoff is None:
        abort(404)
    account_required(handoff["account_id"], write=True)
    ae_id = request.form.get("ae_id", type=int)
    previous = request.form.get("expected_ae_id", type=int)
    version = request.form.get("expected_version", type=int)
    if ae_id is None or not 0 < ae_id < 2**63:
        abort(400, description="Choose an active receiving AE.")
    if previous is None or not 0 < previous < 2**63 or version is None or not 0 <= version < 2**63:
        abort(400, description="Reload the handoff before changing its receiving AE.")
    provider = current_app.config.get("HUBSPOT_DELIVERY_PROVIDER")
    with _errors():
        result = reroute_handoff(
            SqlHandoffRerouteStore(connection), provider if provider is not None else HubSpotDeliveryProvider(),
            current_app.config.get("CRM_HUBSPOT_TEST_ACCOUNT_ID"), handoff_id=handoff_id, actor_id=actor["id"],
            ae_id=ae_id, expected_ae_id=previous, expected_version=version, clock=request_now,
        )
    if result == "failed":
        flash("Receiving AE saved. Review the HubSpot owner update below.", "error")
    elif result == "synced":
        flash("Receiving AE saved and HubSpot deal owner confirmed.")
    elif result == "changed":
        flash("Receiving AE saved.")
    return redirect(url_for("sales_extensions.handoff_detail", handoff_id=handoff_id), code=303)


@bp.post("/handoffs/<int:handoff_id>/retry")
def retry_handoff(handoff_id):
    connection = db()
    store = SqlHandoffStore(connection)
    with _errors(), store.atomic():
        user = staff_required(connection=connection)
        changed = requeue_failed_handoff(store, handoff_id, user["id"], observed=request_now())
    if changed:
        flash("Handoff queued for delivery.")
        _deliver_handoff_email(store, handoff_id)
    return redirect(url_for("sales_extensions.handoff_detail", handoff_id=handoff_id), code=303)


@bp.post("/handoffs/<int:handoff_id>/hubspot/retry")
def retry_hubspot(handoff_id):
    actor = current_user_for_write(db())
    if actor["role"] != "admin":
        abort(403)
    handoff = SqlHandoffStore(db()).handoff_detail(handoff_id)
    if handoff is None:
        abort(404)
    if handoff["delivery_id"] is None:
        abort(409, description="This handoff was created before automatic HubSpot delivery.")
    try:
        outcome = _push_to_hubspot(handoff_id, actor=actor)
    except PermissionError:
        abort(403)
    if outcome == "busy":
        flash("HubSpot delivery is in progress. Refresh this page to see the result.")
    elif outcome == "unconfigured":
        flash("Test and save the developer account connection in HubSpot settings before retrying.")
    return redirect(url_for("sales_extensions.handoff_detail", handoff_id=handoff_id), code=303)


def deliver_one(connection, provider, *, clock=utcnow, lease_seconds=60):
    return deliver_pending_handoff(SqlHandoffStore(connection), provider, clock=clock, lease_seconds=lease_seconds)
