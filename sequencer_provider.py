"""HTTP infrastructure adapter for the Apollo Sequences API."""

import json
import time
from contextlib import closing
from http.client import HTTPException, HTTPSConnection

from crm_core.sequencer import (
    PROVIDER_APOLLO,
    STOP_ACTIONS,
    ConnectionSnapshot,
    EnrollmentResult,
    MailboxSummary,
    SequenceSummary,
    SequencerContact,
    SequencerCredential,
    SequencerError,
    StopResult,
    verify_hmac_webhook,
)


_API_HOST = "api.apollo.io"
_MAX_RESPONSE = 4 * 1024 * 1024
_SEARCH_PATH = "/api/v1/emailer_campaigns/search"
_MAILBOXES_PATH = "/api/v1/email_accounts"
_CUSTOM_FIELDS_PATH = "/api/v1/typed_custom_fields"
_ADD_CONTACTS_PATH = "/api/v1/emailer_campaigns/{sequence_id}/add_contact_ids"
_REMOVE_OR_STOP_PATH = "/api/v1/emailer_campaigns/remove_or_stop_contact_ids"
_UPDATE_CONTACT_PATH = "/api/v1/contacts/{contact_id}"
_MAX_DISCOVERY_PAGES = 10
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# Apollo's documented remove_or_stop_contact_ids modes are "finished" (stops sequence)
# and "removed" (removes contact from sequence).
_STOP_MODES = {"pause": "finished", "remove": "removed"}


def _secure_connection(host, timeout):
    connection = HTTPSConnection(host, timeout=timeout)
    connection.set_debuglevel(0)
    return connection


def _malformed():
    return SequencerError("Apollo returned incomplete or unreadable data.")


def _http_error(status):
    messages = {
        400: "Apollo rejected the sequence request. Check the selected mailbox and contact ID.",
        401: "Apollo rejected the API key. Check whether APOLLO_API_KEY is valid.",
        403: (
            "Apollo denied access to this Sequences endpoint. "
            "Confirm the API key is a Master API key with Sequences permissions."
        ),
        404: "Apollo could not find the requested sequence or contact.",
        422: "Apollo could not process the sequence request. Check the contact and sequence fields.",
        429: "Apollo rate limit reached. Try again later.",
    }
    if 300 <= status < 400:
        return SequencerError("Apollo returned an unexpected redirect. The request was stopped.", status=status)
    if status >= 500:
        return SequencerError("Apollo is temporarily unavailable. Try again later.", status=status)
    return SequencerError(messages.get(status, "Apollo rejected the sequence request."), status=status)


def _nonempty_id(value, label):
    if not isinstance(value, str) or not value.strip():
        raise SequencerError(f"Enter a valid {label}.")
    cleaned = value.strip()
    if any(ch.isspace() or not ch.isprintable() for ch in cleaned) or "/" in cleaned:
        raise SequencerError(f"Enter a valid {label}.")
    return cleaned


def _parse_sequences(document):
    rows = document.get("emailer_campaigns")
    if not isinstance(rows, list):
        raise _malformed()
    sequences = []
    for row in rows:
        if not isinstance(row, dict):
            raise _malformed()
        seq_id = row.get("id")
        name = row.get("name")
        if not isinstance(seq_id, str) or not seq_id.strip() or not isinstance(name, str):
            raise _malformed()
        steps = row.get("num_steps")
        sequences.append(SequenceSummary(
            id=seq_id.strip(),
            name=name.strip() or seq_id.strip(),
            active=bool(row.get("active")),
            num_steps=steps if type(steps) is int and steps >= 0 else 0,
            archived=bool(row.get("archived")),
        ))
    return sequences


def _parse_mailboxes(document):
    rows = document.get("email_accounts")
    if not isinstance(rows, list):
        raise _malformed()
    mailboxes = []
    for row in rows:
        if not isinstance(row, dict):
            raise _malformed()
        box_id = row.get("id")
        email = row.get("email")
        if not isinstance(box_id, str) or not box_id.strip() or not isinstance(email, str) or not email.strip():
            raise _malformed()
        mailboxes.append(MailboxSummary(
            id=box_id.strip(),
            email=email.strip(),
            active=bool(row.get("active")),
        ))
    return mailboxes


def _parse_custom_fields(document):
    rows = document.get("typed_custom_fields")
    if not isinstance(rows, list):
        raise _malformed()
    fields = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        field_id = row.get("id")
        name = row.get("name")
        if isinstance(field_id, str) and field_id.strip() and isinstance(name, str) and name.strip():
            fields.append({
                "id": field_id.strip(),
                "name": name.strip(),
                "modality": str(row.get("modality") or ""),
                "type": str(row.get("type") or ""),
            })
    return fields


class ApolloSequencerAdapter:
    """Implements SequencerAdapter against Apollo.io REST API v1."""

    provider_name = PROVIDER_APOLLO

    def __init__(self, connection_factory=_secure_connection, *, timeout=15, sleep_fn=time.sleep):
        self._connection_factory = connection_factory
        self._timeout = timeout
        self._sleep = sleep_fn

    def _request(self, api_key, method, path, payload=None, *, retry_transient=False):
        if not isinstance(api_key, str) or not api_key.strip():
            raise SequencerError("An Apollo API key is required.")
        key = api_key.strip()
        headers = {
            "X-Api-Key": key,
            "Accept": "application/json",
            "Cache-Control": "no-cache",
        }
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        attempts = 3 if retry_transient else 1
        for attempt in range(attempts):
            try:
                with closing(self._connection_factory(_API_HOST, timeout=self._timeout)) as connection:
                    connection.request(method, path, headers=headers, body=body)
                    with closing(connection.getresponse()) as response:
                        raw = response.read(_MAX_RESPONSE + 1)
                        status = response.status
                if status in _RETRYABLE_STATUSES and attempt + 1 < attempts:
                    self._sleep(0.5 * (2 ** attempt))
                    continue
                if not 200 <= status < 300:
                    raise _http_error(status)
                if len(raw) > _MAX_RESPONSE or key.encode("utf-8") in raw:
                    raise _malformed()
                document = json.loads(raw) if raw else {}
                if not isinstance(document, dict):
                    raise _malformed()
                return document
            except (HTTPException, OSError):
                if attempt + 1 < attempts:
                    self._sleep(0.5 * (2 ** attempt))
                    continue
                raise SequencerError("Apollo could not be reached. Try again later.") from None
            except (UnicodeError, json.JSONDecodeError, RecursionError):
                raise _malformed() from None
        raise SequencerError("Apollo could not be reached. Try again later.")

    def _list_sequences_page(self, api_key, *, search="", page=1, per_page=25):
        payload = {"page": max(1, int(page)), "per_page": max(1, min(100, int(per_page)))}
        if search.strip():
            payload["q_name"] = search.strip()
        document = self._request(api_key, "POST", _SEARCH_PATH, payload, retry_transient=True)
        sequences = _parse_sequences(document)
        pagination = document.get("pagination")
        total_pages = 1
        if isinstance(pagination, dict):
            raw_total = pagination.get("total_pages")
            if type(raw_total) is int and raw_total >= 1:
                total_pages = raw_total
        return sequences, total_pages

    def list_sequences(self, credential: SequencerCredential, *, search="", page=1, per_page=25):
        sequences, _ = self._list_sequences_page(
            credential.api_key,
            search=search,
            page=page,
            per_page=per_page,
        )
        return sequences

    def list_mailboxes(self, credential: SequencerCredential):
        document = self._request(credential.api_key, "GET", _MAILBOXES_PATH, retry_transient=True)
        return _parse_mailboxes(document)

    def list_custom_fields(self, credential: SequencerCredential):
        document = self._request(credential.api_key, "GET", _CUSTOM_FIELDS_PATH, retry_transient=True)
        return _parse_custom_fields(document)

    def test_connection(self, credential: SequencerCredential) -> ConnectionSnapshot:
        sequences = []
        seen_ids = set()
        page = 1
        while page <= _MAX_DISCOVERY_PAGES:
            page_items, total_pages = self._list_sequences_page(credential.api_key, page=page, per_page=50)
            for item in page_items:
                if item.id not in seen_ids:
                    seen_ids.add(item.id)
                    sequences.append(item)
            if page >= total_pages or not page_items:
                break
            page += 1
        mailboxes = self.list_mailboxes(credential)
        custom_fields_available = True
        try:
            custom_fields = self.list_custom_fields(credential)
        except SequencerError as error:
            if error.status not in {403, 404}:
                raise
            custom_fields = []
            custom_fields_available = False
        return ConnectionSnapshot(
            sequences=tuple(sequences),
            mailboxes=tuple(mailboxes),
            custom_fields=tuple(custom_fields),
            custom_fields_available=custom_fields_available,
        )

    def _update_contact_personalization(self, credential: SequencerCredential, contact: SequencerContact):
        field_values = contact.custom_fields.as_dict()
        typed_custom_fields = {}
        for key, field_id in credential.custom_field_map.items():
            if field_id and key in field_values:
                typed_custom_fields[field_id] = field_values[key]
        if not typed_custom_fields:
            return False
        payload = {"typed_custom_fields": typed_custom_fields}
        first_name = (contact.first_name or contact.custom_fields.first_name).strip()
        if first_name:
            payload["first_name"] = first_name
        path = _UPDATE_CONTACT_PATH.format(contact_id=contact.contact_id)
        self._request(credential.api_key, "PATCH", path, payload, retry_transient=False)
        return True

    def add_contact(
        self,
        credential: SequencerCredential,
        sequence_id: str,
        contact: SequencerContact,
        *,
        email_account_id="",
        idempotency_key="",
    ) -> EnrollmentResult:
        del idempotency_key  # Apollo does not document request-level idempotency keys for sequence adds.
        seq_id = _nonempty_id(sequence_id, "sequence ID")
        contact_id = _nonempty_id(contact.contact_id, "saved Apollo contact ID")
        mailbox_id = (email_account_id or credential.default_email_account_id).strip()
        if not mailbox_id:
            raise SequencerError("Select a default Apollo sending mailbox before adding contacts.")
        mailbox_id = _nonempty_id(mailbox_id, "Apollo sending mailbox ID")
        updated_fields = self._update_contact_personalization(credential, contact)
        path = _ADD_CONTACTS_PATH.format(sequence_id=seq_id)
        payload = {
            "emailer_campaign_id": seq_id,
            "contact_ids": [contact_id],
            "send_email_from_email_account_id": mailbox_id,
            "add_without_email": False,
            "add_unverified_email": False,
        }
        document = self._request(credential.api_key, "POST", path, payload, retry_transient=False)
        contacts = document.get("contacts")
        added = []
        if isinstance(contacts, list):
            for row in contacts:
                if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"].strip():
                    added.append(row["id"].strip())
        skipped_raw = document.get("skipped_contact_ids")
        skipped = tuple(
            item.strip() for item in skipped_raw
            if isinstance(item, str) and item.strip()
        ) if isinstance(skipped_raw, list) else ()
        if not added and contact_id not in skipped:
            added = [contact_id]
        return EnrollmentResult(
            sequence_id=seq_id,
            added_contact_ids=tuple(added),
            skipped_contact_ids=skipped,
            custom_fields_updated=updated_fields,
        )

    def remove_or_pause_contact(
        self,
        credential: SequencerCredential,
        sequence_id: str,
        contact_id: str,
        *,
        action="pause",
    ) -> StopResult:
        if action not in STOP_ACTIONS:
            raise SequencerError("Choose either pause or remove for the sequence contact action.")
        seq_id = _nonempty_id(sequence_id, "sequence ID")
        target_id = _nonempty_id(contact_id, "saved Apollo contact ID")
        mode = _STOP_MODES[action]
        payload = {
            "emailer_campaign_ids": [seq_id],
            "contact_ids": [target_id],
            "mode": mode,
        }
        self._request(credential.api_key, "POST", _REMOVE_OR_STOP_PATH, payload, retry_transient=False)
        return StopResult(
            sequence_id=seq_id,
            contact_ids=(target_id,),
            action=action,
            provider_mode=mode,
        )

    def verify_and_parse_webhook(self, raw_body, headers, webhook_secret):
        # Apollo lacks a general-purpose direct webhook API for all six sequence events;
        # forwarding tools post signed canonical JSON to POST /api/sequencer/events.
        return verify_hmac_webhook(raw_body, headers, webhook_secret)
