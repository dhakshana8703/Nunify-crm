"""Admin Team screen for CRM role changes."""

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from crm_core.team import ROLES, RoleEditConflict, change_role, require_team_admin
from team_store import SqlTeamRoles
from workflow_store import transaction
from workflow_web import db, now


bp = Blueprint("team", __name__)
ROLE_LABELS = {"admin": "Admin", "manager": "Manager", "sdr": "SDR", "ae": "AE"}


@bp.before_request
def authorize():
    try:
        require_team_admin(g.crm_user)
    except PermissionError as error:
        abort(403, str(error))


@bp.get("/team")
def index():
    users = SqlTeamRoles(db()).users()
    return render_template("team.html", users=users, roles=ROLES, role_labels=ROLE_LABELS)


@bp.post("/team/users/<int:user_id>/role")
def update_role(user_id):
    connection = db()
    role = request.form.get("role", "")
    revision = request.form.get("role_revision", type=int)
    try:
        with transaction(connection):
            changed = change_role(SqlTeamRoles(connection), g.crm_user["id"], user_id, role, revision, now())
    except PermissionError as error:
        abort(403, str(error))
    except LookupError as error:
        abort(404, str(error))
    except RoleEditConflict as error:
        abort(409, str(error))
    except ValueError as error:
        abort(400, str(error))

    flash("Role updated." if changed else "This user already has that role.", "success")
    endpoint = "home" if user_id == g.crm_user["id"] and role != "admin" else "team.index"
    return redirect(url_for(endpoint), code=303)
