"""Browser actions for audited Admin soft deletion."""

from flask import Blueprint, abort, flash, g, redirect, url_for

from crm_core.record_deletion import delete_record
from record_deletion_store import SqlRecordDeletion
from workflow_store import transaction
from workflow_web import db, now


bp = Blueprint("record_deletion", __name__)


def _delete(account_id, person_id=None):
    connection = db()
    try:
        with transaction(connection):
            return delete_record(SqlRecordDeletion(connection), g.crm_user["id"], account_id, now(), person_id=person_id)
    except PermissionError as error:
        abort(403, str(error))
    except LookupError as error:
        abort(404, str(error))


@bp.post("/accounts/<int:account_id>/delete")
def account(account_id):
    if _delete(account_id):
        flash("Company deleted. Its linked history was retained.", "success")
    return redirect(url_for("workflow.assignment"), code=303)


@bp.post("/accounts/<int:account_id>/contacts/<int:person_id>/delete")
def contact(account_id, person_id):
    if _delete(account_id, person_id):
        flash("Contact deleted. Its linked history was retained.", "success")
    return redirect(url_for("account_detail", account_id=account_id, _anchor="contacts-heading"), code=303)
