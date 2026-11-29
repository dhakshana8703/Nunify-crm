"""Manage CRM roles independently of the Team screen and user storage."""

from typing import Protocol


ROLES = ("admin", "manager", "sdr", "ae")


class RoleEditConflict(ValueError):
    pass


class TeamRoleStore(Protocol):
    def user(self, user_id): ...

    def has_other_active_admin(self, user_id): ...

    def save_role(self, user, role, actor_id, observed): ...


def require_team_admin(user):
    if user is None or user["role"] != "admin":
        raise PermissionError("Only an administrator can manage Team roles.")


def change_role(store: TeamRoleStore, actor_id, user_id, role, revision, observed):
    actor = store.user(actor_id)
    require_team_admin(actor if actor and actor["active"] else None)
    if role not in ROLES or revision is None or revision < 0:
        raise ValueError("Choose a valid role and submit the current Team form.")

    user = store.user(user_id)
    if user is None:
        raise LookupError("This CRM user could not be found.")
    if revision != user["role_revision"]:
        raise RoleEditConflict("This role changed after you opened the Team page. Reload it and try again.")
    if role == user["role"]:
        return False
    if user["role"] == "admin" and user["active"] and not store.has_other_active_admin(user_id):
        raise RoleEditConflict("Keep at least one active administrator.")

    store.save_role(user, role, actor_id, observed)
    return True
