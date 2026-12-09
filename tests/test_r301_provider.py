import io
import json
import unittest
from contextlib import redirect_stdout
from http.client import HTTPSConnection
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hubspot_provider import HubSpotError, HubSpotProvider


KEY = "offline-only-service-key"
PORTAL = "248280177"
IDENTITY = "/account-info/2026-09/details"
PIPELINES = "/crm/pipelines/2026-09/0-3"
OWNERS = "/crm/owners/2026-09"
PROPERTIES = "/crm/properties/2026-09/"
NAMES = {"outbound_source", "outbound_play", "outbound_account_type",
         "outbound_platform", "outbound_sdr", "outbound_tool_id"}


class OfflineHubSpot:
    def __init__(self):
        self.requests = []
        self.identity = {"portalId": int(PORTAL), "accountType": "DEVELOPER_TEST"}
        self.fields = {"0-2": {}, "0-3": {}}
        self.intercept = lambda method, path, data: None

    def __call__(self, host, timeout):
        assert host == "api.hubapi.com" and timeout > 0
        return self

    def close(self):
        pass

    def request(self, method, target, body=None, headers=None):
        assert headers["Authorization"] == "Bearer " + KEY
        assert KEY not in target
        parts = urlsplit(target)
        assert not parts.netloc
        self.requests.append((method, target))
        data = json.loads(body) if body else None
        reply = self.intercept(method, parts.path, data)
        if reply is None:
            reply = self.respond(method, parts.path, parse_qs(parts.query), data)
        status, payload = reply
        self.response = io.BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
        self.response.status = status

    def getresponse(self):
        return self.response

    def respond(self, method, path, query, data):
        if path == IDENTITY:
            return 200, self.identity
        if path == PIPELINES:
            return 200, {"results": [
                {"id": "december", "label": "Sales", "stages": [
                    {"id": "appt", "label": "First meeting"}, {"id": "old", "archived": True}]},
                {"id": "archived", "archived": True}]}
        if path == OWNERS:
            if "after" not in query:
                return 200, {"results": [{"id": "7", "firstName": "Test", "lastName": "Owner",
                                         "email": "hidden@example.test", "userId": 888}],
                             "paging": {"next": {"after": "x + &", "link": "https://example.test/"}}}
            assert query["after"] == ["x + &"]
            return 200, {"results": [{"id": "8", "lastName": "Sales"}, {"id": "9", "archived": True}]}
        if path.startswith(PROPERTIES):
            object_type, _, name = path[len(PROPERTIES):].partition("/")
            entries = self.fields[object_type]
            if method == "GET":
                if name:
                    return (200, entries[name]) if name in entries else (404, {})
                return 200, {"results": list(entries.values())}
            assert method == "POST" and not name and data["name"] in NAMES
            assert data["type"] == "string" and data["fieldType"] == "text"
            assert data["groupName"] == {"0-2": "companyinformation", "0-3": "dealinformation"}[object_type]
            assert data["name"] not in entries
            entries[data["name"]] = data
            return 201, data
        raise AssertionError("Unexpected operation")


class HubSpotProviderTest(unittest.TestCase):
    def setUp(self):
        self.remote = OfflineHubSpot()
        self.provider = HubSpotProvider(connection_factory=self.remote)

    def test_catalog_selects_active_ids_and_follows_only_cursors(self):
        self.assertEqual(self.provider.catalog(KEY, PORTAL), {"account_id": PORTAL, "pipelines": [
            {"id": "december", "label": "Sales", "stages": [{"id": "appt", "label": "First meeting"}]}],
            "owners": [{"id": "7", "label": "Test Owner"}, {"id": "8", "label": "Sales"}]})
        self.assertEqual(self.remote.requests[0], ("GET", IDENTITY))
        self.assertTrue(all(method == "GET" for method, _ in self.remote.requests))

    def test_identity_mismatch_or_missing_blocks_all_further_requests(self):
        for operation in (self.provider.catalog, self.provider.ensure_properties):
            for identity in ({"portalId": 7, "accountType": "DEVELOPER_TEST"},
                             {"portalId": PORTAL, "accountType": "STANDARD"},
                             {"portalId": PORTAL, "accountType": "SANDBOX"}, {"portalId": PORTAL}, {}):
                with self.subTest(operation=operation.__name__, identity=identity):
                    self.remote.requests.clear()
                    self.remote.identity = identity
                    with self.assertRaises(HubSpotError):
                        operation(KEY, PORTAL)
                    self.assertEqual(self.remote.requests, [("GET", IDENTITY)])

    def test_identity_permission_failure_names_failed_read_and_blocks_writes(self):
        self.remote.intercept = lambda *args: (403, {"message": KEY})
        with self.assertRaisesRegex(HubSpotError, "account details") as error:
            self.provider.ensure_properties(KEY, PORTAL)
        self.assertNotIn(KEY, str(error.exception))
        self.assertEqual(self.remote.requests, [("GET", IDENTITY)])

    def test_https_wire_confines_bearer_to_header_and_disables_debug_output(self):
        writes = []
        class Wire:
            def sendall(self, message):
                writes.append(message)

            def makefile(self, *args):
                return io.BytesIO(b"HTTP/1.1 302 Found\r\nLocation: https://other.example/\r\n"
                                  b"Content-Length: 0\r\nConnection: close\r\n\r\n")

            def close(self):
                pass

        output = io.StringIO()
        with patch.object(HTTPSConnection, "debuglevel", 1), \
                patch.object(HTTPSConnection, "connect", lambda transport: setattr(transport, "sock", Wire())), \
                redirect_stdout(output):
            with self.assertRaisesRegex(HubSpotError, "redirect"):
                HubSpotProvider().catalog(KEY, PORTAL)
        request = b"".join(writes).decode()
        self.assertEqual(request.count(KEY), 1)
        self.assertIn("Authorization: Bearer " + KEY + "\r\n", request)
        self.assertIn("GET /account-info/2026-09/details HTTP/1.1\r\n", request)
        self.assertIn("Host: api.hubapi.com\r\n", request)
        self.assertNotIn("other.example", request)
        self.assertNotIn(KEY, output.getvalue())

    def test_auth_scope_rate_failure_and_redirect_are_sanitized(self):
        for status, message in ((401, "Service Key"), (403, "scope"), (429, "rate"),
                                (503, "unavailable"), (302, "redirect")):
            with self.subTest(status=status):
                self.remote.requests.clear()
                self.remote.intercept = lambda *args: (status, {"message": KEY})
                with self.assertRaisesRegex(HubSpotError, message) as error:
                    self.provider.catalog(KEY, PORTAL)
                self.assertNotIn(KEY, str(error.exception))
                self.assertEqual(len(self.remote.requests), 1)

    def test_transport_malformed_response_and_echoed_key_are_sanitized(self):
        for payload in (b"bad json", b"[]", dict(self.remote.identity, echo=KEY)):
            self.remote.intercept = lambda *args: (200, payload)
            with self.assertRaises(HubSpotError) as error:
                self.provider.catalog(KEY, PORTAL)
            self.assertNotIn(KEY, str(error.exception))
        def timeout(*args):
            raise TimeoutError(KEY)
        self.remote.intercept = timeout
        with self.assertRaises(HubSpotError) as error:
            self.provider.catalog(KEY, PORTAL)
        self.assertNotIn(KEY, str(error.exception))

    def test_repeated_owner_cursor_and_missing_stages_fail_closed(self):
        self.remote.intercept = lambda method, path, data: (
            (200, {"results": [], "paging": {"next": {"after": "repeat"}}}) if path == OWNERS else None)
        with self.assertRaises(HubSpotError):
            self.provider.catalog(KEY, PORTAL)
        self.assertLess(len(self.remote.requests), 6)
        self.remote.intercept = lambda method, path, data: (
            (200, {"results": [{"id": "d", "label": "Sales"}]}) if path == PIPELINES else None)
        with self.assertRaises(HubSpotError):
            self.provider.catalog(KEY, PORTAL)

    def test_create_and_replay_preserve_existing_customizations(self):
        existing = {"name": "outbound_play", "label": "Local label", "type": "string", "fieldType": "text"}
        self.remote.fields["0-2"]["outbound_play"] = existing.copy()
        self.assertEqual(self.provider.ensure_properties(KEY, PORTAL), {"created": 11, "existing": 1})
        self.assertEqual(self.remote.fields["0-2"]["outbound_play"], existing)
        self.remote.requests.clear()
        self.assertEqual(self.provider.ensure_properties(KEY, PORTAL), {"created": 0, "existing": 12})
        self.assertTrue(all(method == "GET" for method, _ in self.remote.requests))
        for entries in self.remote.fields.values():
            self.assertEqual(set(entries), NAMES)

    def test_incompatible_definition_prevents_any_writes(self):
        base = {"type": "string", "fieldType": "text", "name": "outbound_source"}
        for change in ({"type": "enumeration"}, {"fieldType": "select"},
                       {"modificationMetadata": {"readOnlyValue": True}}, {"calculated": True}):
            self.remote.requests.clear()
            self.remote.fields["0-3"]["outbound_source"] = dict(base, **change)
            with self.assertRaisesRegex(HubSpotError, "outbound_source"):
                self.provider.ensure_properties(KEY, PORTAL)
            self.assertTrue(all(method == "GET" for method, _ in self.remote.requests))

    def test_race_is_rechecked_by_exact_name_before_acceptance(self):
        for status in (400, 409):
            self.remote.fields = {"0-2": {}, "0-3": {}}
            def race(method, path, data):
                if method == "POST" and path.endswith("0-2") and data["name"] == "outbound_play":
                    self.remote.fields["0-2"]["outbound_play"] = data.copy()
                    return status, {}
            self.remote.intercept = race
            self.assertEqual(self.provider.ensure_properties(KEY, PORTAL), {"created": 11, "existing": 1})
            self.assertIn(("GET", PROPERTIES + "0-2/outbound_play"), self.remote.requests)
        self.remote.fields = {"0-2": {}, "0-3": {}}
        self.remote.intercept = lambda method, path, data: ((409, {}) if method == "POST" else None)
        with self.assertRaises(HubSpotError):
            self.provider.ensure_properties(KEY, PORTAL)

    def test_missing_property_after_rejected_create_reports_original_error(self):
        for status, message in ((400, "rejected"), (409, "conflict")):
            with self.subTest(status=status):
                self.remote.requests.clear()
                self.remote.intercept = lambda method, path, data: (
                    (status, {"message": KEY}) if method == "POST" else None)
                with self.assertRaises(HubSpotError) as error:
                    self.provider.ensure_properties(KEY, PORTAL)
                detail = str(error.exception)
                self.assertIn(message, detail)
                self.assertIn("company property outbound_source", detail)
                self.assertNotIn(KEY, detail)
                self.assertEqual(self.remote.requests[-2:], [
                    ("POST", PROPERTIES + "0-2"), ("GET", PROPERTIES + "0-2/outbound_source")])

    def test_failed_race_check_reports_its_own_retryable_error(self):
        def unavailable(method, path, data):
            if method == "POST":
                return 409, {}
            if path == PROPERTIES + "0-2/outbound_source":
                return 503, {}
        self.remote.intercept = unavailable
        with self.assertRaisesRegex(HubSpotError, "temporarily unavailable"):
            self.provider.ensure_properties(KEY, PORTAL)

    def test_interrupted_creation_resumes_without_duplicate_writes(self):
        def interrupt(method, path, data):
            if method == "POST" and len(self.remote.fields["0-2"]) == 2:
                return 503, {}
        self.remote.intercept = interrupt
        with self.assertRaises(HubSpotError):
            self.provider.ensure_properties(KEY, PORTAL)
        self.remote.intercept = lambda *args: None
        self.assertEqual(self.provider.ensure_properties(KEY, PORTAL), {"created": 10, "existing": 2})
