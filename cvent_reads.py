"""Cvent event read contract adapted from cvent-scrapper's cvent_db.py."""

import json
from source_identity import parse_date_to_iso
from workflow_store import SAVED_CVENT_EVENT


_SORT_COLUMNS = {"name": "event_name", "date": "start_date_iso", "company": "organizer_company", "city": "city"}


def _event_dict(row):
    event = dict(row)
    event["scraper_source"] = "Cvent"
    event["email_count"] = event["people_count"]
    event["organizer_website"] = event["company_website"] or (
        f"https://{event['company_domain']}" if event["company_domain"] else ""
    )
    event["evidence_keys"] = json.loads(event["evidence_keys"] or "[]")
    return event


def _event_order(sort_by, sort_dir, upcoming_from=None):
    if upcoming_from is not None:
        return """
            CASE WHEN COALESCE(start_date_iso, '') = '' THEN 2
                 WHEN start_date_iso >= :upcoming_from THEN 0 ELSE 1 END,
            CASE WHEN start_date_iso >= :upcoming_from THEN start_date_iso END,
            CASE WHEN start_date_iso < :upcoming_from THEN start_date_iso END DESC, id
        """
    if sort_by == "default":
        return "CASE WHEN start_date != '' AND creator_email != '' THEN 0 WHEN creator_email != '' THEN 1 ELSE 2 END, id"
    if sort_by == "id_desc":
        return "id DESC"
    column = _SORT_COLUMNS.get(sort_by)
    if column is None:
        return "id"
    direction = "DESC" if sort_dir == "desc" else "ASC"
    null_order = "LAST" if direction == "DESC" else "FIRST"
    value_order = f"{column} {direction} NULLS {null_order}, id"
    if sort_by in ("date", "company", "city"):
        return f"CASE WHEN COALESCE({column}, '') = '' THEN 1 ELSE 0 END, {value_order}"
    return value_order


def get_all_cvent_events(
    connection, limit=50, offset=0, search="", status_filter="all", sort_by="default", sort_dir="asc", account_id=None,
    scoped_ids=None, *, upcoming_from=None, page=None,
):
    """Fetch a page of legacy Cvent event records from the local CRM projection."""
    conditions = [SAVED_CVENT_EVENT,
                  "EXISTS (SELECT 1 FROM accounts a WHERE a.id = e.company_id AND a.deleted_at IS NULL)"]
    params = {"limit": limit, "offset": offset}
    if search:
        conditions.append("""(
            LOWER(event_name) LIKE :search OR LOWER(organizer_company) LIKE :search
            OR LOWER(city) LIKE :search OR LOWER(country) LIKE :search OR LOWER(creator_email) LIKE :search
        )""")
        params["search"] = f"%{search.lower()}%"
    if status_filter and status_filter != "all":
        conditions.append("status = :status")
        params["status"] = status_filter
    if account_id is not None:
        conditions.append("company_id = :account_id")
        params["account_id"] = account_id
    if scoped_ids is not None:
        conditions.append("company_id IN (SELECT value FROM json_each(:scoped_ids))")
        params["scoped_ids"] = json.dumps(scoped_ids)
    where = f"WHERE {' AND '.join(conditions)}"
    total = connection.execute(f"SELECT COUNT(*) FROM cvent_read e {where}", params).fetchone()[0]
    if page is not None:
        pages = max(1, (total + limit - 1) // limit)
        offset = (min(max(1, page), pages) - 1) * limit
        params["offset"] = offset
    if upcoming_from is not None:
        params["upcoming_from"] = upcoming_from
    order_by = _event_order(sort_by, sort_dir, upcoming_from)
    rows = connection.execute(
        f"SELECT e.* FROM cvent_read e {where} ORDER BY {order_by} LIMIT :limit OFFSET :offset", params,
    )
    return {"events": [_event_dict(row) for row in rows], "total": total, "limit": limit, "offset": offset}


def workspace_events(connection, account_ids, today, *, past, page, limit=25):
    """List dated, linked events, with at most one visible organization per event."""
    query = f"""
        WITH scope(account_id) AS (SELECT value FROM json_each(:accounts)),
        linked AS (
            SELECT e.id, e.name AS event_name, e.start_date AS start_date_iso,
                   a.id AS company_id, a.name AS company_name,
                   ROW_NUMBER() OVER (
                       PARTITION BY e.id ORDER BY CASE WHEN eo.role = 'host' THEN 0 ELSE 1 END, a.id
                   ) AS rank
            FROM events e JOIN event_orgs eo ON eo.event_id = e.id
            JOIN scope s ON s.account_id = eo.account_id JOIN accounts a ON a.id = s.account_id
        ), combined AS (
            SELECT e.id, 'cvent' AS origin, e.event_name, e.start_date_iso, e.company_id, e.company_name
            FROM cvent_read e JOIN scope s ON s.account_id = e.company_id WHERE {SAVED_CVENT_EVENT}
            UNION ALL
            SELECT id, 'linked', event_name, start_date_iso, company_id, company_name FROM linked WHERE rank = 1
        )
        SELECT {{fields}} FROM combined
        WHERE {{window}}
    """
    window = "start_date_iso < :today AND start_date_iso <> ''" if past else "start_date_iso >= :today"
    params = {"accounts": json.dumps(list(account_ids)), "today": today}
    total = connection.execute(query.format(fields="COUNT(*)", window=window), params).fetchone()[0]
    pages = max(1, (total + limit - 1) // limit)
    page = min(max(1, page), pages)
    params.update(limit=limit, offset=(page - 1) * limit)
    direction = "DESC" if past else "ASC"
    rows = connection.execute(
        query.format(fields="*", window=window) +
        f" ORDER BY start_date_iso {direction}, origin, id LIMIT :limit OFFSET :offset", params,
    ).fetchall()
    return {"events": rows, "page": page, "pages": pages}


def get_cvent_event_by_id(connection, event_id):
    """Fetch one CRM-backed Cvent event by its stable local row ID."""
    row = connection.execute(f"SELECT e.* FROM cvent_read e WHERE e.id = ? AND {SAVED_CVENT_EVENT}", (event_id,)).fetchone()
    return _event_dict(row) if row else None
