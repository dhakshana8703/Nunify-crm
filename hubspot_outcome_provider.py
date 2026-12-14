"""Read-only HubSpot deal snapshot adapter for the nightly outcome sync."""

import re
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from crm_core.hubspot_delivery import SafeHubSpotFailure
from crm_core.hubspot_outcomes import DealOutcome
from hubspot_delivery_provider import _OBJECTS, _failure, _record_id, _results
from hubspot_provider import HubSpotError, _Api, _API_HOST, _HttpError, _secure_connection


_DEALS = f"{_OBJECTS}/0-3"
_CLOSED_FLAGS = ("hs_is_closed", "hs_is_closed_won", "hs_is_closed_lost")
_PROPERTIES = ("dealstage", "amount", "deal_currency_code", "closedate", *_CLOSED_FLAGS)
_BATCH_LIMIT = 100
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_DEAL_FLAGS = {
    (False, False, False): "open",
    (True, True, False): "won",
    (True, False, True): "lost",
}


def _close_date(raw):
    if raw is None or raw == "":
        return None
    try:
        if re.fullmatch(r"-?[0-9]+", str(raw)):
            epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
            return (epoch + timedelta(milliseconds=int(raw))).date()
        if isinstance(raw, str):
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw):
                return date.fromisoformat(raw)
            timestamp = datetime.fromisoformat(raw)
            if timestamp.tzinfo is not None:
                return timestamp.astimezone(timezone.utc).date()
    except (OverflowError, ValueError):
        pass
    raise SafeHubSpotFailure("unavailable")


def _amount(raw):
    if raw is None or raw == "":
        return None
    if isinstance(raw, str) and _DECIMAL.fullmatch(raw):
        try:
            if Decimal(raw).is_finite():
                return raw
        except InvalidOperation:
            pass
    raise SafeHubSpotFailure("unavailable")


def _flag(raw):
    if raw is True or raw == "true":
        return True
    if raw is False or raw == "false":
        return False
    raise SafeHubSpotFailure("unavailable")


def _snapshot(row):
    archived = row.get("archived", False)
    if not isinstance(archived, bool):
        raise SafeHubSpotFailure("unavailable")
    if archived:
        return None
    properties = row.get("properties")
    if not isinstance(properties, dict):
        raise SafeHubSpotFailure("unavailable")
    stage = properties.get("dealstage")
    currency = properties.get("deal_currency_code")
    if not isinstance(stage, str) or not stage.strip():
        raise SafeHubSpotFailure("unavailable")
    if currency not in (None, "") and (not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency)):
        raise SafeHubSpotFailure("unavailable")
    flags = tuple(_flag(properties.get(name)) for name in _CLOSED_FLAGS)
    outcome = _DEAL_FLAGS.get(flags)
    if outcome is None:
        raise SafeHubSpotFailure("unavailable")
    return DealOutcome(deal_stage=stage, amount=_amount(properties.get("amount")), currency=currency or None,
                       close_date=_close_date(properties.get("closedate")), outcome=outcome)


class HubSpotOutcomeProvider:
    def __init__(self, connection_factory=_secure_connection):
        self.connection_factory = connection_factory

    def fetch_deals(self, key, expected_account_id, deal_ids):
        identifiers = list(dict.fromkeys(_record_id(identifier) for identifier in deal_ids))
        if not identifiers:
            return {}
        snapshots = {}
        with closing(self.connection_factory(_API_HOST, timeout=8)) as connection:
            try:
                api = _Api(connection, key)
                api.verify(expected_account_id)
                for start in range(0, len(identifiers), _BATCH_LIMIT):
                    batch = self._read_batch(api, identifiers[start:start + _BATCH_LIMIT])
                    for identifier, row in batch.items():
                        snapshot = _snapshot(row)
                        if snapshot is not None:
                            snapshots[identifier] = snapshot
            except HubSpotError as error:
                raise _failure(error) from None
        return snapshots

    def _read_batch(self, api, identifiers):
        document = api.request("POST", f"{_DEALS}/batch/read", {
            "inputs": [{"id": identifier} for identifier in identifiers],
            "properties": list(_PROPERTIES),
        })
        if document.get("status") != "COMPLETE":
            raise SafeHubSpotFailure("unavailable")
        results = _results(document)
        rows = {_record_id(row.get("id")): row for row in results}
        expected = set(identifiers)
        if len(rows) != len(results) or rows.keys() - expected:
            raise SafeHubSpotFailure("unavailable")
        missing = expected - rows.keys()
        errors = document.get("errors", [])
        if ((document.get("numErrors") and not errors) or not isinstance(errors, list)
                or (errors and not missing) or any(
                    not isinstance(error, dict) or error.get("category") != "OBJECT_NOT_FOUND" for error in errors
                )):
            raise SafeHubSpotFailure("unavailable")

        # A batch omission alone says nothing about the deal's outcome. Confirm by exact ID.
        for identifier in identifiers:
            if identifier in missing:
                row = self._read_one(api, identifier)
                if row is not None:
                    rows[identifier] = row
        return rows

    def _read_one(self, api, identifier):
        query = urlencode({"properties": ",".join(_PROPERTIES), "archived": "false"})
        try:
            row = api.request("GET", f"{_DEALS}/{identifier}?{query}")
        except _HttpError as error:
            if error.status == 404:
                return None
            raise
        if _record_id(row.get("id")) != identifier:
            raise SafeHubSpotFailure("unavailable")
        return row
