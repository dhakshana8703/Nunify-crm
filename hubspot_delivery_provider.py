"""HubSpot HTTP adapter for the R3-02 positive handoff delivery port."""

import re
from contextlib import closing, contextmanager
from urllib.parse import urlencode

from crm_core.hubspot_delivery import AmbiguousHubSpotWrite, SafeHubSpotFailure
from hubspot_provider import (
    HubSpotError, _Api, _API_HOST, _HttpError, _IdentityError, _VERSION, _secure_connection,
)


_OBJECTS = f"/crm/objects/{_VERSION}"
_KINDS = ("companies", "contacts", "deals", "notes", "meetings")
_BODY = {"notes": "hs_note_body", "meetings": "hs_meeting_body"}
# Directional, HubSpot-defined type IDs. Use unlabeled relationships for CRM objects.
_LINK_TYPE = {
    ("contacts", "companies"): 279,
    ("deals", "companies"): 341,
    ("deals", "contacts"): 3,
    ("notes", "deals"): 214,
    ("notes", "contacts"): 202,
    ("notes", "companies"): 190,
    ("meetings", "deals"): 212,
    ("meetings", "contacts"): 200,
    ("meetings", "companies"): 188,
}


def _kind(value):
    if value not in _KINDS:
        raise SafeHubSpotFailure("configuration")
    return value


def _record_id(value):
    if not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise SafeHubSpotFailure("unavailable")
    return str(value)


def _results(document):
    rows = document.get("results")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise SafeHubSpotFailure("unavailable")
    return rows


def _open_stage(closed):
    if closed is False or closed == "false":
        return True
    if closed is True or closed == "true":
        return False
    raise SafeHubSpotFailure("unavailable")


def _failure(error, creating=False):
    if isinstance(error, _HttpError):
        if creating and (error.status == 408 or error.status >= 500):
            return AmbiguousHubSpotWrite("ambiguous")
        code = {401: "authentication", 403: "scope", 409: "conflict", 429: "rate_limit"}.get(
            error.status, "unavailable" if error.status >= 500 else "rejected")
        return SafeHubSpotFailure(code)
    if isinstance(error, _IdentityError):
        return SafeHubSpotFailure("identity")
    return AmbiguousHubSpotWrite("ambiguous") if creating else SafeHubSpotFailure("unavailable")


class HubSpotDeliveryProvider:
    def __init__(self, connection_factory=_secure_connection):
        self.connection_factory = connection_factory

    @contextmanager
    def session(self, key, expected_account_id):
        with closing(self.connection_factory(_API_HOST, timeout=8)) as connection:
            try:
                api = _Api(connection, key)
                api.verify(expected_account_id)
            except HubSpotError as error:
                raise _failure(error) from None
            yield _DeliverySession(api)


class _DeliverySession:
    def __init__(self, api):
        self.api = api

    def _request(self, method, path, payload=None, *, creating=False, allow_empty=False, allow_missing=False):
        try:
            return self.api.request(method, path, payload, allow_empty=allow_empty)
        except HubSpotError as error:
            if allow_missing and isinstance(error, _HttpError) and error.status == 404:
                return None
            raise _failure(error, creating) from None

    def _find(self, kind, prop, value):
        document = self._request("POST", f"{_OBJECTS}/{kind}/search", {
            "filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}],
            "limit": 2,
        })
        rows = _results(document)
        total = document.get("total")
        if type(total) is not int or total < 0:
            raise SafeHubSpotFailure("unavailable")
        paging = document.get("paging", {})
        if not isinstance(paging, dict):
            raise SafeHubSpotFailure("unavailable")
        if total > 1 or len(rows) > 1 or paging.get("next"):
            raise SafeHubSpotFailure("conflict")
        if total != len(rows):
            raise SafeHubSpotFailure("unavailable")
        return _record_id(rows[0].get("id")) if rows else None

    def find_company(self, domain):
        return self._find("companies", "domain", domain)

    def find_contact(self, email):
        return self._find("contacts", "email", email)

    def find_deal(self, marker):
        return self._find("deals", "outbound_tool_id", marker)

    def _associated_ids(self, source, record_id, target):
        path = f"{_OBJECTS}/{source}/{_record_id(record_id)}/associations/{target}"
        query = {"limit": 100}
        found = {}
        cursors = set()
        while True:
            document = self._request("GET", path + "?" + urlencode(query))
            for row in _results(document):
                related_id = _record_id(row.get("toObjectId", row.get("id")))
                found[related_id] = None
            paging = document.get("paging", {})
            if not isinstance(paging, dict):
                raise SafeHubSpotFailure("unavailable")
            next_page = paging.get("next")
            if next_page is None:
                return list(found)
            cursor = next_page.get("after") if isinstance(next_page, dict) else None
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise SafeHubSpotFailure("unavailable")
            cursors.add(cursor)
            query["after"] = cursor

    def _associated_values(self, source, record_id, target, prop):
        identifiers = self._associated_ids(source, record_id, target)
        # HubSpot limits object batch reads to 100 IDs per request.
        for start in range(0, len(identifiers), 100):
            group = identifiers[start:start + 100]
            document = self._request("POST", f"{_OBJECTS}/{target}/batch/read", {
                "properties": [prop], "inputs": [{"id": identifier} for identifier in group],
            })
            if document.get("status") != "COMPLETE" or document.get("numErrors") or document.get("errors"):
                raise SafeHubSpotFailure("unavailable")
            results = _results(document)
            by_id = {_record_id(row.get("id")): row.get("properties") for row in results}
            if len(results) != len(group) or set(by_id) != set(group):
                raise SafeHubSpotFailure("unavailable")
            for identifier in group:
                values = by_id[identifier]
                if not isinstance(values, dict):
                    raise SafeHubSpotFailure("unavailable")
                yield identifier, values.get(prop)

    def open_deals(self, company_id, known_deal_ids=()):
        company_id = _record_id(company_id)
        seen = set()
        open_ids = []
        for identifier, closed in self._associated_values("companies", company_id, "deals", "hs_is_closed"):
            seen.add(identifier)
            if _open_stage(closed):
                open_ids.append(identifier)
        # A just-created deal may not appear in the company association listing yet.
        previous = {_record_id(identifier) for identifier in known_deal_ids}
        for identifier in sorted(previous - seen, key=int):
            deal = self._request("GET", f"{_OBJECTS}/deals/{identifier}?properties=hs_is_closed&archived=false",
                                 allow_missing=True)
            if deal is None:
                continue
            fields = deal.get("properties")
            if _record_id(deal.get("id")) != identifier or not isinstance(fields, dict):
                raise SafeHubSpotFailure("unavailable")
            if _open_stage(fields.get("hs_is_closed")):
                if company_id not in self._associated_ids("deals", identifier, "companies"):
                    raise SafeHubSpotFailure("conflict")
                open_ids.append(identifier)
        return open_ids

    def find_engagement(self, kind, deal_id, marker):
        if kind not in _BODY or not isinstance(marker, str) or not marker:
            raise SafeHubSpotFailure("configuration")
        matches = []
        for identifier, body in self._associated_values("deals", deal_id, kind, _BODY[kind]):
            if isinstance(body, str) and marker in body:
                matches.append(identifier)
        if len(matches) > 1:
            raise SafeHubSpotFailure("conflict")
        return matches[0] if matches else None

    def create(self, kind, properties, associations=()):
        path = f"{_OBJECTS}/{_kind(kind)}"
        payload = {"properties": properties}
        if associations:
            links = []
            for target, identifier in associations:
                type_id = _LINK_TYPE.get((kind, target))
                if type_id is None:
                    raise SafeHubSpotFailure("configuration")
                links.append({"to": {"id": _record_id(identifier)}, "types": [{
                    "associationCategory": "HUBSPOT_DEFINED", "associationTypeId": type_id}]})
            payload["associations"] = links
        result = self._request("POST", path, payload, creating=True)
        try:
            return _record_id(result.get("id"))
        except SafeHubSpotFailure:
            raise AmbiguousHubSpotWrite("ambiguous") from None

    def update(self, kind, identifier, properties):
        self._request("PATCH", f"{_OBJECTS}/{_kind(kind)}/{_record_id(identifier)}", {"properties": properties})

    def set_deal_owner(self, deal_id, company_id, owner_id):
        deal_id, company_id, owner_id = map(_record_id, (deal_id, company_id, owner_id))
        if company_id not in self._associated_ids("deals", deal_id, "companies"):
            raise SafeHubSpotFailure("conflict")
        path = f"{_OBJECTS}/deals/{deal_id}?properties=hubspot_owner_id&archived=false"

        def current_owner():
            record = self._request("GET", path)
            if str(record.get("id")) != deal_id or not isinstance(record.get("properties"), dict):
                raise SafeHubSpotFailure("unavailable")
            return str(record["properties"].get("hubspot_owner_id") or "")

        if current_owner() != owner_id:
            self.update("deals", deal_id, {"hubspot_owner_id": owner_id})
            if current_owner() != owner_id:
                raise SafeHubSpotFailure("unavailable")

    def associate(self, from_kind, from_id, to_kind, to_id):
        path = (f"{_OBJECTS}/{_kind(from_kind)}/{_record_id(from_id)}"
                f"/associations/default/{_kind(to_kind)}/{_record_id(to_id)}")
        self._request("PUT", path, allow_empty=True)
