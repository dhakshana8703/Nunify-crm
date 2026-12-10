"""HTTP adapter for the R3-01 HubSpot settings port."""

import json
import re
from contextlib import closing
from http.client import HTTPException, HTTPSConnection
from urllib.parse import urlencode


_API_HOST = "api.hubapi.com"
_VERSION = "2026-09"
_ACCOUNT = f"/account-info/{_VERSION}/details"
_PIPELINES = f"/crm/pipelines/{_VERSION}/0-3"
_OWNERS = f"/crm/owners/{_VERSION}"
_PROPERTIES = f"/crm/properties/{_VERSION}"
_MAX_RESPONSE = 16 * 1024 * 1024
_GROUPS = {"0-2": "companyinformation", "0-3": "dealinformation"}
_PROPERTY_LABELS = {
    "outbound_source": "Outbound source",
    "outbound_play": "Outbound play",
    "outbound_account_type": "Outbound account type",
    "outbound_platform": "Outbound platform",
    "outbound_sdr": "Outbound SDR",
    "outbound_tool_id": "Outbound tool ID",
}


class HubSpotError(ValueError):
    """A message suitable for display to the operator, with no provider payload."""


class _IdentityError(HubSpotError):
    """The provider returned an account outside the configured test target."""


class _HttpError(HubSpotError):
    def __init__(self, status, description=None):
        self.status = status
        messages = {
            400: "HubSpot rejected the request. Review the property configuration.",
            401: "HubSpot rejected the Service Key. Check whether it is valid.",
            403: "The Service Key lacks a required HubSpot scope or account permission.",
            404: "HubSpot could not find the requested resource.",
            409: "A HubSpot property conflicted with the requested definition.",
            429: "HubSpot's rate limit was reached. Try again later.",
        }
        if 300 <= status < 400:
            message = "HubSpot returned an unexpected redirect. The request was stopped."
        elif status >= 500:
            message = "HubSpot is temporarily unavailable. Try again later."
        else:
            message = messages.get(status, "HubSpot rejected the request.")
        super().__init__(description or message)


def _malformed():
    return HubSpotError("HubSpot returned incomplete or unreadable data.")


def _secure_connection(host, timeout):
    connection = HTTPSConnection(host, timeout=timeout)
    # A process-wide HTTP debug level prints Authorization headers directly to stdout.
    connection.set_debuglevel(0)
    return connection


def _rows(document, name="results"):
    rows = document.get(name)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise _malformed()
    return rows


def _id(row):
    value = row.get("id")
    if not isinstance(value, str) or not value.strip():
        raise _malformed()
    return value


def _choice(row):
    label = row.get("label")
    if not isinstance(label, str) or not label.strip():
        raise _malformed()
    return {"id": _id(row), "label": label}


def _require_compatible(prop, name, object_type):
    metadata = prop.get("modificationMetadata", {})
    if (prop.get("name") != name or prop.get("type") != "string" or prop.get("fieldType") != "text"
            or prop.get("archived") or prop.get("calculated") or not isinstance(metadata, dict)
            or metadata.get("readOnlyValue")):
        kind = "company" if object_type == "0-2" else "deal"
        raise HubSpotError(f"The {kind} property {name} must be an active, writable text property.")


class _Api:
    def __init__(self, connection, key):
        self.connection = connection
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=\-]+", key):
            raise HubSpotError("Enter a valid HubSpot Service Key.")
        self.key = key

    def request(self, method, path, payload=None, *, allow_empty=False):
        headers = {"Authorization": "Bearer " + self.key, "Accept": "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            self.connection.request(method, path, headers=headers, body=body)
            with closing(self.connection.getresponse()) as response:
                raw = response.read(_MAX_RESPONSE + 1)
                if not 200 <= response.status < 300:
                    raise _HttpError(response.status)
                if len(raw) > _MAX_RESPONSE or self.key.encode("ascii") in raw:
                    raise _malformed()
                if allow_empty and not raw and response.status in (200, 201, 204):
                    return {}
                document = json.loads(raw)
        except (HTTPException, OSError):
            raise HubSpotError("HubSpot could not be reached. Try again later.") from None
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            raise _malformed() from None
        if not isinstance(document, dict):
            raise _malformed()
        return document

    def verify(self, expected):
        expected = str(expected)
        if not re.fullmatch(r"[1-9][0-9]*", expected):
            raise HubSpotError("Configure the authorized HubSpot developer test account ID.")
        try:
            identity = self.request("GET", _ACCOUNT)
        except _HttpError as error:
            if error.status == 403:
                raise _HttpError(403, "HubSpot denied the account details read. Check the test Service Key's "
                                 "scopes and activity log before retrying Test connection.") from None
            raise
        if str(identity.get("portalId")) != expected or identity.get("accountType") != "DEVELOPER_TEST":
            raise _IdentityError("This Service Key does not identify the authorized HubSpot developer test account.")
        return expected

    def owners(self):
        owners = []
        after = None
        seen = set()
        while True:
            query = {"limit": 100, "archived": "false"}
            if after:
                query["after"] = after
            document = self.request("GET", _OWNERS + "?" + urlencode(query))
            for row in _rows(document):
                if row.get("archived"):
                    continue
                owner_id = _id(row)
                names = [row.get("firstName"), row.get("lastName")]
                label = " ".join(name.strip() for name in names if isinstance(name, str) and name.strip())
                owners.append({"id": owner_id, "label": label or f"Owner {owner_id}"})
            paging = document.get("paging", {})
            if not isinstance(paging, dict):
                raise _malformed()
            next_page = paging.get("next")
            if next_page is None:
                return owners
            after = next_page.get("after") if isinstance(next_page, dict) else None
            if not isinstance(after, str) or not after or after in seen:
                raise _malformed()
            seen.add(after)

    def missing_properties(self):
        missing = []
        for object_type in _GROUPS:
            properties = _rows(self.request("GET", f"{_PROPERTIES}/{object_type}"))
            by_name = {prop["name"]: prop for prop in properties if isinstance(prop.get("name"), str)}
            if len(by_name) != len(properties):
                raise _malformed()
            for name in _PROPERTY_LABELS:
                if name in by_name:
                    _require_compatible(by_name[name], name, object_type)
                else:
                    missing.append((object_type, name))
        return missing

    def create_property(self, object_type, name):
        path = f"{_PROPERTIES}/{object_type}"
        payload = {"groupName": _GROUPS[object_type], "name": name, "label": _PROPERTY_LABELS[name],
                   "type": "string", "fieldType": "text"}
        try:
            prop = self.request("POST", path, payload)
        except _HttpError as failure:
            if failure.status not in (400, 409):
                raise
            # Another admin can complete the same setup between listing and creating.
            try:
                prop = self.request("GET", f"{path}/{name}")
            except _HttpError as lookup_error:
                if lookup_error.status != 404:
                    raise
                kind = "company" if object_type == "0-2" else "deal"
                raise HubSpotError(f"{failure} Check the Service Key activity log for the "
                                   f"{kind} property {name}.") from None
            _require_compatible(prop, name, object_type)
            return False
        _require_compatible(prop, name, object_type)
        return True


class HubSpotProvider:
    def __init__(self, connection_factory=_secure_connection):
        self.connection_factory = connection_factory

    def catalog(self, key, expected_account_id):
        with closing(self.connection_factory(_API_HOST, timeout=8)) as connection:
            api = _Api(connection, key)
            portal_id = api.verify(expected_account_id)
            pipelines = []
            for row in _rows(api.request("GET", _PIPELINES)):
                if row.get("archived"):
                    continue
                stages = [_choice(stage) for stage in _rows(row, "stages") if not stage.get("archived")]
                pipelines.append(dict(_choice(row), stages=stages))
            catalog = {"account_id": portal_id, "pipelines": pipelines, "owners": api.owners()}
            if key in json.dumps(catalog):
                raise _malformed()
            return catalog

    def ensure_properties(self, key, expected_account_id):
        with closing(self.connection_factory(_API_HOST, timeout=8)) as connection:
            api = _Api(connection, key)
            api.verify(expected_account_id)
            missing = api.missing_properties()
            created = sum(api.create_property(object_type, name) for object_type, name in missing)
            return {"created": created, "existing": len(_GROUPS) * len(_PROPERTY_LABELS) - created}
