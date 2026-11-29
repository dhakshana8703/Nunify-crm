"""Authenticated account exports and the Admin team membership forms."""

import csv
from io import StringIO

from flask import Blueprint, Response, abort, g, redirect, render_template, request, url_for

from account_export_store import SqlAccountExportStore
from crm_core.account_exports import MembershipChanged, export_accounts, set_team_memberships, team_memberships
from workflow_store import transaction
from workflow_web import db, now


bp = Blueprint("account_exports", __name__)
CSV_COLUMNS = (
    ("Account ID", "id"), ("Company", "name"), ("Root domain", "root_domain"),
    ("Organization type", "organization_type"), ("Event platform", "platform"),
    ("Next event date", "next_event_date"), ("Sales stage", "stage"),
    ("Owner ID", "owner_id"), ("Fit score", "score"),
)


def _csv_cell(value):
    if isinstance(value, str) and (value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@"))):
        return "'" + value
    return value


@bp.post("/assignment/export", endpoint="export_accounts")
def export_accounts_csv():
    connection = db()
    body = StringIO(newline="")
    writer = csv.writer(body)
    try:
        with transaction(connection):
            rows = export_accounts(SqlAccountExportStore(connection), g.crm_user["id"], now())
            writer.writerow(title for title, _ in CSV_COLUMNS)
            writer.writerows([_csv_cell(row[key]) for _, key in CSV_COLUMNS] for row in rows)
    except PermissionError as error:
        abort(403, str(error))
    return Response(body.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": 'attachment; filename="nunify-accounts.csv"',
        "Cache-Control": "no-store",
    })


@bp.get("/team/memberships", endpoint="team_memberships")
def team_memberships_page():
    try:
        teams, sdrs = team_memberships(SqlAccountExportStore(db()), g.crm_user["id"])
    except PermissionError as error:
        abort(403, str(error))
    return render_template("team_memberships.html", teams=teams, sdrs=sdrs)


@bp.post("/team/memberships/<int:manager_id>")
def save_team_memberships(manager_id):
    connection = db()
    sdr_ids = request.form.getlist("sdr_id")
    if any(not sdr_id.isascii() or not sdr_id.isdecimal() or len(sdr_id) > 19 for sdr_id in sdr_ids):
        abort(400, "Select active SDRs for this team.")
    if not 0 < manager_id < 2**63:
        abort(404)
    try:
        with transaction(connection):
            set_team_memberships(SqlAccountExportStore(connection), g.crm_user["id"], manager_id,
                                 [int(sdr_id) for sdr_id in sdr_ids], request.form.get("revision"), now())
    except PermissionError as error:
        abort(403, str(error))
    except LookupError as error:
        abort(404, str(error))
    except MembershipChanged as error:
        abort(409, str(error))
    except ValueError as error:
        abort(400, str(error))
    return redirect(url_for("account_exports.team_memberships"), code=303)
