"""Read-only HubSpot HTTP adapter for the R3-04 inbound suppression sync port."""

from contextlib import closing, contextmanager
from urllib.parse import urlencode

from crm_core.hubspot_delivery import SafeHubSpotFailure
from hubspot_delivery_provider import _OBJECTS, _failure, _record_id, _results
from hubspot_provider import HubSpotError, _Api, _API_HOST, _secure_connection


class HubSpotInboundProvider:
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
            yield _InboundSession(api)


class _InboundSession:
    def __init__(self, api):
        self.api = api

    def _request(self, method, path, payload=None):
        try:
            return self.api.request(method, path, payload)
        except HubSpotError as error:
            raise _failure(error) from None

    def _search_all(self, kind, filter_group, properties):
        rows = []
        after = None
        cursors = set()
        while True:
            payload = {"filterGroups": [filter_group], "properties": list(properties), "limit": 100}
            if after is not None:
                payload["after"] = after
            document = self._request("POST", f"{_OBJECTS}/{kind}/search", payload)
            rows.extend(_results(document))
            paging = document.get("paging", {})
            if not isinstance(paging, dict):
                raise SafeHubSpotFailure("unavailable")
            next_page = paging.get("next")
            if next_page is None:
                return rows
            cursor = next_page.get("after") if isinstance(next_page, dict) else None
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise SafeHubSpotFailure("unavailable")
            cursors.add(cursor)
            after = cursor

    def _deal_company_ids(self, deal_id):
        path = f"{_OBJECTS}/deals/{_record_id(deal_id)}/associations/companies"
        query = {"limit": 100}
        found = []
        seen = set()
        cursors = set()
        while True:
            document = self._request("GET", path + "?" + urlencode(query))
            for row in _results(document):
                company_id = _record_id(row.get("toObjectId", row.get("id")))
                if company_id not in seen:
                    seen.add(company_id)
                    found.append(company_id)
            paging = document.get("paging", {})
            if not isinstance(paging, dict):
                raise SafeHubSpotFailure("unavailable")
            next_page = paging.get("next")
            if next_page is None:
                return found
            cursor = next_page.get("after") if isinstance(next_page, dict) else None
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise SafeHubSpotFailure("unavailable")
            cursors.add(cursor)
            query["after"] = cursor

    def customer_domains(self):
        rows = self._search_all(
            "companies",
            {"filters": [{"propertyName": "lifecyclestage", "operator": "EQ", "value": "customer"}]},
            ("domain",),
        )
        domains = []
        for row in rows:
            _record_id(row.get("id"))
            props = row.get("properties")
            if not isinstance(props, dict):
                raise SafeHubSpotFailure("unavailable")
            domain = props.get("domain")
            if isinstance(domain, str) and domain.strip():
                domains.append(domain.strip())
        return domains

    def open_deal_domains(self):
        deals = self._search_all(
            "deals",
            {"filters": [{"propertyName": "hs_is_closed", "operator": "EQ", "value": "false"}]},
            ("hs_is_closed",),
        )
        company_ids = []
        seen_companies = set()
        for deal in deals:
            for company_id in self._deal_company_ids(deal.get("id")):
                if company_id not in seen_companies:
                    seen_companies.add(company_id)
                    company_ids.append(company_id)
        domains = []
        for start in range(0, len(company_ids), 100):
            group = company_ids[start:start + 100]
            document = self._request("POST", f"{_OBJECTS}/companies/batch/read", {
                "properties": ["domain"], "inputs": [{"id": identifier} for identifier in group],
            })
            if document.get("status") != "COMPLETE" or document.get("numErrors") or document.get("errors"):
                raise SafeHubSpotFailure("unavailable")
            results = _results(document)
            by_id = {_record_id(row.get("id")): row.get("properties") for row in results}
            if len(results) != len(group) or set(by_id) != set(group):
                raise SafeHubSpotFailure("unavailable")
            for identifier in group:
                props = by_id[identifier]
                if not isinstance(props, dict):
                    raise SafeHubSpotFailure("unavailable")
                domain = props.get("domain")
                if isinstance(domain, str) and domain.strip():
                    domains.append(domain.strip())
        return domains
