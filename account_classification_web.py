"""Flask inbound adapter for Admin classification rules, low-confidence review, and reclassification."""

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from account_classification_store import SqlAccountClassificationStore
from crm_core.account_classification import (
    apply_classification_backfill,
    plan_classification_backfill,
    rule_label,
    validate_config,
)
from crm_core.account_profile import ORGANIZATION_TYPES
from workflow_store import audit, transaction
from workflow_web import current_user_for_write, db, now, staff_required


bp = Blueprint("account_classification", __name__)


def _admin_required(*, connection=None):
    actor = current_user_for_write(connection) if connection is not None else g.crm_user
    if actor["role"] != "admin":
        abort(403)
    return actor


def _format_industry_rules(rules):
    return "\n".join(f"{industry} = {target}" for industry, target in sorted((rules or {}).items()))


@bp.get("/account-classification")
def index():
    actor = staff_required()
    store = SqlAccountClassificationStore(db())
    cfg = store.config()
    accounts = store.accounts()
    plan = plan_classification_backfill(accounts, store.signals(), cfg)
    pending = [dict(row, rule_label=rule_label(row["type_rule"])) for row in store.pending_review()]
    counts = store.counts_by_type()
    return render_template(
        "account_classification.html",
        counts=counts,
        preview=plan,
        pending=pending,
        config=cfg,
        can_edit=(actor["role"] == "admin"),
        organization_types=ORGANIZATION_TYPES,
        agency_domains_text="\n".join(cfg["agency_domains"]),
        organizer_domains_text="\n".join(cfg["organizer_domains"]),
        association_keywords_text=", ".join(cfg["association_keywords"]),
        agency_keywords_text=", ".join(cfg["agency_keywords"]),
        organizer_keywords_text=", ".join(cfg["organizer_keywords"]),
        industry_rules_text=_format_industry_rules(cfg["industry_rules"]),
    )


@bp.post("/account-classification/settings")
def save_settings():
    connection = db()
    try:
        with transaction(connection):
            actor = _admin_required(connection=connection)
            store = SqlAccountClassificationStore(connection)
            previous = store.config()
            updated = validate_config(
                agency_domains=request.form.get("agency_domains", ""),
                organizer_domains=request.form.get("organizer_domains", ""),
                association_keywords=request.form.get("association_keywords", ""),
                agency_keywords=request.form.get("agency_keywords", ""),
                organizer_keywords=request.form.get("organizer_keywords", ""),
                industry_rules=request.form.get("industry_rules", ""),
            )
            store.save_config(updated)
            audit(connection, actor["id"], None, "classification_settings_saved",
                  {"before": previous, "after": updated}, now())
    except ValueError as error:
        abort(400, str(error))
    flash("Classification rules saved. Re-run classification to apply updates to existing accounts.", "success")
    return redirect(url_for("account_classification.index"), code=303)


@bp.post("/account-classification/rerun")
def rerun():
    connection = db()
    try:
        with transaction(connection):
            actor = _admin_required(connection=connection)
            store = SqlAccountClassificationStore(connection)
            result = apply_classification_backfill(store, expected=None, actor_id=actor["id"], observed=now())
    except PermissionError:
        abort(403)
    summary = result["summary"]
    breakdown = ", ".join(f"{kind}: {count}" for kind, count in summary["counts"].items()) or "none"
    flash(
        f"Updated {summary['updated']} accounts ({breakdown}). Pending review: {summary['pending_review']}.",
        "success",
    )
    return redirect(url_for("account_classification.index"), code=303)


@bp.post("/account-classification/<int:account_id>/confirm")
def confirm_account(account_id):
    connection = db()
    with transaction(connection):
        actor = _admin_required(connection=connection)
        confirmed = SqlAccountClassificationStore(connection).confirm_classification(account_id, actor["id"], now())
        if confirmed is None:
            abort(404)
    flash(f"Confirmed {confirmed['name']} as {confirmed['organization_type']}.", "success")
    nxt = request.form.get("next")
    if nxt == "account":
        return redirect(url_for("account_detail", account_id=account_id), code=303)
    if nxt == "source_review":
        return redirect(url_for("source_review.index", _anchor="classification-review-heading"), code=303)
    return redirect(url_for("account_classification.index"), code=303)
