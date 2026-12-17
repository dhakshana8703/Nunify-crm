import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from website_crawler import (
    HttpWebsiteFetcher,
    crawl_account_website,
    crawl_batch_targets,
    normalize_website_target,
)


TODAY = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


class _StubServer(ThreadingHTTPServer):
    allow_reuse_address = True


def _start_stub_server(routes, *, stats=None):
    stats = stats if stats is not None else {"active": 0, "max_active": 0, "paths": []}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            with lock:
                stats["paths"].append(self.path)
                stats["active"] += 1
                stats["max_active"] = max(stats["max_active"], stats["active"])
            try:
                entry = routes.get(self.path)
                if entry is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<html><body>Not found</body></html>")
                    return
                if callable(entry):
                    entry(self)
                    return
                delay = entry.get("delay", 0)
                if delay:
                    time.sleep(delay)
                status = entry.get("status", 200)
                self.send_response(status)
                for k, v in (entry.get("headers") or {}).items():
                    self.send_header(k, v)
                if "Content-Type" not in (entry.get("headers") or {}) and "body" in entry:
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                body = entry.get("body", b"")
                if isinstance(body, str):
                    body = body.encode("utf-8")
                if body:
                    self.wfile.write(body)
            finally:
                with lock:
                    stats["active"] -= 1

    server = _StubServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, stats


class WebsiteCrawlerAdapterTests(unittest.TestCase):
    def test_private_unsafe_and_platform_urls_blocked_by_default(self):
        for bad in (
            "",
            "not a url",
            "ftp://example.org",
            "http://user:pass@example.org",
            "http://127.0.0.1:8080/home",
            "http://localhost:5000",
            "http://169.254.169.254/latest/meta-data/",
            "https://facebook.com/myassoc",
        ):
            with self.subTest(url=bad):
                result = crawl_account_website(bad, observed_at=TODAY)
                self.assertEqual(result["status"], "failed")
                self.assertFalse(result["retryable"])

    def test_real_http_homepage_plus_max_five_subpages_and_registration_redirect(self):
        routes = {
            "/": {
                "body": """
                    <html><body>
                      <nav>
                        <a href="/conference">Conference</a>
                        <a href="/annual-meeting">Annual Meeting</a>
                        <a href="/expo">Expo</a>
                        <a href="/summit">Summit</a>
                        <a href="/events">Events</a>
                        <a href="/register">Register</a>
                        <a href="/convention">Extra 6th</a>
                      </nav>
                      <a href="/docs/brochure.pdf">Exhibitor Prospectus</a>
                      <a href="https://external-noncrawl.example.org/conference">External</a>
                      <p>Representing over 14,500 members nationwide.</p>
                    </body></html>
                """
            },
            "/conference": {
                "body": """
                    <html><body>
                      <h1>2027 National Leaders Conference</h1>
                      <p>Dates: April 6-8, 2027</p>
                      <p>Location: Nashville, TN</p>
                    </body></html>
                """
            },
            "/annual-meeting": {"body": "<html><body><p>Annual meeting track info.</p></body></html>"},
            "/expo": {"body": "<html><body><p>Expo floor map.</p></body></html>"},
            "/summit": {"body": "<html><body><p>Summit speakers.</p></body></html>"},
            "/events": {"body": "<html><body><p>Event schedule.</p></body></html>"},
            "/register": {
                "status": 302,
                "headers": {"Location": "https://web.cvent.com/event/demo-2027"},
            },
            "/convention": {"body": "<html><body><h1>Should not crawl 7th page</h1></body></html>"},
            "/docs/brochure.pdf": {"headers": {"Content-Type": "application/pdf"}, "body": b"%PDF-1.4"},
        }
        server, stats = _start_stub_server(routes)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        base_url = f"http://127.0.0.1:{server.server_port}/"
        result = crawl_account_website(base_url, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["summary"]["runs_conference"], "yes")
        self.assertEqual(result["summary"]["next_event_date"], "2027-04-06")
        self.assertEqual(result["summary"]["event_location"], "Nashville, TN")
        self.assertEqual(result["summary"]["members"], 14500)
        self.assertEqual(result["summary"]["exhibitor_sponsor"], "yes")
        self.assertEqual(result["summary"]["platform"], "cvent")
        self.assertEqual(result["summary"]["platform_confidence"], "high")
        # Homepage + at most 5 subpages = <= 6 HTTP paths requested; 6th/PDF not fetched.
        self.assertEqual(len(stats["paths"]), 6)
        self.assertNotIn("/convention", stats["paths"])
        self.assertNotIn("/docs/brochure.pdf", stats["paths"])

    def test_homepage_only_200_with_no_matching_subpages_succeeds(self):
        server, stats = _start_stub_server({
            "/": {"body": "<html><head><title>Plain Assoc</title></head><body><a href='/about'>About</a></body></html>"},
            "/about": {"body": "<html><body>About us</body></html>"},
        })
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base_url = f"http://127.0.0.1:{server.server_port}/"
        result = crawl_account_website(base_url, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["pages_fetched"], 1)
        self.assertEqual(result["signals"], [])
        self.assertIsNone(result["event"])
        self.assertEqual(stats["paths"], ["/"])

    def test_homepage_external_redirect_fails_without_fetching_external_host(self):
        server, stats = _start_stub_server({
            "/": {"status": 302, "headers": {"Location": "https://unrelated-domain.example/home"}},
        })
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base_url = f"http://127.0.0.1:{server.server_port}/"
        result = crawl_account_website(base_url, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_code"], "external_redirect")
        self.assertFalse(result["retryable"])

    def test_http_errors_non_html_oversized_and_timeouts(self):
        routes = {
            "/slow": {"delay": 0.3, "body": "<html><body>Slow</body></html>"},
            "/err503": {"status": 503, "body": "Unavailable"},
            "/err404": {"status": 404, "body": "Missing"},
            "/pdf": {"headers": {"Content-Type": "application/pdf"}, "body": b"%PDF-1.7"},
            "/huge": {"body": "<html><body>" + ("x" * 2048) + "</body></html>"},
        }
        server, _ = _start_stub_server(routes)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        fetcher = HttpWebsiteFetcher(timeout=0.08, max_bytes=512, allow_private_hosts=True)
        base = f"http://127.0.0.1:{server.server_port}"

        slow = crawl_account_website(f"{base}/slow", fetcher=fetcher, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(slow["status"], "failed")
        self.assertEqual(slow["error_code"], "network_error")
        self.assertTrue(slow["retryable"])

        err503 = crawl_account_website(f"{base}/err503", fetcher=fetcher, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(err503["status"], "failed")
        self.assertTrue(err503["retryable"])

        err404 = crawl_account_website(f"{base}/err404", fetcher=fetcher, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(err404["status"], "failed")
        self.assertFalse(err404["retryable"])

        non_html = crawl_account_website(f"{base}/pdf", fetcher=fetcher, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(non_html["status"], "failed")
        self.assertEqual(non_html["error_code"], "non_html")
        self.assertFalse(non_html["retryable"])

        huge = crawl_account_website(f"{base}/huge", fetcher=fetcher, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(huge["status"], "failed")
        self.assertEqual(huge["error_code"], "oversized")
        self.assertFalse(huge["retryable"])

    def test_partial_subpage_failure_keeps_extracted_evidence_and_flags_partial(self):
        routes = {
            "/": {
                "body": """
                    <html><body>
                      <a href="/conference">Annual Conference</a>
                      <a href="/summit">Fall Summit</a>
                    </body></html>
                """
            },
            "/conference": {
                "body": """
                    <html><body>
                      <h1>2027 Builders Annual Conference</h1>
                      <p>May 19-21, 2027 · Austin, TX</p>
                    </body></html>
                """
            },
            "/summit": {"status": 503, "body": "Temporary error"},
        }
        server, _ = _start_stub_server(routes)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        base = f"http://127.0.0.1:{server.server_port}/"
        result = crawl_account_website(base, observed_at=TODAY, allow_private_hosts=True)
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["retryable"])
        self.assertEqual(result["pages_fetched"], 2)
        self.assertEqual(len(result["subpage_errors"]), 1)
        self.assertEqual(result["summary"]["runs_conference"], "yes")
        self.assertEqual(result["summary"]["next_event_date"], "2027-05-19")
        self.assertEqual(result["summary"]["event_location"], "Austin, TX")

    def test_batch_concurrency_limit_and_ordered_isolation(self):
        routes = {
            f"/site-{i}": {"delay": 0.05, "body": f"<html><body><h1>{i} Annual Expo 2027</h1></body></html>"}
            for i in range(6)
        }
        server, stats = _start_stub_server(routes)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        base = f"http://127.0.0.1:{server.server_port}"
        targets = [{"account_id": 100 + i, "website_url": f"{base}/site-{i}"} for i in range(6)]
        targets.append({"account_id": 999, "website_url": ""})

        results = crawl_batch_targets(targets, observed_at=TODAY, max_workers=2, allow_private_hosts=True)
        self.assertEqual([r["account_id"] for r in results], [100, 101, 102, 103, 104, 105, 999])
        self.assertLessEqual(stats["max_active"], 2)
        self.assertTrue(all(r["status"] == "ok" for r in results[:6]))
        self.assertEqual(results[-1]["status"], "failed")

    def test_normalize_website_target(self):
        self.assertEqual(normalize_website_target("medassoc.org"), "https://medassoc.org/")
        self.assertEqual(normalize_website_target("http://WWW.Assoc.Org/events?x=1"), "http://www.assoc.org/events?x=1")
        self.assertEqual(normalize_website_target("http://127.0.0.1:8000"), "")
        self.assertEqual(normalize_website_target("http://127.0.0.1:8000", allow_private_hosts=True),
                         "http://127.0.0.1:8000/")


if __name__ == "__main__":
    unittest.main()
