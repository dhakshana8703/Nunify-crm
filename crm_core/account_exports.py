"""Account export scope and the manager team membership use cases."""

from crm_core.access import STAFF


class MembershipChanged(ValueError):
    pass


def _require_role(store, actor_id, roles):
    actor = store.active_user(actor_id)
    if not actor or actor["role"] not in roles:
        raise PermissionError("This role cannot perform that action.")
    return actor


def export_accounts(store, actor_id, observed):
    actor = _require_role(store, actor_id, STAFF)
    manager_id = actor_id if actor["role"] == "manager" else None
    rows = store.export_rows(manager_id)
    store.audit(actor_id, "account_csv_export", {
        "scope": "team" if manager_id is not None else "all", "rows": len(rows),
    }, observed)
    return rows


def membership_revision(sdr_ids):
    return ",".join(str(sdr_id) for sdr_id in sdr_ids)


def team_memberships(store, actor_id):
    _require_role(store, actor_id, {"admin"})
    managers, sdrs = store.eligible_users()
    teams = []
    for manager in managers:
        members = store.membership_ids(manager["id"])
        teams.append({"manager": manager, "members": set(members), "revision": membership_revision(members)})
    return teams, sdrs


def set_team_memberships(store, actor_id, manager_id, sdr_ids, revision, observed):
    _require_role(store, actor_id, {"admin"})
    manager = store.active_user(manager_id)
    if not manager or manager["role"] != "manager":
        raise LookupError("Active manager was not found.")
    before = store.membership_ids(manager_id)
    if revision != membership_revision(before):
        raise MembershipChanged("This team changed. Reload the page and review the current members.")
    _, sdrs = store.eligible_users()
    after = sorted(set(sdr_ids))
    if set(after) - {sdr["id"] for sdr in sdrs}:
        raise ValueError("Select active SDRs for this team.")
    if before == after:
        return
    store.replace_memberships(manager_id, after)
    store.audit(actor_id, "manager_team_membership_updated", {
        "manager_id": manager_id, "before": before, "after": after,
    }, observed)
