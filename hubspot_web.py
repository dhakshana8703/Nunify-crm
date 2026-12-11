"""Admin controls for the R3-01 HubSpot test-account configuration."""

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for

from crm_core.hubspot import HubSpotSettings, require_admin
from hubspot_provider import HubSpotProvider
from hubspot_store import SqlHubSpotStore
from workflow_web import current_user_for_write, db, now


bp = Blueprint("hubspot", __name__, url_prefix="/admin/hubspot")


@bp.before_request
def authorize():
    actor = current_user_for_write(db()) if request.method == "POST" else g.crm_user
    require_admin(actor)


@bp.after_request
def private_settings(response):
    response.cache_control.no_store = True
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def service():
    provider = current_app.config.get("HUBSPOT_PROVIDER")
    return HubSpotSettings(
        SqlHubSpotStore(db()), provider if provider is not None else HubSpotProvider(),
        current_app.config["CRM_HUBSPOT_TEST_ACCOUNT_ID"],
    )


@bp.errorhandler(PermissionError)
def permission_denied(error):
    return render_template(
        "workflow_error.html", title="Forbidden", message="Only an administrator can manage HubSpot settings.",
    ), 403


@bp.errorhandler(ValueError)
def invalid_settings(error):
    # The use cases and provider adapter return credential-free, operator-facing errors.
    return render_page(str(error)), 400


def render_page(error=None):
    store = SqlHubSpotStore(db())
    return render_template(
        "hubspot_settings.html", settings=service().state(g.crm_user), error=error,
        default_ae_id=store.default_ae_id(),
        expected_account_id=current_app.config["CRM_HUBSPOT_TEST_ACCOUNT_ID"],
    )


def revision():
    value = request.form.get("revision", type=int)
    if value is None or value < 0:
        raise ValueError("Reload HubSpot settings and try again.")
    return value


def saved(message):
    flash(message, "success")
    return redirect(url_for("hubspot.index"), code=303)


@bp.get("")
def index():
    return render_page()


@bp.post("/connection")
def connect():
    service().connect(g.crm_user, revision(), request.form.get("service_key", ""), now())
    return saved("Connection verified. HubSpot pipelines, stages and owners have been refreshed.")


@bp.post("/settings")
def save_settings():
    service().settings(
        g.crm_user, revision(), request.form.get("pipeline_id", ""), request.form.get("stage_id", ""),
        request.form.get("deal_name_template", ""), now(),
    )
    return saved("Deal settings saved.")


@bp.post("/mappings/<int:user_id>")
def save_mapping(user_id):
    service().mapping(
        g.crm_user, revision(), user_id, request.form.get("owner_id", ""), request.form.get("region", ""), now(),
    )
    return saved("AE mapping saved.")


@bp.post("/properties")
def create_properties():
    result = service().properties(g.crm_user, revision(), now())
    return saved(f"Outbound properties checked. {result['created']} created. {result['existing']} already present.")


@bp.post("/routing")
def save_routing():
    value = request.form.get("default_ae_id")
    if value is None or (value and not (value.isascii() and value.isdecimal() and len(value) <= 19
                                        and 0 < int(value) < 2**63)):
        raise ValueError("Choose a default AE from the list.")
    service().default_ae(g.crm_user, revision(), int(value) if value else None, now())
    return saved("Default AE saved.")
