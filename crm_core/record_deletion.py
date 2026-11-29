"""Audited, repeatable removal of sales records from active use."""

from typing import Protocol


class RecordDeletionStore(Protocol):
    def actor(self, actor_id): ...
    def account(self, account_id): ...
    def contact(self, account_id, person_id): ...
    def delete_account(self, account_id, actor_id, observed): ...
    def delete_contact(self, account_id, person_id, actor_id, observed): ...


def delete_record(store: RecordDeletionStore, actor_id, account_id, observed, *, person_id=None):
    actor = store.actor(actor_id)
    if not actor or not actor["active"] or actor["role"] != "admin":
        raise PermissionError("Only an active Admin can delete records.")

    if not 0 < account_id < 2**63:
        raise LookupError("Account unavailable.")
    account = store.account(account_id)
    if account is None:
        raise LookupError("Account unavailable.")
    if person_id is None:
        return False if account["deleted_at"] else store.delete_account(account_id, actor_id, observed)

    contact = None if account["deleted_at"] or not 0 < person_id < 2**63 else store.contact(account_id, person_id)
    if contact is None:
        raise LookupError("Contact unavailable.")
    return False if contact["deleted_at"] else store.delete_contact(account_id, person_id, actor_id, observed)
