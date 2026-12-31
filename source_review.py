"""Review staged source evidence in Flask."""

import json

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from account_facts_store import crm_business_day
from crm_core.account_profile import ORGANIZATION_TYPES
from crm_core.source_review import (
    LINKED_EDIT_FIELDS, RECOVERY_CLASS_LABELS, SOURCES, ReviewError,
    decide as apply_decision, edit_linked_record, identity, source_row_id, version,
)
from source_review_store import ReviewStore, initialize, replay_result
from workflow_store import transaction
from workflow_web import db, now, staff_required


bp = Blueprint("source_review", __name__)


@bp.get("/source-review")
def index():
    staff_required()
    store = ReviewStore(db())
    source = request.args.get("source", "")
    if source not in SOURCES:
        source = ""
    scope = request.args.get("state", "open")
    if scope not in {"all", "open", "held", "excluded", "linked"}:
        scope = "open"
    result = request.args.get("result", "")
    if result not in {"review", "invalid"}:
        result = ""
    search = request.args.get("search", "").strip().casefold()[:200]
    run_id = request.args.get("run_id", type=int)
    sort = request.args.get("sort", "newest")
    if sort not in {"newest", "oldest", "name"}:
        sort = "newest"
    size = request.args.get("page_size", 25, type=int)
    size = size if size in {25, 50, 100} else 25
    items, pagination = store.page(source, scope, result, search, run_id, sort, size,
                                   request.args.get("page", 1, type=int))
    from account_classification_store import SqlAccountClassificationStore, has_classification_columns
    from crm_core.account_classification import rule_label

    connection = db()
    pending_classifications = (
        [dict(row, rule_label=rule_label(row["type_rule"]))
         for row in SqlAccountClassificationStore(connection).pending_review()]
        if has_classification_columns(connection)
        else []
    )
    return render_template("source_review.html", items=items, sources=SOURCES, selected=source, scope=scope,
                           result=result, search=search, sort=sort, run_id=run_id, pagination=pagination,
                           recovery_labels=RECOVERY_CLASS_LABELS,
                           pending_classifications=pending_classifications,
                           classification_review_count=len(pending_classifications),
                           organization_types=ORGANIZATION_TYPES)


@bp.get("/source-review/<int:run_id>/<int:row_number>")
def detail(run_id, row_number):
    staff_required()
    store = ReviewStore(db())
    row = store.review_row(run_id, row_number)
    if row is None:
        abort(404, "This row is unavailable for review.")
    payload = json.loads(row["payload_json"])
    details = payload.get("details") or {}
    source_id = source_row_id(row, payload)
    existing = store.existing_link(row["source_slug"], source_id) if source_id else None
    linked_rec = store.linked_record(row["source_slug"], source_id) if source_id and existing else None
    organizer, host = identity(row, payload)
    candidate_domain = details.get("candidate_domain", "")
    recovery_class = details.get("recovery_class", "")
    lookup_host = host or candidate_domain
    search = request.args.get("account_search", "").strip()[:200]
    candidate_accounts = store.candidates(search, lookup_host, organizer)
    suggested_account_id = (
        candidate_accounts[0]["id"]
        if recovery_class == "directory_merge_candidate" and not search and len(candidate_accounts) == 1
        else None
    )
    return render_template(
        "source_review_detail.html", row=row, payload=payload, source_name=SOURCES[row["source_slug"]],
        organizer=organizer, host=host, candidate_domain=candidate_domain,
        recovery_label=RECOVERY_CLASS_LABELS.get(recovery_class, ""),
        recovery_flags=details.get("recovery_flags") or [],
        extraction_flags=json.loads(row["validation_flags"]),
        alternate_domains=details.get("alternate_domains") or [],
        organization_types=ORGANIZATION_TYPES,
        search=search, accounts=candidate_accounts, suggested_account_id=suggested_account_id,
        version=version(row), existing=existing, can_link=bool(source_id) and not existing,
        linked_details=linked_rec["details"] if linked_rec else None,
        linked_edit_fields=LINKED_EDIT_FIELDS[row["source_slug"]],
    )


@bp.post("/source-review/<int:run_id>/<int:row_number>")
def decide(run_id, row_number):
    state = request.form.get("decision")
    connection = db()
    try:
        with transaction(connection):
            user = staff_required(connection=connection)
            if state == "created" and user["role"] != "admin":
                abort(403, "Only admins can create accounts from source review.")
            observed = now()
            apply_decision(
                ReviewStore(connection), run_id, row_number, state, request.form.get("reason", ""),
                request.form.get("version"), request.form.get("evidence_url", ""),
                request.form.get("corrected_name", ""), request.form.get("account_id", type=int),
                user["id"], observed,
                new_domain=request.form.get("new_domain", ""),
                new_name=request.form.get("new_name", ""),
                organization_type=request.form.get("organization_type", "Unknown"),
                start_date=request.form.get("start_date", ""),
                end_date=request.form.get("end_date", ""),
                validation_day=crm_business_day(observed),
            )
    except ReviewError as error:
        abort(error.status, str(error))
    flash({
        "held": "Kept in review.",
        "excluded": "Excluded from source promotion.",
        "linked": "Source evidence linked to the existing account.",
        "created": "New account created and source evidence linked.",
    }[state], "success")
    return redirect(url_for("source_review.detail", run_id=run_id, row_number=row_number), code=303)


@bp.post("/source-review/<int:run_id>/<int:row_number>/edit-linked")
def edit_linked(run_id, row_number):
    connection = db()
    try:
        with transaction(connection):
            user = staff_required(connection=connection)
            if user["role"] != "admin":
                abort(403, "Only admins can edit linked source records.")
            observed = now()
            row = ReviewStore(connection).review_row(run_id, row_number)
            if row is None:
                abort(404, "This row is unavailable for review.")
            allowed = LINKED_EDIT_FIELDS[row["source_slug"]]
            edits = {field: request.form[field] for field in allowed if field in request.form}
            edit_linked_record(
                ReviewStore(connection), run_id, row_number, edits,
                request.form.get("reason", ""), request.form.get("version"),
                user["id"], observed, validation_day=crm_business_day(observed),
            )
    except ReviewError as error:
        abort(error.status, str(error))
    flash("Linked source record updated. Original evidence preserved.", "success")
    return redirect(url_for("source_review.detail", run_id=run_id, row_number=row_number), code=303)
