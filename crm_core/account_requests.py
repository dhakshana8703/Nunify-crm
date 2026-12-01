"""Rules for requests sent by SDRs to the account assignment staff."""


MAX_NOTE_LENGTH = 2000


class InvalidAccountRequest(ValueError):
    pass


class AccountRequestConflict(ValueError):
    pass


def request_more_accounts(store, actor_id, key, note, observed):
    actor = store.active_user(actor_id)
    if not actor or actor["role"] != "sdr":
        raise PermissionError("Only an active SDR can request more accounts.")
    key = key.strip()
    note = note.strip()
    if not key or len(key) > 64:
        raise InvalidAccountRequest("Reload My Accounts and send the request again.")
    if len(note) > MAX_NOTE_LENGTH:
        raise InvalidAccountRequest(f"Keep the note to {MAX_NOTE_LENGTH:,} characters or fewer.")
    saved = store.saved_note(actor_id, key)
    if saved == note:
        return
    if saved is not None:
        raise AccountRequestConflict("This request was already sent. Reload My Accounts to send another.")
    store.save(actor_id, key, note, observed)
