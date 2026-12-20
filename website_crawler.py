"""Outbound HTTP website crawler adapter for R4-03."""

from __future__ import annotations

import html as html_lib
import ipaddress
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.parse import urljoin, urlsplit

from crm_core.website_crawl import (
    CrawlPage,
    crawl_config,
    extract_website_evidence,
    select_candidate_subpages,
)
from organization_identity import is_platform_domain, matches_domain, organization_host, root_domain, text_value, web_url


DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_CONCURRENCY = 4
USER_AGENT = "Mozilla/5.0 (compatible; NunifyCRMCrawler/1.0)"
_HTML_MIME_TYPES = frozenset({"text/html", "application/xhtml+xml"})


class FetchBlocked(ValueError):
    def __init__(self, code: str, message: str, *, retryable: bool = False, external_url: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.external_url = external_url


@dataclass(frozen=True)
class FetchResult:
    url: str
    final_url: str
    status: int
    html: str = ""
    error_code: str = ""
    error: str = ""
    retryable: bool = False
    redirect_external_url: str = ""


def normalize_website_target(website_url: str, *, allow_private_hosts: bool = False) -> str:
    raw = text_value(website_url)
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"https://{raw}"
    parsed = web_url(candidate)
    if parsed is None:
        return ""
    raw_host = (parsed.hostname or "").strip().lower().rstrip(".")
    host = organization_host(raw_host, strip_www=False)
    if not host or not root_domain(host):
        if allow_private_hosts and raw_host in {"127.0.0.1", "localhost", "::1"}:
            host = raw_host
        else:
            return ""
    path = parsed.path or "/"
    port = f":{parsed.port}" if parsed.port and not (
        (parsed.scheme == "http" and parsed.port == 80) or (parsed.scheme == "https" and parsed.port == 443)
    ) else ""
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{parsed.scheme.lower()}://{host}{port}{path}{query}"


def _is_unsafe_ip(ip_obj) -> bool:
    return bool(
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _validate_target_url(url: str, *, allow_private_hosts: bool) -> tuple[str, str]:
    parsed = web_url(url)
    if parsed is None:
        raise FetchBlocked("invalid_url", "The website URL is invalid.")
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise FetchBlocked("invalid_url", "The website URL has no hostname.")

    if not allow_private_hosts:
        if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".local"):
            raise FetchBlocked("unsafe_url", "Internal or local hostnames are blocked.")
        try:
            literal_ip = ipaddress.ip_address(hostname)
        except ValueError:
            literal_ip = None
        if literal_ip is not None:
            raise FetchBlocked("unsafe_url", "Direct IP addresses are not allowed for website crawls.")

        host = organization_host(hostname, strip_www=False)
        if not host or not root_domain(host):
            raise FetchBlocked("invalid_url", "The website domain is invalid.")
        if is_platform_domain(host):
            raise FetchBlocked("unsupported_domain", "Shared social or platform domains are not organization homepages.")

        try:
            infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
        except OSError as exc:
            raise FetchBlocked("dns_error", f"Could not resolve {hostname}.", retryable=True) from exc
        if not infos:
            raise FetchBlocked("dns_error", f"Could not resolve {hostname}.", retryable=True)
        for info in infos:
            addr_raw = info[4][0].split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(addr_raw)
            except ValueError:
                continue
            if _is_unsafe_ip(resolved_ip):
                raise FetchBlocked("unsafe_url", "Resolved network address is not publicly routable.")
        return url, root_domain(host)

    return url, root_domain(hostname) or hostname


def _same_domain(host: str, target_root: str, *, allow_private_hosts: bool) -> bool:
    if allow_private_hosts:
        return host == target_root or matches_domain(host, target_root)
    return root_domain(host) == target_root or matches_domain(host, target_root)


class _NoAutoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpWebsiteFetcher:
    """Safe bounded HTTP/HTTPS fetcher enforcing timeouts, size caps, HTML MIME, and same-domain redirects."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        allow_private_hosts: bool = False,
        ssl_context: ssl.SSLContext | None = None,
    ):
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.max_redirects = max_redirects
        self.allow_private_hosts = allow_private_hosts
        self.ssl_context = ssl_context
        handlers = [_NoAutoRedirectHandler()]
        if ssl_context is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
        self._opener = urllib.request.build_opener(*handlers)

    def fetch(self, url: str, *, allowed_root: str = "") -> FetchResult:
        current = url
        redirects = 0
        try:
            current, root = _validate_target_url(current, allow_private_hosts=self.allow_private_hosts)
            effective_root = allowed_root or root
        except FetchBlocked as blocked:
            return FetchResult(
                url=url, final_url=url, status=0,
                error_code=blocked.code, error=blocked.message, retryable=blocked.retryable,
            )

        while True:
            req = urllib.request.Request(
                current,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
                },
            )
            try:
                response = self._opener.open(req, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                code = int(getattr(exc, "code", 0) or 0)
                if code in {301, 302, 303, 307, 308}:
                    location = exc.headers.get("Location", "") if exc.headers else ""
                    exc.close()
                    if not location or redirects >= self.max_redirects:
                        return FetchResult(
                            url=url, final_url=current, status=code,
                            error_code="redirect_limit", error="Too many redirects or missing Location.", retryable=False,
                        )
                    dest = urljoin(current, location.strip())
                    parsed_dest = web_url(dest)
                    if parsed_dest is None or not parsed_dest.hostname:
                        return FetchResult(
                            url=url, final_url=dest, status=code,
                            error_code="invalid_redirect", error="Redirect destination is invalid.", retryable=False,
                        )
                    dest_host = (parsed_dest.hostname or "").strip().lower().rstrip(".")
                    if not _same_domain(dest_host, effective_root, allow_private_hosts=self.allow_private_hosts):
                        return FetchResult(
                            url=url, final_url=dest, status=code,
                            error_code="external_redirect",
                            error=f"Redirected outside account domain to {dest_host}.",
                            retryable=False,
                            redirect_external_url=dest,
                        )
                    try:
                        dest, _ = _validate_target_url(dest, allow_private_hosts=self.allow_private_hosts)
                    except FetchBlocked as blocked:
                        return FetchResult(
                            url=url, final_url=dest, status=code,
                            error_code=blocked.code, error=blocked.message, retryable=blocked.retryable,
                        )
                    current = dest
                    redirects += 1
                    continue

                exc.close()
                retryable = code in {408, 425, 429} or code >= 500
                return FetchResult(
                    url=url, final_url=current, status=code,
                    error_code=f"http_{code}", error=f"HTTP error {code}.", retryable=retryable,
                )
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError, HTTPException, ssl.SSLError, ValueError) as exc:
                reason = getattr(exc, "reason", exc)
                return FetchResult(
                    url=url, final_url=current, status=0,
                    error_code="network_error",
                    error=f"Request failed ({type(reason).__name__}).",
                    retryable=True,
                )

            try:
                status = int(getattr(response, "status", 200) or 200)
                if status != 200:
                    return FetchResult(
                        url=url, final_url=current, status=status,
                        error_code=f"http_{status}", error=f"Unexpected HTTP status {status}.",
                        retryable=status >= 500,
                    )
                content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if content_type and content_type not in _HTML_MIME_TYPES:
                    return FetchResult(
                        url=url, final_url=current, status=status,
                        error_code="non_html", error=f"Skipped non-HTML response ({content_type}).", retryable=False,
                    )
                content_len = response.headers.get("Content-Length")
                if content_len and content_len.strip().isdigit() and int(content_len.strip()) > self.max_bytes:
                    return FetchResult(
                        url=url, final_url=current, status=status,
                        error_code="oversized", error="Response exceeded size limit.", retryable=False,
                    )
                raw = response.read(self.max_bytes + 1)
                if len(raw) > self.max_bytes:
                    return FetchResult(
                        url=url, final_url=current, status=status,
                        error_code="oversized", error="Response exceeded size limit.", retryable=False,
                    )
                if not content_type and b"<html" not in raw[:512].lower() and b"<!doctype" not in raw[:512].lower():
                    return FetchResult(
                        url=url, final_url=current, status=status,
                        error_code="non_html", error="Response did not look like HTML.", retryable=False,
                    )
                charset = response.headers.get_content_charset() or "utf-8"
                try:
                    html = raw.decode(charset, errors="replace")
                except LookupError:
                    html = raw.decode("utf-8", errors="replace")
                return FetchResult(url=url, final_url=current, status=status, html=html)
            finally:
                response.close()


def _call_fetcher(fetcher, url: str, *, allowed_root: str) -> FetchResult:
    try:
        return fetcher.fetch(url, allowed_root=allowed_root)
    except TypeError:
        return fetcher.fetch(url)


def crawl_account_website(
    website_url: str,
    *,
    fetcher=None,
    observed_at: datetime | None = None,
    config=None,
    allow_private_hosts: bool = False,
) -> dict:
    """Crawl one account's homepage plus up to 5 relevant subpages, returning structured outcome & signals."""
    cfg = crawl_config(config)
    now_dt = observed_at or datetime.now(timezone.utc)
    normalized = normalize_website_target(website_url, allow_private_hosts=allow_private_hosts)
    if not normalized:
        return {
            "status": "failed",
            "retryable": False,
            "error_code": "invalid_url",
            "error": "No valid website URL.",
            "website_url": website_url,
            "pages_fetched": 0,
            "subpage_errors": [],
            "signals": [],
            "event": None,
            "summary": {},
        }

    if fetcher is None:
        fetcher = HttpWebsiteFetcher(allow_private_hosts=allow_private_hosts)

    parsed_start = urlsplit(normalized)
    start_host = (parsed_start.hostname or "").lower()
    allowed_root = root_domain(start_host) or (start_host if allow_private_hosts else "")

    home_res = _call_fetcher(fetcher, normalized, allowed_root=allowed_root)
    if home_res.error_code == "network_error" and normalized.startswith("https://") and not allow_private_hosts:
        fallback_http = "http://" + normalized.removeprefix("https://")
        retry_http = _call_fetcher(fetcher, fallback_http, allowed_root=allowed_root)
        if not retry_http.error_code:
            home_res = retry_http

    if home_res.error_code or not home_res.html:
        return {
            "status": "failed",
            "retryable": bool(home_res.retryable),
            "error_code": home_res.error_code or "empty_html",
            "error": home_res.error or "Homepage did not return readable HTML.",
            "website_url": home_res.final_url or normalized,
            "pages_fetched": 0,
            "subpage_errors": [],
            "signals": [],
            "event": None,
            "summary": {},
        }

    effective_home_url = home_res.final_url or normalized
    pages: list[CrawlPage] = [CrawlPage(url=normalized, final_url=effective_home_url, html=home_res.html)]
    candidate_urls = select_candidate_subpages(
        home_res.html, effective_home_url, config=cfg, limit=cfg["max_subpages"], allow_local=allow_private_hosts,
    )

    subpage_errors: list[dict] = []
    retryable_subpage_failure = False
    for sub_url in candidate_urls:
        sub_res = _call_fetcher(fetcher, sub_url, allowed_root=allowed_root)
        if sub_res.redirect_external_url:
            # Record registration/external redirect destination safely without crawling external hosts (§3).
            escaped_url = html_lib.escape(sub_res.redirect_external_url, quote=True)
            is_reg_path = any(term in sub_url.lower() for term in ("register", "registration", "ticket", "rsvp"))
            anchor_text = "Register" if is_reg_path else ""
            synthetic = f"<html><body><a href='{escaped_url}'>{anchor_text}</a></body></html>"
            pages.append(CrawlPage(url=sub_url, final_url=sub_url, html=synthetic))
            continue
        if sub_res.error_code:
            subpage_errors.append({
                "url": sub_url,
                "error_code": sub_res.error_code,
                "error": sub_res.error,
                "retryable": sub_res.retryable,
            })
            if sub_res.retryable:
                retryable_subpage_failure = True
            continue
        if sub_res.html:
            pages.append(CrawlPage(url=sub_url, final_url=sub_res.final_url or sub_url, html=sub_res.html))

    try:
        extracted = extract_website_evidence(
            pages, website_url=effective_home_url, observed_at=now_dt, config=cfg,
        )
    except Exception as exc:
        return {
            "status": "failed",
            "retryable": False,
            "error_code": "parse_error",
            "error": f"Could not extract website evidence ({type(exc).__name__}).",
            "website_url": effective_home_url,
            "pages_fetched": len(pages),
            "subpage_errors": subpage_errors,
            "signals": [],
            "event": None,
            "summary": {},
        }

    status = "partial" if subpage_errors else "ok"
    summary_error = "; ".join(f"{item['url']}: {item['error']}" for item in subpage_errors[:3])
    return {
        "status": status,
        "retryable": retryable_subpage_failure,
        "error_code": "partial_subpages" if subpage_errors else "",
        "error": summary_error,
        "website_url": effective_home_url,
        "pages_fetched": len(pages),
        "subpage_errors": subpage_errors,
        "signals": extracted["signals"],
        "event": extracted["event"],
        "summary": extracted["summary"],
    }


def crawl_batch_targets(
    targets: list[dict],
    *,
    fetcher=None,
    observed_at: datetime | None = None,
    config=None,
    max_workers: int = DEFAULT_CONCURRENCY,
    allow_private_hosts: bool = False,
    stop_event: threading.Event | None = None,
) -> list[dict]:
    """Crawl a small target batch concurrently outside DB locks, returning ordered per-account results."""
    if not targets:
        return []
    now_dt = observed_at or datetime.now(timezone.utc)
    worker_count = max(1, min(int(max_workers or 1), len(targets)))
    use_fetcher = fetcher if fetcher is not None else HttpWebsiteFetcher(allow_private_hosts=allow_private_hosts)

    if worker_count == 1:
        outcomes = []
        for item in targets:
            if stop_event is not None and stop_event.is_set():
                break
            outcomes.append({
                "account_id": item["account_id"],
                **crawl_account_website(
                    item["website_url"],
                    fetcher=use_fetcher,
                    observed_at=now_dt,
                    config=config,
                    allow_private_hosts=allow_private_hosts,
                ),
            })
        return outcomes

    def _run_item(item: dict) -> dict | None:
        if stop_event is not None and stop_event.is_set():
            return None
        return crawl_account_website(
            item["website_url"],
            fetcher=use_fetcher,
            observed_at=now_dt,
            config=config,
            allow_private_hosts=allow_private_hosts,
        )

    results_by_id: dict[int, dict] = {}
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = {
            pool.submit(_run_item, item): item["account_id"]
            for item in targets
        }
        for future in as_completed(futures):
            account_id = futures[future]
            try:
                outcome = future.result()
            except Exception as exc:
                outcome = {
                    "status": "failed",
                    "retryable": False,
                    "error_code": "unexpected_error",
                    "error": f"Crawl failed ({type(exc).__name__}).",
                    "website_url": "",
                    "pages_fetched": 0,
                    "subpage_errors": [],
                    "signals": [],
                    "event": None,
                    "summary": {},
                }
            if outcome is not None:
                results_by_id[account_id] = {"account_id": account_id, **outcome}

    return [results_by_id[item["account_id"]] for item in targets if item["account_id"] in results_by_id]
