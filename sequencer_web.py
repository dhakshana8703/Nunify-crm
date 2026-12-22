"""Admin controls for R5-01 Apollo sequencer settings."""

import os

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for

from crm_core.sequencer import (
    CUSTOM_FIELD_KEYS,
    CUSTOM_FIELD_LABELS,
    SequencerError,
    SequencerSettingsService,
    require_admin,
)
from sequencer_provider import ApolloSequencerAdapter
from sequencer_store import SqlSequencerStore
from workflow_web import current_user_for_write, db, now


bp = Blueprint("sequencer", __name__, url_prefix="/admin/sequencer")


@bp.before_request
def authorize():
    actor = current_user_for_write(db()) if request.method == "POST" else g.crm_user
    require_admin(actor)


@bp.after_request
def private_settings(response):
    response.cache_control.no_store = True
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def configured_adapter():
    adapter = current_app.config.get("SEQUENCER_ADAPTER")
    return adapter if adapter is not None else ApolloSequencerAdapter()


def env_apollo_key():
    return current_app.config.get("APOLLO_API_KEY") or os.environ.get("APOLLO_API_KEY", "")


def service():
    return SequencerSettingsService(
        SqlSequencerStore(db()),
        configured_adapter(),
        env_api_key_getter=env_apollo_key,
    )


@bp.errorhandler(PermissionError)
def permission_denied(_error):
    return render_template(
        "workflow_error.html",
        title="Forbidden",
        message="Only an administrator can manage sequencer settings.",
    ), 403


@bp.errorhandler(SequencerError)
def invalid_settings(error):
    return render_page(str(error)), error.status


def render_page(error=None):
    env_webhook_configured = bool(
        current_app.config.get("CRM_SEQ_WEBHOOK_SECRET") or os.environ.get("CRM_SEQ_WEBHOOK_SECRET")
    )
    return render_template(
        "sequencer_settings.html",
        settings=service().state(g.crm_user),
        field_keys=CUSTOM_FIELD_KEYS,
        field_labels=CUSTOM_FIELD_LABELS,
        env_webhook_configured=env_webhook_configured,
        error=error,
    )


def revision():
    value = request.form.get("revision", type=int)
    if value is None or value < 0:
        raise SequencerError("Reload sequencer settings and try again.")
    return value


def saved(message):
    flash(message, "success")
    return redirect(url_for("sequencer.index"), code=303)


@bp.get("")
def index():
    return render_page()


@bp.post("/connection")
def connect():
    snapshot = service().connect(
        g.crm_user,
        revision(),
        api_key=request.form.get("api_key", ""),
        webhook_secret=request.form.get("webhook_secret", ""),
        at=now(),
    )
    message = (
        f"Apollo connection verified. {len(snapshot.sequences)} sequence(s) and "
        f"{len(snapshot.mailboxes)} sending mailbox(es) loaded."
    )
    if not snapshot.custom_fields_available:
        message += " Custom field definitions could not be read with this key."
    return saved(message)


@bp.post("/preferences")
def save_preferences():
    field_map = {
        key: request.form.get(f"field_{key}", "")
        for key in CUSTOM_FIELD_KEYS
    }
    service().save_preferences(
        g.crm_user,
        revision(),
        request.form.get("default_email_account_id", ""),
        field_map,
        now(),
    )
    return saved("Apollo sequencer preferences saved.")
