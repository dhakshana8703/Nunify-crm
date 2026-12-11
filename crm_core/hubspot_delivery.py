"""Deliver one enrolled positive handoff, independently of HTTP, Flask, SQL and mail."""

from datetime import datetime, timezone
from html import escape
from typing import ContextManager, Protocol
from uuid import uuid4

from crm_core.contacts import EMAIL
from crm_core.handoffs import POSITIVE_OUTCOMES
from crm_core.hubspot import require_admin, valid_template
from organization_identity import root_domain


# Only these local messages may be stored or presented. Providers can return keys, emails
# or note text in both error responses and exception messages.
_ERRORS = {
    "authentication": "HubSpot rejected the credential. Test the connection in HubSpot settings.",
    "identity": "The HubSpot account could not be verified as the configured developer test account.",
    "scope": "HubSpot denied access. Check the Service Key permissions and retry.",
    "configuration": "Check the saved HubSpot connection, pipeline, initial stage, deal template and AE mapping.",
    "contact": "A visible, valid email is needed to match this contact in HubSpot.",
    "account": "A company name and root domain are needed to match this account in HubSpot.",
    "restricted": "The account or contact is restricted. Review its outreach status.",
    "meeting": "The handoff needs a valid positive outcome and a booked meeting needs a time with a timezone.",
    "rate_limit": "HubSpot rate-limited the request. Retry after the limit clears.",
    "conflict": "HubSpot has multiple matches or an identity conflict. Review the matching records before retrying.",
    "ambiguous": "HubSpot may have accepted a create. Retry to check for its record before submitting again.",
    "rejected": "HubSpot rejected the data. Check the configured fields, permissions and mappings before retrying.",
    "unavailable": "HubSpot is unavailable. Retry when the connection is available.",
    "unknown": "Delivery was interrupted. Check the connection and retry to reconcile progress.",
}


class SafeHubSpotFailure(Exception):
    """Explicit provider rejection or safe local validation failure."""

    def __init__(self, code):
        self.code = code if code in _ERRORS else "unknown"
        super().__init__(_ERRORS[self.code])


class AmbiguousHubSpotWrite(SafeHubSpotFailure):
    """A create could have reached HubSpot. Preserve its durable intent."""

    def __init__(self, code="ambiguous"):
        super().__init__(code)


class DeliveryBusy(Exception):
    """The handoff or its account is claimed elsewhere, or the fencing token expired."""


class DeliveryStore(Protocol):
    def claim(self, handoff_id, token, at, *, retry): ...
    def reroute_checkpoint(self, handoff_id, token, owner_id, at, *, confirmed): ...
    def credentials(self): ...
    def checkpoint(self, handoff_id, token, at, **fields): ...
    def finish(self, handoff_id, token, at): ...
    def fail(self, handoff_id, token, at, code, message): ...


class DeliveryGateway(Protocol):
    def find_company(self, domain) -> str | None: ...
    def find_contact(self, email) -> str | None: ...
    def find_deal(self, marker) -> str | None: ...
    def open_deals(self, company_id, known_deal_ids=()) -> list[str]: ...
    def set_deal_owner(self, deal_id, company_id, owner_id): ...
    def find_engagement(self, kind, deal_id, marker) -> str | None: ...
    def create(self, kind, properties, associations=()) -> str: ...
    def update(self, kind, remote_id, properties): ...
    def associate(self, from_kind, from_id, to_kind, to_id): ...


class DeliveryProvider(Protocol):
    def session(self, key, expected_account_id) -> ContextManager[DeliveryGateway]: ...


def _instant(value):
    try:
        instant = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if instant.utcoffset() is None:
            raise ValueError
        return instant.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError):
        raise SafeHubSpotFailure("meeting") from None


def _validate(row, expected_portal):
    if row.get("blocked"):
        raise SafeHubSpotFailure("restricted")
    if row.get("identity_conflict"):
        raise SafeHubSpotFailure("conflict")
    if not expected_portal or not expected_portal.isascii() or not expected_portal.isdecimal():
        raise SafeHubSpotFailure("configuration")
    if str(row.get("portal_id") or "") != expected_portal:
        raise SafeHubSpotFailure("identity")
    if any(not row.get(field) for field in ("owner_id", "pipeline_id", "stage_id", "deal_template", "delivery_key")):
        raise SafeHubSpotFailure("configuration")
    try:
        valid_template(row["deal_template"])
    except ValueError:
        raise SafeHubSpotFailure("configuration") from None
    domain = root_domain(row.get("domain") or "")
    if not row.get("company_name") or not domain:
        raise SafeHubSpotFailure("account")
    email = str(row.get("contact_email") or "").strip().lower()
    if len(email) > 254 or not EMAIL.fullmatch(email) or not email.isprintable():
        raise SafeHubSpotFailure("contact")
    if row.get("outcome") not in POSITIVE_OUTCOMES:
        raise SafeHubSpotFailure("meeting")
    meeting = _instant(row["meeting_at"]) if row.get("meeting_at") or row["outcome"] == "meeting_booked" else None
    return domain, email, _instant(row.get("created_at")), meeting


def _attribution(row, marker):
    result = {"outbound_tool_id": marker}
    for prop, field in (("source", "source"), ("play", "play"), ("account_type", "account_type"),
                        ("platform", "platform"), ("sdr", "sdr_name")):
        if row.get(field):
            result["outbound_" + prop] = str(row[field])
    return result


def _note(row, meeting, marker):
    lines = [
        f"Positive type: {POSITIVE_OUTCOMES[row['outcome']]}",
        f"Meeting time: {meeting or 'None recorded'}",
        f"SDR context: {row.get('context') or ''}",
        f"Agreed next step: {row.get('next_step') or ''}",
        "Why this account",
        *(row.get("signals") or ["No saved signals"]),
        "Recent activities",
        *((row.get("activities") or ["No saved activities"])[:10]),
        marker,
    ]
    escaped = [escape(str(line)).replace("\n", "<br>") for line in lines]
    body = "<br>".join(escaped)
    if len(body) <= 65536:
        return body
    # Preserve every activity heading and the recovery marker when HTML escaping
    # expands a valid long CRM note beyond HubSpot's 65,536-character limit.
    budget = (65536 - 4 * (len(escaped) - 1)) // len(escaped)
    return "<br>".join(line if len(line) <= budget else line[:budget - 1] + "…" for line in escaped)


class _Attempt:
    """Record create intent and returned identity on opposite sides of the remote call."""

    def __init__(self, store, row, token, clock, gateway):
        self.store = store
        self.row = row
        self.token = token
        self.clock = clock
        self.gateway = gateway

    def save(self, **fields):
        self.store.checkpoint(self.row["handoff_id"], self.token, self.clock(), **fields)
        self.row.update(fields)

    def ensure_object(self, kind, field, lookup, properties, associations=()):
        if self.row.get(field):
            return str(self.row[field])
        found = lookup()
        if found:
            fields = {field: str(found)}
            if self.row.get("pending_create") == kind:
                fields["pending_create"] = None
            self.save(**fields)
            return str(found)
        if self.row.get("pending_create"):
            # Search indexing and associations can lag successful HubSpot writes.
            # Absence alone cannot distinguish a lost response from a lost request.
            raise AmbiguousHubSpotWrite()
        self.save(pending_create=kind)
        try:
            remote_id = self.gateway.create(kind, properties, associations)
        except AmbiguousHubSpotWrite:
            raise
        except SafeHubSpotFailure:
            # Only an explicit rejection permits another create on a later attempt.
            self.save(pending_create=None)
            raise
        if not remote_id:
            raise AmbiguousHubSpotWrite()
        self.save(**{field: str(remote_id), "pending_create": None})
        return str(remote_id)

    def deal(self, company, contact, marker):
        row = self.row
        if row.get("deal_id"):
            return str(row["deal_id"])
        ours = self.gateway.find_deal(marker)
        if ours:
            self.save(deal_id=str(ours), existing_deal=False, pending_create=None)
            return str(ours)
        if row.get("pending_create"):
            raise AmbiguousHubSpotWrite()
        deals = self.gateway.open_deals(company, known_deal_ids=row.get("known_deal_ids", ()))
        if len(deals) > 1:
            raise SafeHubSpotFailure("conflict")
        if deals:
            self.save(deal_id=str(deals[0]), existing_deal=True)
            return str(deals[0])
        properties = _attribution(row, marker)
        properties.update(
            dealname=row["deal_template"].format(account=row["company_name"], type=row.get("account_type") or "Unknown"),
            pipeline=row["pipeline_id"], dealstage=row["stage_id"], hubspot_owner_id=row["owner_id"],
        )
        # The exact marker lookup already ran before the open-deal decision.
        return self.ensure_object("deals", "deal_id", lambda: None, properties,
                                  (("companies", company), ("contacts", contact)))

    def deliver(self, domain, email, created_at, meeting_at):
        row, gateway = self.row, self.gateway
        marker = f"nunify-handoff-{row['delivery_key']}"
        company_metadata = _attribution(row, f"nunify-account-{row['account_id']}")
        company = self.ensure_object("companies", "company_id", lambda: gateway.find_company(domain),
                                     {"domain": domain, "name": row["company_name"], **company_metadata})
        gateway.update("companies", company, company_metadata)
        names = (row.get("contact_name") or "").strip().split(maxsplit=1)
        person = {"email": email}
        person.update(zip(("firstname", "lastname"), names))
        contact = self.ensure_object("contacts", "contact_id", lambda: gateway.find_contact(email), person)
        gateway.associate("contacts", contact, "companies", company)
        deal = self.deal(company, contact, marker)
        gateway.associate("deals", deal, "companies", company)
        gateway.associate("deals", deal, "contacts", contact)
        if row.get("reroute_state") in ("waiting", "failed", "syncing"):
            # An explicit Manager override also applies when this handoff reuses an open deal.
            self.store.reroute_checkpoint(row["handoff_id"], self.token, row["owner_id"], self.clock(), confirmed=False)
            gateway.set_deal_owner(deal, company, row["owner_id"])
            self.store.reroute_checkpoint(row["handoff_id"], self.token, row["owner_id"], self.clock(), confirmed=True)

        note_marker = marker + "-note"
        self.ensure_object("notes", "note_id", lambda: gateway.find_engagement("notes", deal, note_marker),
                           {"hs_timestamp": created_at, "hs_note_body": _note(row, meeting_at, note_marker)},
                           (("deals", deal),))
        if row["outcome"] == "meeting_booked":
            meeting_marker = marker + "-meeting"
            self.ensure_object("meetings", "meeting_id", lambda: gateway.find_engagement("meetings", deal, meeting_marker),
                               {"hs_timestamp": meeting_at, "hs_meeting_start_time": meeting_at,
                                "hs_meeting_title": f"Outbound meeting - {row['company_name']}",
                                "hs_meeting_body": meeting_marker, "hubspot_owner_id": row["owner_id"]},
                               (("deals", deal), ("contacts", contact), ("companies", company)))


class HubSpotDelivery:
    def __init__(self, store: DeliveryStore, provider: DeliveryProvider, expected_account_id, clock=None):
        self.store = store
        self.provider = provider
        self.expected_account_id = str(expected_account_id or "").strip()
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def push(self, handoff_id, *, actor=None):
        if actor is not None:
            require_admin(actor)
        token = uuid4().hex
        try:
            row = self.store.claim(handoff_id, token, self.clock(), retry=actor is not None)
            if row is None:
                return "ineligible"
            try:
                inputs = _validate(row, self.expected_account_id)
                with self.provider.session(self.store.credentials(), self.expected_account_id) as gateway:
                    _Attempt(self.store, row, token, self.clock, gateway).deliver(*inputs)
                self.store.finish(handoff_id, token, self.clock())
                return "pushed"
            except DeliveryBusy:
                raise
            except SafeHubSpotFailure as error:
                code = error.code
            except Exception:
                code = "unknown"
            self.store.fail(handoff_id, token, self.clock(), code, _ERRORS[code])
            return "failed"
        except DeliveryBusy:
            return "busy"
