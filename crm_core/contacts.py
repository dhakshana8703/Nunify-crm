"""Contact editing, restrictions and provenance rules."""

import re
from datetime import datetime
from typing import Protocol
from urllib.parse import quote, unquote, urlsplit

from crm_core.account_stage import TERMINAL_STAGES
from crm_core.assignment import require_revision
from crm_core.outreach_status import BLOCKED_OUTREACH_STATUSES, normalize_legacy_outreach_status


CONTACT_STATUSES = (
    "not_contacted", "connected", "replied", "not_interested", "wrong_person", "bounced", "opted_out", "do_not_contact",
)
CONTACT_FIELDS = {"name": 180, "title": 180, "email": 254, "phone": 64, "linkedin_url": 512, "persona": 24}
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
DUPLICATE_CONTACT_MESSAGE = "This email or LinkedIn profile already belongs to a contact on the account."


class InvalidContact(ValueError):
    pass


class ContactMissing(ValueError):
    pass


class ContactRestricted(ValueError):
    pass


class ContactConflict(ValueError):
    pass


class ContactStore(Protocol):
    def person_for(self, account_id: int, person_id: int): ...

    def contact_identity_candidates(self, account_id: int, *, exclude_person_id: int | None = None): ...

    def restriction_for(self, account_id: int, person_id: int | None = None, *, candidate_email: str | None = None) -> str | None: ...

    def add_contact(self, account_id: int, fields: dict, actor_id: int, occurred_at: datetime) -> int: ...

    def edit_contact(self, account_id: int, person_id: int, fields: dict, changed: list, actor_id: int, occurred_at: datetime) -> None: ...

    def save_status(self, account_id: int, contact: dict, status: str, blocked: bool, actor_id: int,
                    occurred_at: datetime) -> None: ...


def normalized_linkedin_profile(value):
    value = (value or "").strip()
    if not value:
        return ""
    try:
        url = urlsplit(value if "://" in value else "https://" + value)
        host = url.hostname or ""
        path = unquote(url.path, errors="strict")
        profile = re.fullmatch(r"/in/([\w-]+)/?", path)
        if (url.scheme in {"http", "https"} and not url.username and not url.password
                and url.port in {None, 80 if url.scheme == "http" else 443}
                and re.fullmatch(r"(?:www\.|[a-z]{2}\.)?linkedin\.com", host) and profile):
            return "https://www.linkedin.com/in/" + quote(profile[1].casefold(), safe="-")
    except (ValueError, UnicodeError):
        pass
    return None


def _email_identity(value):
    return value.strip().casefold()


def _require_unique_contact(store, account_id, *, email="", linkedin_url="", exclude_person_id=None):
    email_key = _email_identity(email)
    profile_key = normalized_linkedin_profile(linkedin_url)
    if not email_key and not profile_key:
        return
    for row in store.contact_identity_candidates(account_id, exclude_person_id=exclude_person_id):
        if ((email_key and _email_identity(row["email"]) == email_key)
                or (profile_key and normalized_linkedin_profile(row["linkedin_url"]) == profile_key)):
            raise ContactConflict(DUPLICATE_CONTACT_MESSAGE)


def _fields(values, existing=None):
    fields = {}
    for key, maximum in CONTACT_FIELDS.items():
        if existing is not None and key not in values:
            fields[key] = existing[key]
            continue
        value = values.get(key, "").strip()
        if len(value) > maximum or (key == "name" and not value):
            raise InvalidContact(f"Enter a valid {key.replace('_', ' ')}.")
        fields[key] = value
    if existing is not None and _email_identity(fields["email"]) == _email_identity(existing["email"]):
        fields["email"] = existing["email"]
    elif fields["email"] and not EMAIL.fullmatch(fields["email"]):
        raise InvalidContact("Enter a valid contact email.")
    if existing is not None and fields["linkedin_url"].strip() == existing["linkedin_url"].strip():
        fields["linkedin_url"] = existing["linkedin_url"]
    else:
        profile = normalized_linkedin_profile(fields["linkedin_url"])
        if profile is None:
            raise InvalidContact("Enter a LinkedIn profile URL such as https://www.linkedin.com/in/name.")
        if len(profile) > 512:
            raise InvalidContact("Enter a shorter LinkedIn profile URL.")
        fields["linkedin_url"] = (
            existing["linkedin_url"] if existing is not None
            and normalized_linkedin_profile(existing["linkedin_url"]) == profile else profile
        )
    return fields


def email_locked(contact):
    return contact["origin"] != "manual" or bool(contact["unlocked"] or contact["email_verified"])


def find_contact(store: ContactStore, account_id, person_id):
    contact = store.person_for(account_id, person_id)
    if not contact:
        raise ContactMissing()
    return contact


def contact_for_view(store: ContactStore, account_id, person_id, include_suppressed):
    contact = find_contact(store, account_id, person_id)
    blocked = store.restriction_for(account_id, person_id)
    if blocked and not include_suppressed:
        raise ContactMissing()
    return contact, blocked


def _verify_change(store, account, contact, revision, details_revision):
    if store.restriction_for(account["id"], contact["id"]):
        raise ContactRestricted("Contact changes are restricted by suppression.")
    require_revision(account, revision)
    if details_revision != contact["details_revision"]:
        raise ContactConflict("The contact has changed. Refresh and retry.")


def add_contact(store: ContactStore, account, actor_id, revision, values, occurred_at):
    require_revision(account, revision)
    account_id = account["id"]
    if store.restriction_for(account_id):
        raise ContactRestricted("Contact additions are restricted for this account.")
    fields = _fields(values)
    if store.restriction_for(account_id, candidate_email=fields["email"]):
        raise ContactRestricted("Contact additions are restricted by suppression.")
    _require_unique_contact(store, account_id, email=fields["email"], linkedin_url=fields["linkedin_url"])
    return store.add_contact(account_id, fields, actor_id, occurred_at)


def edit_contact(store: ContactStore, account, contact, actor_id, revision, details_revision, values, occurred_at):
    _verify_change(store, account, contact, revision, details_revision)
    fields = _fields(values, contact)
    if email_locked(contact) and fields["email"] != contact["email"]:
        raise ContactConflict("This contact's email is tied to saved verification or source evidence.")
    changed = [key for key, value in fields.items() if value != contact[key]]
    if contact["origin"] == "apollo" and not contact["unlocked"] and {"phone", "linkedin_url"}.intersection(changed):
        raise ContactConflict("This Apollo candidate is locked.")
    if changed:
        if store.restriction_for(account["id"], contact["id"], candidate_email=fields["email"]):
            raise ContactRestricted("Contact changes are restricted by suppression.")
        _require_unique_contact(
            store, account["id"], exclude_person_id=contact["id"],
            email=fields["email"] if "email" in changed else "",
            linkedin_url=fields["linkedin_url"] if "linkedin_url" in changed else "",
        )
        store.edit_contact(account["id"], contact["id"], fields, changed, actor_id, occurred_at)


def require_status(status):
    if status not in CONTACT_STATUSES:
        raise InvalidContact("Choose a contact status.")


def update_status(store: ContactStore, account, contact, actor_id, revision, details_revision, expected, status, occurred_at):
    require_status(status)
    _verify_change(store, account, contact, revision, details_revision)
    values = dict(contact)
    current = normalize_legacy_outreach_status(values.get("outreach_status", values.get("status")))
    if expected != current:
        raise ContactConflict("The outreach status has changed. Refresh and retry.")
    if current != status:
        blocked = status == "do_not_contact" or status in BLOCKED_OUTREACH_STATUSES
        store.save_status(account["id"], contact, status, blocked, actor_id, occurred_at)


def contact_rows(store: ContactStore, accounts, people, include_suppressed):
    visible = []
    has_suppressed = False
    for person in people:
        account = accounts[person["account_id"]]
        blocked = account.get("blocked") or store.restriction_for(account["id"], person["id"])
        has_suppressed = has_suppressed or bool(blocked)
        if include_suppressed or not blocked:
            visible.append(dict(person, account_name=account["name"], blocked=blocked))
    return visible, has_suppressed


def can_handoff_contact(account, blocked, active_ae_exists):
    return bool(account["owner_id"] and account["stage"] not in TERMINAL_STAGES
                and not blocked and active_ae_exists())


def contact_history(store, account_id, person_id, blocked):
    if blocked:
        return [], [], []
    return (store.contact_timeline(account_id, person_id), store.contact_tasks(account_id, person_id),
            store.contact_evidence(account_id, person_id))


def _norm_space(value):
    return " ".join((value or "").casefold().split())


def _norm_phone(value):
    return "".join(ch for ch in (value or "").casefold() if ch.isalnum())


def _linkedin_identity(value):
    text = (value or "").strip()
    if not text:
        return ""
    return normalized_linkedin_profile(text) or text.casefold()


def canonical_uploaded_linkedin(value):
    text = (value or "").strip()
    if not text:
        return ""
    return normalized_linkedin_profile(text) or text


def match_uploaded_contact(existing, contact):
    """Find an existing active contact matching an uploaded contact without duplicating blank-channel rows."""
    email_key = _email_identity(contact.get("email") or "")
    linkedin_key = _linkedin_identity(contact.get("linkedin_url") or "")
    matched = None

    if email_key:
        matched = next((row for row in existing if _email_identity(row["email"]) == email_key), None)
    if matched is None and linkedin_key:
        matched = next((
            row for row in existing
            if _linkedin_identity(row["linkedin_url"]) == linkedin_key
            and (not email_key or not _email_identity(row["email"]))
        ), None)
    elif not email_key and not linkedin_key:
        name_key = _norm_space(contact.get("name"))
        title_key = _norm_space(contact.get("title"))
        phone_key = _norm_phone(contact.get("phone"))
        for row in existing:
            if _email_identity(row["email"]) or _linkedin_identity(row["linkedin_url"]):
                continue
            if _norm_space(row["name"]) != name_key:
                continue
            row_title = _norm_space(row["title"])
            row_phone = _norm_phone(row["phone"])
            if (not title_key or not row_title or title_key == row_title) and (
                not phone_key or not row_phone or phone_key == row_phone
            ):
                matched = row
                break

    if matched is None:
        return None, {}

    updates = {}
    if matched["origin"] == "upload" and not matched["unlocked"] and not matched["email_verified"]:
        for field in ("title", "phone"):
            incoming = (contact.get(field) or "").strip()
            if incoming and not (matched[field] or "").strip():
                updates[field] = incoming
    return matched["id"], updates
