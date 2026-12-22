"""Sequencer adapter ports, personalization mapping, and admin settings use cases."""

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Mapping, Protocol


PROVIDER_APOLLO = "apollo"
SUPPORTED_PROVIDERS = frozenset({PROVIDER_APOLLO})
STOP_ACTIONS = frozenset({"pause", "remove"})
CUSTOM_FIELD_KEYS = (
    "first_name",
    "account_name",
    "account_type",
    "platform",
    "next_event_name",
    "next_event_date",
    "sdr_name",
)
CUSTOM_FIELD_LABELS = {
    "first_name": "First name",
    "account_name": "Account name",
    "account_type": "Account type",
    "platform": "Platform",
    "next_event_name": "Next event name",
    "next_event_date": "Next event date",
    "sdr_name": "SDR name",
}
PLATFORM_LABELS = {
    "cvent": "Cvent",
    "none": "None",
    "unknown": "Unknown",
}
APOLLO_WEBHOOK_CAPABILITIES = {
    "direct_webhooks_supported": False,
    "events_contract": "POST /api/sequencer/events",
    "signature_header": "X-Nunify-Signature",
    "required_events": ("sent", "opened", "clicked", "replied", "bounced", "unsubscribed"),
    "note": (
        "Apollo does not expose a general-purpose public webhook subscription API for "
        "all sequence email events. Forward events via Apollo Workflows, Zapier, or Make "
        "to POST /api/sequencer/events using X-Nunify-Signature, or plan API polling in R5-03."
    ),
}


class SequencerError(ValueError):
    """Operator-facing sequencer error containing no credentials or raw provider payloads."""

    def __init__(self, message, *, status=400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SequencerCredential:
    api_key: str
    webhook_secret: str = ""
    default_email_account_id: str = ""
    custom_field_map: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SequenceSummary:
    id: str
    name: str
    active: bool = False
    num_steps: int = 0
    archived: bool = False

    def as_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "active": self.active,
            "num_steps": self.num_steps,
            "archived": self.archived,
        }


@dataclass(frozen=True)
class MailboxSummary:
    id: str
    email: str
    active: bool = False

    def as_dict(self):
        return {
            "id": self.id,
            "email": self.email,
            "active": self.active,
        }


@dataclass(frozen=True)
class ConnectionSnapshot:
    sequences: tuple[SequenceSummary, ...]
    mailboxes: tuple[MailboxSummary, ...]
    custom_fields: tuple[dict, ...] = ()
    custom_fields_available: bool = True


@dataclass(frozen=True)
class ContactCustomFields:
    first_name: str
    account_name: str
    account_type: str
    platform: str
    next_event_name: str
    next_event_date: str
    sdr_name: str

    def as_dict(self):
        return {
            "first_name": self.first_name,
            "account_name": self.account_name,
            "account_type": self.account_type,
            "platform": self.platform,
            "next_event_name": self.next_event_name,
            "next_event_date": self.next_event_date,
            "sdr_name": self.sdr_name,
        }


@dataclass(frozen=True)
class SequencerContact:
    contact_id: str
    email: str
    custom_fields: ContactCustomFields
    member_id: int | None = None
    first_name: str = ""
    last_name: str = ""
    title: str = ""
    company_name: str = ""


@dataclass(frozen=True)
class EnrollmentResult:
    sequence_id: str
    added_contact_ids: tuple[str, ...]
    skipped_contact_ids: tuple[str, ...] = ()
    custom_fields_updated: bool = False


@dataclass(frozen=True)
class StopResult:
    sequence_id: str
    contact_ids: tuple[str, ...]
    action: str
    provider_mode: str


class SequencerAdapter(Protocol):
    provider_name: str

    def test_connection(self, credential: SequencerCredential) -> ConnectionSnapshot: ...

    def list_sequences(
        self,
        credential: SequencerCredential,
        *,
        search: str = "",
        page: int = 1,
        per_page: int = 25,
    ) -> list[SequenceSummary]: ...

    def add_contact(
        self,
        credential: SequencerCredential,
        sequence_id: str,
        contact: SequencerContact,
        *,
        email_account_id: str = "",
        idempotency_key: str = "",
    ) -> EnrollmentResult: ...

    def remove_or_pause_contact(
        self,
        credential: SequencerCredential,
        sequence_id: str,
        contact_id: str,
        *,
        action: str = "pause",
    ) -> StopResult: ...

    def verify_and_parse_webhook(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        webhook_secret: str,
    ) -> list[dict]: ...


class SequencerSettingsStore(Protocol):
    def public_state(self) -> dict: ...

    def has_vault(self) -> bool: ...

    def require_vault(self): ...

    def stored_credentials(self) -> tuple[str | None, str | None]: ...

    def save_connection(
        self,
        revision: int,
        provider: str,
        api_key: str | None,
        webhook_secret: str | None,
        snapshot: ConnectionSnapshot,
        actor_id: int,
        at,
        *,
        credential_source: str,
        email_account_id: str,
        custom_field_map: Mapping[str, str],
    ) -> None: ...

    def save_preferences(
        self,
        revision: int,
        default_email_account_id: str,
        custom_field_map: Mapping[str, str],
        actor_id: int,
        at,
    ) -> None: ...


def require_admin(actor):
    if not actor or actor["role"] != "admin" or not actor.get("active", True):
        raise PermissionError("Only an active Admin can manage sequencer settings.")


def _clean_text(value):
    return str(value).strip() if value is not None else ""


def first_name_from_full_name(full_name):
    parts = _clean_text(full_name).split()
    return parts[0] if parts else ""


def platform_label(platform, platform_detail=""):
    code = _clean_text(platform).casefold()
    if code == "other_detected":
        return _clean_text(platform_detail) or "Other detected"
    return PLATFORM_LABELS.get(code, "Unknown")


def build_custom_fields(source):
    """Build the seven required personalization fields from plain CRM record values."""
    explicit_first = _clean_text(source.get("first_name"))
    first_name = explicit_first or first_name_from_full_name(source.get("person_name"))
    account_type = _clean_text(source.get("account_type") or source.get("organization_type")) or "Unknown"
    return ContactCustomFields(
        first_name=first_name,
        account_name=_clean_text(source.get("account_name")),
        account_type=account_type,
        platform=platform_label(source.get("platform"), source.get("platform_detail")),
        next_event_name=_clean_text(source.get("next_event_name")),
        next_event_date=_clean_text(source.get("next_event_date")),
        sdr_name=_clean_text(source.get("sdr_name")),
    )


def validate_secret_value(value, label):
    if not isinstance(value, str) or not value or not value.isascii() or len(value) > 8192:
        raise SequencerError(f"Enter a valid {label}.")
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        raise SequencerError(f"Enter a valid {label}.")
    return value


def validate_custom_field_map(mapping, *, allowed_ids=None):
    if not isinstance(mapping, Mapping):
        raise SequencerError("Custom field mappings must be key-value pairs.")
    cleaned = {}
    for key, value in mapping.items():
        if key not in CUSTOM_FIELD_KEYS:
            raise SequencerError(f"Unsupported personalization field: {key}.")
        field_id = _clean_text(value)
        if not field_id:
            continue
        if not field_id.isascii() or len(field_id) > 128 or any(ch.isspace() or not ch.isprintable() for ch in field_id):
            raise SequencerError(f"Enter a valid Apollo custom field ID for {CUSTOM_FIELD_LABELS[key]}.")
        if allowed_ids is not None and field_id not in allowed_ids:
            raise SequencerError(f"Select a listed Apollo custom field for {CUSTOM_FIELD_LABELS[key]}.")
        cleaned[key] = field_id
    return cleaned


def verify_hmac_webhook(raw_body, headers, webhook_secret):
    """Verify the existing X-Nunify-Signature HMAC contract and decode the JSON event."""
    if not webhook_secret:
        raise SequencerError("The live sequencer connection is pending.", status=503)
    if not isinstance(raw_body, (bytes, bytearray)):
        raise SequencerError("Send a JSON event object.", status=400)
    provided = ""
    for name, value in headers.items():
        if name.casefold() == "x-nunify-signature":
            provided = str(value or "")
            break
    expected = "sha256=" + hmac.new(webhook_secret.encode("utf-8"), bytes(raw_body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8")):
        raise SequencerError("The sequencer signature is invalid.", status=401)
    try:
        event = json.loads(bytes(raw_body).decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise SequencerError("Send a JSON event object.", status=400) from None
    if not isinstance(event, dict):
        raise SequencerError("Send a JSON event object.", status=400)
    return [event]


class SequencerSettingsService:
    def __init__(self, store: SequencerSettingsStore, adapter: SequencerAdapter, *, env_api_key_getter=None):
        self.store = store
        self.adapter = adapter
        self._env_api_key_getter = env_api_key_getter or (lambda: "")

    def _env_api_key(self):
        return _clean_text(self._env_api_key_getter())

    def state(self, actor):
        require_admin(actor)
        data = dict(self.store.public_state())
        data["provider_name"] = self.adapter.provider_name
        data["env_api_key_configured"] = bool(self._env_api_key())
        data["vault_configured"] = self.store.has_vault()
        data["webhook_capabilities"] = APOLLO_WEBHOOK_CAPABILITIES
        return data

    def _require_revision(self, actor, revision):
        current = self.state(actor)
        if revision != current["revision"]:
            raise SequencerError("Sequencer settings changed. Reload the page and try again.", status=409)
        return current

    def connect(self, actor, revision, *, api_key="", webhook_secret="", at):
        current = self._require_revision(actor, revision)
        submitted_key = _clean_text(api_key)
        submitted_webhook = _clean_text(webhook_secret)
        if submitted_key or submitted_webhook:
            self.store.require_vault()

        stored_key, stored_webhook = (None, None)
        if current["api_key_configured"] or current["webhook_secret_configured"]:
            if not submitted_key or (current["webhook_secret_configured"] and not submitted_webhook):
                stored_key, stored_webhook = self.store.stored_credentials()

        env_key = self._env_api_key()
        if submitted_key:
            candidate_key = validate_secret_value(submitted_key, "Apollo API key")
            credential_source = "encrypted"
            persist_api_key = candidate_key
        elif stored_key:
            candidate_key = validate_secret_value(stored_key, "saved Apollo API key")
            credential_source = "encrypted"
            persist_api_key = None
        elif env_key:
            candidate_key = validate_secret_value(env_key, "server APOLLO_API_KEY")
            credential_source = "env"
            persist_api_key = None
        else:
            raise SequencerError(
                "Configure APOLLO_API_KEY on the server or enter an Apollo API key to test the connection."
            )

        persist_webhook = None
        if submitted_webhook:
            persist_webhook = validate_secret_value(submitted_webhook, "webhook signing secret")
            effective_webhook = persist_webhook
        else:
            effective_webhook = stored_webhook or ""

        # Execute the provider check outside any database write transaction.
        snapshot = self.adapter.test_connection(SequencerCredential(
            api_key=candidate_key,
            webhook_secret=effective_webhook,
            default_email_account_id=current["default_email_account_id"],
            custom_field_map=current["custom_field_map"],
        ))
        mailbox_ids = {box.id for box in snapshot.mailboxes}
        default_mailbox = current["default_email_account_id"] if current["default_email_account_id"] in mailbox_ids else ""
        if snapshot.custom_fields_available:
            allowed_field_ids = {str(item["id"]) for item in snapshot.custom_fields if item.get("id")}
            field_map = {
                key: field_id
                for key, field_id in current["custom_field_map"].items()
                if field_id in allowed_field_ids
            }
        else:
            field_map = dict(current["custom_field_map"])
        self.store.save_connection(
            revision,
            self.adapter.provider_name,
            persist_api_key,
            persist_webhook,
            snapshot,
            actor["id"],
            at,
            credential_source=credential_source,
            email_account_id=default_mailbox,
            custom_field_map=field_map,
        )
        return snapshot

    def save_preferences(self, actor, revision, default_email_account_id, custom_field_map, at):
        current = self._require_revision(actor, revision)
        if not current["connected"]:
            raise SequencerError("Test the Apollo connection first.")
        mailbox_id = _clean_text(default_email_account_id)
        if mailbox_id and not any(box["id"] == mailbox_id for box in current["mailboxes"]):
            raise SequencerError("Choose a listed Apollo sending mailbox.")
        allowed_ids = (
            {str(item["id"]) for item in current["custom_fields"] if item.get("id")}
            if current["custom_fields"]
            else None
        )
        cleaned_map = validate_custom_field_map(custom_field_map, allowed_ids=allowed_ids)
        self.store.save_preferences(revision, mailbox_id, cleaned_map, actor["id"], at)
