"""Read the structured audit log with bound filters and stable pagination."""

import json


class SqlAuditLogReadStore:
    def __init__(self, connection):
        self.connection = connection

    def actors(self):
        return self.connection.execute("""
            SELECT DISTINCT l.user_id AS id, u.name AS name
            FROM audit_log l LEFT JOIN users u ON u.id = l.user_id
            ORDER BY name, id
        """).fetchall()

    def actions(self):
        return [row["action"] for row in self.connection.execute("SELECT DISTINCT action FROM audit_log ORDER BY action")]

    def summary_user_labels(self, items):
        ids = set()
        for item in items:
            if item["action"] in ("assignment", "task_reassigned"):
                key, snapshots = "owner_id", (item["before"], item["after"])
            elif item["action"] == "handoff_created":
                key, snapshots = "ae_id", (item["after"],)
            else:
                continue
            for snapshot in snapshots:
                value = snapshot.get(key) if isinstance(snapshot, dict) else None
                if type(value) is int and 0 < value < 2**63:
                    ids.add(value)
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        rows = self.connection.execute(f"""
            SELECT id, display_name, same_name FROM (
                SELECT id, TRIM(name) AS display_name,
                       COUNT(*) OVER (PARTITION BY LOWER(TRIM(name))) AS same_name
                FROM users
            ) directory WHERE id IN ({marks})
        """, tuple(sorted(ids)))
        return {row["id"]: (f"{row['display_name']} (#{row['id']})" if row["same_name"] > 1
                            else row["display_name"]) for row in rows if row["display_name"]}

    def page(self, *, user, action, start_at, end_at, search, sort, page, size):
        clauses = []
        params = {"limit": size}
        if user is not None:
            clauses.append("l.user_id = :user")
            params["user"] = user
        if start_at or end_at:
            clauses.append("l.at_verified = 1")
        for predicate, key, value in (
            ("l.action = :action", "action", action),
            ("l.at >= :start_at", "start_at", start_at),
            ("l.at < :end_at", "end_at", end_at),
        ):
            if value:
                clauses.append(predicate)
                params[key] = value
        if search:
            clauses.append("""
                LOWER(COALESCE(u.name, 'User #' || CAST(l.user_id AS TEXT)) || ' ' || l.action || ' '
                      || REPLACE(l.action, '_', ' ') || ' '
                      || l.entity || ' ' || COALESCE(l.entity_id, '')) LIKE :search ESCAPE '!'
            """)
            escaped = search.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
            params["search"] = f"%{escaped}%"
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        records = f"FROM audit_log l LEFT JOIN users u ON u.id = l.user_id {where}"
        total = self.connection.execute(f"SELECT COUNT(*) {records}", params).fetchone()[0]
        pages = max(1, (total + size - 1) // size)
        page = min(pages, max(1, page))
        params["offset"] = (page - 1) * size
        order = "ASC" if sort == "oldest" else "DESC"
        rows = self.connection.execute(f"""
            SELECT l.id, l.user_id, l.action, l.entity, l.entity_id, l.at, l.at_verified, u.name AS actor,
                   CAST(l."before" AS TEXT) AS before_text, CAST(l."after" AS TEXT) AS after_text
            {records}
            ORDER BY l.at_verified DESC, l.at {order}, l.id {order} LIMIT :limit OFFSET :offset
        """, params)
        items = []
        for row in rows:
            item = dict(row)
            for side in ("before", "after"):
                snapshot = item.pop(f"{side}_text")
                item[side] = json.loads(snapshot) if snapshot is not None else None
            items.append(item)
        return items, {"page": page, "pages": pages, "size": size, "total": total}
