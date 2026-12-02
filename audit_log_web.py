"""Admin workspace for reading and filtering the persisted audit log."""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, g, render_template, request

from audit_log_read_store import SqlAuditLogReadStore
from workflow_store import timestamp
from workflow_web import db


bp = Blueprint("audit_log", __name__)


def calendar_date(value):
    if not value:
        return None
    result = date.fromisoformat(value)
    if result.isoformat() != value:
        raise ValueError("Date must use the displayed calendar format.")
    return result


@bp.get("/audit-log")
def index():
    user = g.crm_user
    if user["role"] != "admin":
        abort(403)
    zone = ZoneInfo(user["timezone"])
    start = request.args.get("from", "")
    end = request.args.get("to", "")
    try:
        start_day, end_day = calendar_date(start), calendar_date(end)
        if start_day and end_day and start_day > end_day:
            raise ValueError("End date precedes start date.")
        start_at = timestamp(datetime.combine(start_day, time.min, zone)) if start_day else None
        end_at = timestamp(datetime.combine(end_day + timedelta(days=1), time.min, zone)) if end_day else None
    except (ValueError, OverflowError):
        abort(400, "Choose a valid audit date range.")
    selected_actor = request.args.get("user", "")
    actor = request.args.get("user", type=int)
    if selected_actor and (actor is None or not 0 < actor < 2**63):
        abort(400, "Choose a user from the audit log filter.")
    sort = "oldest" if request.args.get("sort") == "oldest" else "newest"
    size = request.args.get("page_size", 25, type=int)
    store = SqlAuditLogReadStore(db())
    action = request.args.get("action", "").strip()
    search = request.args.get("search", "").strip()
    items, pagination = store.page(
        user=actor, action=action, start_at=start_at, end_at=end_at, search=search,
        sort=sort, page=request.args.get("page", 1, type=int), size=size if size in (25, 50, 100) else 25,
    )
    for item in items:
        item["actor"] = item["actor"] or f"User #{item['user_id']}"
        try:
            value = datetime.fromisoformat(item["at"])
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            item["local_at"] = value.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, OverflowError):
            item["local_at"] = item["at"]
    return render_template("audit_log.html", items=items, pagination=pagination, actors=store.actors(),
                           actions=store.actions(), selected_actor=selected_actor, selected_action=action,
                           start=start, end=end, search=search, sort=sort, timezone_name=user["timezone"])
