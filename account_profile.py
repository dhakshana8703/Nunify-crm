"""Flask adapter for saved account facts and organization type edits."""

from flask import Blueprint, abort, flash, redirect, request, url_for

from account_classification_store import SqlAccountClassificationStore, has_classification_columns
from account_store import SqlAccountProfile
from crm_core.account_classification import rule_label
from crm_core.account_profile import OrganizationTypeConflict, describe_profile, set_organization_type, validate_organization_type
from crm_core.fit_scoring import is_unrecognized_platform
from growth_store import SqlGrowthStore
from organization_identity import normalize_dns_hostname
from workflow_store import transaction
from workflow_web import account_required, db, now, staff_required


bp = Blueprint("account_profile", __name__)


def context(connection, account, listings):
    profile_store = SqlAccountProfile(connection)
    qualification, cvent = profile_store.evidence(account["id"])
    crawl_platform = profile_store.has_crawl_platform(account["id"])
    profile = describe_profile(listings, qualification, cvent=cvent)
    profile.update(events_per_year=None, region=None, cvent_confirmed=cvent,
                   website_host=normalize_dns_hostname(account["domain"] or ""))
    if account.get("facts_as_of"):
        platform = account["platform"]
        confidence = account["platform_confidence"]
        labels = {
            "cvent": "Cvent",
            "other_detected": account["platform_detail"] or "Other detected",
            "none": "None",
            "unknown": "Unknown",
        }
        label = None
        if confidence == "confirmed":
            label = ("Confirmed by event evidence" if cvent else "Confirmed by Cvent company evidence"
                     if platform == "cvent" else "Confirmed")
        elif confidence == "detected":
            has_qual_platform = any(
                isinstance(item, dict) and str(item.get("label", "")).startswith("Registration platform - ")
                for item in ((qualification or {}).get("signals") or ())
            )
            if crawl_platform:
                label = "Detected by website crawl"
            else:
                label = "Detected in saved website evidence" if has_qual_platform else "Detected in saved upload evidence"
        profile.update(platform=labels[platform], platform_confidence=label,
                       unrecognized_platform=is_unrecognized_platform(
                           platform, account.get("platform_detail"),
                           SqlGrowthStore(connection).rules().get("platform_domains"),
                       ),
                       cvent_confirmed=cvent or (platform == "cvent" and confidence == "confirmed"),
                       country=account["country"], region=account["region"],
                       members=account["members"], events_per_year=account["events_per_year"])
    else:
        raw_platform = str(profile.get("platform") or "").strip()
        if raw_platform.startswith("Other detected"):
            detail = raw_platform.removeprefix("Other detected").strip()
            if detail.startswith("(") and detail.endswith(")"):
                detail = detail[1:-1].strip()
            profile["unrecognized_platform"] = is_unrecognized_platform(
                "other_detected", detail, SqlGrowthStore(connection).rules().get("platform_domains"),
            )
    classification = SqlAccountClassificationStore(connection).account(account["id"]) if has_classification_columns(connection) else None
    if classification:
        profile.update(
            type_rule=classification["type_rule"],
            type_rule_label=rule_label(classification["type_rule"]),
            type_confidence=classification["type_confidence"],
            type_review_status=classification["type_review_status"],
            apollo_industry=classification["apollo_industry"],
        )
    else:
        profile.update(type_rule="", type_rule_label="", type_confidence="unknown",
                       type_review_status="none", apollo_industry="")
    return profile


@bp.post("/accounts/<int:account_id>/organization-type")
def update_type(account_id):
    selected = request.form.get("organization_type")
    connection = db()
    try:
        with transaction(connection):
            actor = staff_required(connection=connection)
            validate_organization_type(actor, selected)
            set_organization_type(SqlAccountProfile(connection), actor, account_required(account_id),
                                  request.form.get("previous_type"), selected, now())
    except PermissionError:
        abort(403)
    except OrganizationTypeConflict as error:
        abort(409, str(error))
    except ValueError as error:
        abort(400, str(error))
    flash("Organization type saved.", "success")
    if request.form.get("next") == "source_review":
        return redirect(url_for("source_review.index", _anchor="classification-review-heading"), code=303)
    return redirect(url_for("account_detail", account_id=account_id), code=303)
