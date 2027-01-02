"""Pure deterministic R4-03 website qualification extraction and eligibility rules."""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from organization_identity import matches_domain, organization_host, root_domain, text_value, web_url


FRESHNESS_DAYS = 90
MAX_SUBPAGES = 5

DEFAULT_CRAWL_CONFIG = {
    "freshness_days": FRESHNESS_DAYS,
    "max_subpages": MAX_SUBPAGES,
    "subpage_terms": {
        "primary": (
            "annual conference", "annual meeting", "conference", "convention",
            "expo", "summit", "symposium", "congress", "forum",
            "register", "registration",
        ),
        "secondary": ("events", "event", "exhibit", "exhibitor", "sponsor", "sponsorship"),
    },
    "conference_terms": (
        "annual conference",
        "annual meeting",
        "convention",
        "summit",
        "expo",
        "congress",
        "symposium",
        "forum",
        "conference",
    ),
    "conference_negative_contexts": (
        "press conference",
        "news conference",
        "video conference",
        "teleconference",
        "conference call",
        "conference room",
        "conference rooms",
        "conference center rental",
    ),
    "explicit_negative_conference_phrases": (
        "no annual conference",
        "does not hold an annual conference",
        "does not host an annual conference",
        "do not hold an annual conference",
        "do not host an annual conference",
        "does not run a conference",
        "do not run a conference",
        "no longer holds an annual conference",
        "no upcoming conference",
    ),
    "platform_domains": {
        "cvent.com": "Cvent",
        "cventevents.com": "Cvent",
        "cvent-production.com": "Cvent",
        "swoogo.com": "Swoogo",
        "eventbrite.com": "Eventbrite",
        "eventbrite.co.uk": "Eventbrite",
        "eventbrite.ca": "Eventbrite",
        "a2zinc.net": "A2Z",
        "a2zshow.com": "A2Z",
        "mapyourshow.com": "MapYourShow",
        "momentus.com": "Momentus",
        "momentustech.com": "Momentus",
        "ungerboeck.com": "Momentus",
        "eventsair.com": "EventsAir",
        "eventsair.net": "EventsAir",
        "bizzabo.com": "Bizzabo",
        "hopin.com": "Hopin",
        "hopin.to": "Hopin",
        "events.ringcentral.com": "Hopin",
        "whova.com": "Whova",
        "accelevents.com": "Accelevents",
        "memberclicks.net": "MemberClicks",
        "memberclicks.com": "MemberClicks",
        "yourmembership.com": "YourMembership",
        "personifycorp.com": "Personify",
        "personifycloud.com": "Personify",
        "fonteva.com": "Fonteva",
        "fonteva.io": "Fonteva",
        "impexium.com": "Impexium",
        "nimbleams.com": "Nimble AMS",
        "nimbleuser.com": "Nimble AMS",
        "eshow2000.com": "eShow",
        "goeshow.com": "eShow",
        "eventscribe.com": "Eventscribe",
        "eventscribe.net": "Eventscribe",
    },
    "platform_keywords": {
        "cvent": "Cvent",
        "swoogo": "Swoogo",
        "eventbrite": "Eventbrite",
        "a2zinc": "A2Z",
        "mapyourshow": "MapYourShow",
        "map your show": "MapYourShow",
        "momentus": "Momentus",
        "eventsair": "EventsAir",
        "bizzabo": "Bizzabo",
        "ringcentral events": "Hopin",
        "hopin": "Hopin",
        "whova": "Whova",
        "accelevents": "Accelevents",
        "memberclicks": "MemberClicks",
        "yourmembership": "YourMembership",
        "personify": "Personify",
        "fonteva": "Fonteva",
        "impexium": "Impexium",
        "nimble ams": "Nimble AMS",
        "eshow": "eShow",
        "eventscribe": "Eventscribe",
    },
    "non_platform_external_domains": (
        "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
        "youtube.com", "youtu.be", "vimeo.com", "tiktok.com",
        "zoom.us", "teams.microsoft.com", "meet.google.com", "webex.com", "gotowebinar.com",
        "google.com", "docs.google.com", "drive.google.com", "forms.gle", "dropbox.com",
        "adobe.com", "apple.com", "play.google.com",
    ),
    "registration_link_terms": (
        "register", "registration", "tickets", "ticket", "attendee portal",
        "exhibitor portal", "book a booth", "reserve booth", "rsvp",
    ),
    "exhibitor_sponsor_terms": (
        "exhibitor", "exhibit", "exhibitors", "exhibiting", "exhibition",
        "sponsor", "sponsors", "sponsorship", "sponsoring",
        "prospectus", "booth",
    ),
    "member_nouns": (
        "member companies", "member organizations", "member firms", "member institutions",
        "members", "member", "membership", "professionals", "practitioners", "companies",
        "organizations", "firms", "institutions",
    ),
}

_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MONTH_PATTERN = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE_CROSS_MONTH = re.compile(
    rf"\b(?P<m1>{_MONTH_PATTERN})\.?\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s*(?:-|–|—|\bto\b)\s*"
    rf"(?P<m2>{_MONTH_PATTERN})\.?\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?\s*,?\s*(?P<year>\d{{4}})\b",
    re.IGNORECASE,
)
_DATE_MONTH_FIRST = re.compile(
    rf"\b(?P<month>{_MONTH_PATTERN})\.?\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?"
    rf"(?:\s*(?:-|–|—|\bto\b)\s*(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?)?\s*,?\s*(?P<year>\d{{4}})\b",
    re.IGNORECASE,
)
_DATE_DAY_FIRST = re.compile(
    rf"\b(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?(?:\s*(?:-|–|—|\bto\b)\s*(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?)?\s+"
    rf"(?P<month>{_MONTH_PATTERN})\.?\s*,?\s*(?P<year>\d{{4}})\b",
    re.IGNORECASE,
)
_DATE_ISO_RANGE = re.compile(
    r"\b(?P<y1>\d{4})-(?P<m1>\d{2})-(?P<d1>\d{2})"
    r"(?:\s*(?:-|–|—|\bto\b)\s*(?P<y2>\d{4})-(?P<m2>\d{2})-(?P<d2>\d{2}))?\b",
    re.IGNORECASE,
)
_DATE_NOISE_PREFIX = re.compile(
    r"(?:published|posted|updated|last updated|modified|copyright|©|archived)\s*[:\-]?\s*$",
    re.IGNORECASE,
)

_NON_HTML_SUFFIXES = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".ppt", ".pptx",
    ".zip", ".gz", ".tar", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp",
    ".ico", ".css", ".js", ".json", ".xml", ".rss", ".ics", ".mp3", ".mp4",
})
_GENERIC_EVENT_HEADINGS = frozenset({
    "home", "events", "upcoming events", "event", "conference", "conferences",
    "annual conference", "annual meeting", "convention", "summit", "expo",
    "register", "register now", "registration", "learn more", "read more",
    "exhibitors", "sponsors", "sponsorship", "menu", "navigation",
})
_HQ_NOISE = re.compile(
    r"\b(headquarters|national\s+office|mailing\s+address|corporate\s+office|p\.?\s*o\.?\s*box|copyright|©)\b",
    re.IGNORECASE,
)
_EXPLICIT_LOCATION = re.compile(
    r"\b(?:venue|location|where)\s*[:\-]\s*([^\r\n|;]{3,110})",
    re.IGNORECASE,
)
_US_CA_REGIONS = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT",
    "VA", "WA", "WV", "WI", "WY", "DC",
    "AB", "BC", "MB", "NB", "NL", "NT", "NS", "NU", "ON", "PE", "QC", "SK", "YT",
})
_FULL_LOCATION_SUFFIXES = frozenset({
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
    "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
    "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan",
    "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire",
    "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota",
    "tennessee", "texas", "utah", "vermont", "virginia", "washington", "west virginia",
    "wisconsin", "wyoming", "district of columbia",
    "canada", "united kingdom", "uk", "england", "scotland", "ireland", "germany",
    "france", "spain", "italy", "netherlands", "australia", "singapore", "india", "uae",
    "usa", "us", "united states",
})
_CITY_STATE_RE = re.compile(
    r"\b(?P<city>[A-Z][a-zA-Z.'-]+(?:\s+[A-Z][a-zA-Z.'-]+){0,2})\s*,\s*"
    r"(?P<region>[A-Z]{2}|[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\b"
    r"(?:\s*,\s*(?P<country>USA|US|United States|Canada|UK|United Kingdom))?"
)
_LOWER_BOUND_PREFIX = re.compile(
    r"\b(?:over|more\s+than|at\s+least|upwards?\s+of)\s*$", re.IGNORECASE,
)
_APPROX_PREFIX = re.compile(
    r"\b(?:approx(?:imately)?|about|nearly|around|roughly|close\s+to)\s*$", re.IGNORECASE,
)
_NEGATIVE_NUMBER_PREFIX = re.compile(
    r"(?:[$£€]\s*|\b(?:copyright|©|since|year|in|for|from|page|pages|pp\.?|board|committee|"
    r"staff|faculty|founding|team|council|panel|attendees?|attending|attended|attendance|"
    r"delegates?|speakers?|visitors?|exhibitors?|sponsors?|sessions?)\s+)$",
    re.IGNORECASE,
)
_NEGATIVE_MEMBER_ADJ = frozenset({
    "board", "committee", "council", "staff", "faculty", "founding", "team", "panel", "jury",
})
_ATTENDANCE_WORDS = re.compile(
    r"\b(?:attend(?:ed|ing|ees?|ance)?|delegates?|speakers?|visitors?|sessions?|registrants?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CrawlPage:
    url: str
    html: str
    final_url: str = ""


@dataclass(frozen=True)
class LinkInfo:
    href: str
    text: str
    in_nav: bool
    in_footer: bool
    tag: str = "a"


@dataclass(frozen=True)
class TextBlock:
    tag: str
    text: str
    in_nav: bool
    in_footer: bool
    heading: str = ""


@dataclass
class ParsedPage:
    url: str
    title: str = ""
    blocks: list[TextBlock] = field(default_factory=list)
    links: list[LinkInfo] = field(default_factory=list)
    resource_urls: list[str] = field(default_factory=list)


class _StructuredHTMLParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.title_parts: list[str] = []
        self.blocks: list[TextBlock] = []
        self.links: list[LinkInfo] = []
        self.resource_urls: list[str] = []
        self._ignore_depth = 0
        self._nav_depth = 0
        self._footer_depth = 0
        self._in_title = False
        self._current_heading = ""
        self._block_stack: list[tuple[str, list[str], bool, bool, str]] = []
        self._link_stack: list[tuple[str, list[str], bool, bool]] = []

    def _close_block(self):
        btag, parts, in_nav, in_footer, heading = self._block_stack.pop()
        text = _clean_space(" ".join(parts))
        if text:
            self.blocks.append(TextBlock(tag=btag, text=text, in_nav=in_nav, in_footer=in_footer, heading=heading))
            if btag in {"h1", "h2", "h3", "h4"}:
                self._current_heading = text

    def close(self):
        super().close()
        while self._link_stack:
            href, parts, in_nav, in_footer = self._link_stack.pop()
            text = _clean_space(" ".join(parts))
            if href:
                self.links.append(LinkInfo(href=href, text=text, in_nav=in_nav, in_footer=in_footer, tag="a"))
        while self._block_stack:
            self._close_block()

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = {k.lower(): (v or "").strip() for k, v in attrs if k}
        if tag in {"script", "style", "noscript", "svg", "template"}:
            self._ignore_depth += 1
            for attr in ("src", "data-src"):
                raw = attr_map.get(attr, "")
                if raw:
                    self.resource_urls.append(urljoin(self.base_url, raw))
            return
        if self._ignore_depth:
            return
        if tag == "nav":
            self._nav_depth += 1
        elif tag == "footer":
            self._footer_depth += 1
        elif tag == "title":
            self._in_title = True

        for attr in ("src", "action"):
            raw = attr_map.get(attr, "")
            if raw and tag in {"iframe", "form", "link", "embed"}:
                resolved = urljoin(self.base_url, raw)
                self.resource_urls.append(resolved)
                if tag in {"iframe", "form"}:
                    self.links.append(LinkInfo(
                        href=resolved, text=attr_map.get("title") or attr_map.get("aria-label") or "",
                        in_nav=self._nav_depth > 0, in_footer=self._footer_depth > 0, tag=tag,
                    ))

        if tag in {"link", "meta"} and tag == "link":
            raw = attr_map.get("href", "")
            if raw:
                self.resource_urls.append(urljoin(self.base_url, raw))

        if tag == "a":
            raw_href = attr_map.get("href", "")
            resolved = urljoin(self.base_url, raw_href) if raw_href else ""
            label_parts = [attr_map.get("aria-label") or attr_map.get("title") or ""]
            self._link_stack.append((resolved, [part for part in label_parts if part],
                                     self._nav_depth > 0, self._footer_depth > 0))

        if tag in {"h1", "h2", "h3", "h4"}:
            # Implicitly close any unclosed previous heading or leaf paragraph in malformed HTML.
            while self._block_stack and self._block_stack[-1][0] in {"h1", "h2", "h3", "h4", "p"}:
                self._close_block()
        elif tag == "p":
            while self._block_stack and self._block_stack[-1][0] in {"h1", "h2", "h3", "h4", "p"}:
                self._close_block()
        if tag in {"h1", "h2", "h3", "h4", "p", "li", "div", "section", "article", "span", "td", "th", "dd", "dt"}:
            self._block_stack.append((tag, [], self._nav_depth > 0, self._footer_depth > 0, self._current_heading))

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg", "template"}:
            if self._ignore_depth > 0:
                self._ignore_depth -= 1
            return
        if self._ignore_depth:
            return
        if tag == "nav" and self._nav_depth > 0:
            self._nav_depth -= 1
        elif tag == "footer" and self._footer_depth > 0:
            self._footer_depth -= 1
        elif tag == "title":
            self._in_title = False
        elif tag == "a" and self._link_stack:
            href, parts, in_nav, in_footer = self._link_stack.pop()
            text = _clean_space(" ".join(parts))
            if href:
                self.links.append(LinkInfo(href=href, text=text, in_nav=in_nav, in_footer=in_footer, tag="a"))

        if self._block_stack and self._block_stack[-1][0] == tag:
            self._close_block()

    def handle_data(self, data):
        if self._ignore_depth:
            return
        cleaned = _clean_space(data)
        if not cleaned:
            return
        if self._in_title:
            self.title_parts.append(cleaned)
        if self._link_stack:
            self._link_stack[-1][1].append(cleaned)
        if self._block_stack:
            in_nav = self._nav_depth > 0
            in_footer = self._footer_depth > 0
            # Keep nav/footer text from leaking up into outer non-nav/non-footer page containers.
            for index in range(len(self._block_stack) - 1, -1, -1):
                blk_tag, blk_parts, blk_nav, blk_footer, _ = self._block_stack[index]
                if blk_nav == in_nav and blk_footer == in_footer:
                    blk_parts.append(cleaned)
                if blk_tag in {"h1", "h2", "h3", "h4", "p", "li", "td", "th", "dd", "dt"}:
                    break


def crawl_config(overrides=None) -> dict:
    config = deepcopy(DEFAULT_CRAWL_CONFIG)
    if overrides:
        for key, value in overrides.items():
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key].update(value)
            else:
                config[key] = value
    return config


def merged_crawl_config(rules: dict | None = None) -> dict:
    """Merge Admin-editable qualification terms/domains onto the R4-03 default crawler rules."""
    config = deepcopy(DEFAULT_CRAWL_CONFIG)
    if not isinstance(rules, dict):
        return config
    extra_terms = [t.strip().lower() for t in (rules.get("conference_terms") or ()) if isinstance(t, str) and t.strip()]
    if extra_terms:
        combined = list(dict.fromkeys([*config["conference_terms"], *extra_terms]))
        config["conference_terms"] = tuple(combined)
    extra_domains = rules.get("platform_domains")
    if isinstance(extra_domains, dict):
        for dom, label in extra_domains.items():
            if isinstance(dom, str) and dom.strip() and isinstance(label, str) and label.strip():
                config["platform_domains"][dom.strip().lower()] = label.strip()
    return config


def _clean_space(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _parse_iso(value: str) -> datetime | None:
    text = text_value(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def is_crawl_fresh(last_crawled_at, observed_at, *, freshness_days: int = FRESHNESS_DAYS, force: bool = False) -> bool:
    """Return True when a successful crawl occurred strictly within the freshness window."""
    if force:
        return False
    last_dt = last_crawled_at if isinstance(last_crawled_at, datetime) else _parse_iso(last_crawled_at)
    if last_dt is None:
        return False
    now_dt = observed_at if isinstance(observed_at, datetime) else _parse_iso(observed_at)
    if now_dt is None:
        return False
    return (now_dt.astimezone(timezone.utc) - last_dt.astimezone(timezone.utc)) < timedelta(days=freshness_days)


def parse_crawl_html(html: str, page_url: str) -> ParsedPage:
    parser = _StructuredHTMLParser(page_url)
    parser.feed(html or "")
    parser.close()
    return ParsedPage(
        url=page_url,
        title=_clean_space(" ".join(parser.title_parts)),
        blocks=parser.blocks,
        links=parser.links,
        resource_urls=parser.resource_urls,
    )


def _canonical_crawl_url(url: str, *, allow_local: bool = False) -> tuple[str, str]:
    parsed = web_url(url)
    if parsed is None:
        return "", ""
    raw_host = (parsed.hostname or "").strip().lower().rstrip(".")
    host = organization_host(raw_host, strip_www=False)
    if not host:
        if allow_local and raw_host in {"127.0.0.1", "localhost", "::1"}:
            host = raw_host
        else:
            return "", ""
    path = parsed.path or "/"
    lower_path = path.lower()
    if any(lower_path.endswith(suffix) for suffix in _NON_HTML_SUFFIXES):
        return "", ""
    clean = f"{parsed.scheme.lower()}://{host}"
    if parsed.port and not ((parsed.scheme == "http" and parsed.port == 80) or (parsed.scheme == "https" and parsed.port == 443)):
        clean += f":{parsed.port}"
    clean += path
    if parsed.query:
        clean += f"?{parsed.query}"
    return clean, host


def _term_pattern(term: str) -> re.Pattern:
    parts = [re.escape(part) for part in term.strip().split() if part]
    body = r"[\s_-]+".join(parts)
    if body == "expo":
        body = r"expos?"
    elif body == "event":
        body = r"events?"
    elif body == "summit":
        body = r"summits?"
    elif body == "convention":
        body = r"conventions?"
    elif body == "conference":
        body = r"conferences?"
    return re.compile(rf"\b{body}\b", re.IGNORECASE)


def _term_hit(text: str, terms) -> str:
    cleaned = _clean_space(re.sub(r"[-_/]+", " ", text or ""))
    if not cleaned:
        return ""
    for term in terms:
        if _term_pattern(term).search(cleaned):
            return term
    return ""


def select_candidate_subpages(
    homepage_html: str,
    homepage_url: str,
    *,
    config=None,
    limit: int | None = None,
    allow_local: bool = False,
) -> list[str]:
    """Deterministically rank and select up to five relevant same-domain subpages."""
    cfg = crawl_config(config)
    max_subpages = cfg["max_subpages"] if limit is None else max(0, int(limit))
    if max_subpages == 0:
        return []
    home_canonical, home_host = _canonical_crawl_url(homepage_url, allow_local=allow_local)
    home_root = root_domain(home_host) or (home_host if allow_local else "")
    if not home_canonical or not home_root:
        return []

    parsed = parse_crawl_html(homepage_html, home_canonical)
    primary_terms = cfg["subpage_terms"]["primary"]
    secondary_terms = cfg["subpage_terms"]["secondary"]
    scored: dict[str, tuple[int, int]] = {}
    order = 0

    for link in parsed.links:
        if link.tag != "a":
            continue
        candidate_url, candidate_host = _canonical_crawl_url(link.href, allow_local=allow_local)
        if not candidate_url or candidate_url.rstrip("/") == home_canonical.rstrip("/"):
            continue
        cand_root = root_domain(candidate_host) or (candidate_host if allow_local else "")
        if cand_root != home_root and not matches_domain(candidate_host, home_root):
            continue
        path_text = urlsplit(candidate_url).path + " " + (urlsplit(candidate_url).query or "")
        url_primary = bool(_term_hit(path_text, primary_terms))
        text_primary = bool(_term_hit(link.text, primary_terms))
        url_secondary = bool(_term_hit(path_text, secondary_terms))
        text_secondary = bool(_term_hit(link.text, secondary_terms))
        if not (url_primary or text_primary or url_secondary or text_secondary):
            continue
        score = 0
        if text_primary:
            score += 4
        if url_primary:
            score += 3
        if text_secondary:
            score += 2
        if url_secondary:
            score += 1
        if link.in_nav:
            score += 2
        if link.in_footer:
            score -= 1
        existing = scored.get(candidate_url)
        if existing is None or score > existing[0]:
            scored[candidate_url] = (score, existing[1] if existing is not None else order)
            order += 1

    ranked = sorted(scored.items(), key=lambda item: (-item[1][0], item[1][1]))
    return [url for url, _ in ranked[:max_subpages]]


def _title_candidate(title: str) -> str:
    if not title:
        return ""
    for sep in (" | ", " - ", " — ", " – ", " :: "):
        if sep in title:
            left = title.split(sep, 1)[0].strip()
            if len(left) >= 4:
                return left
    return title


def _conference_match(text: str, *, cfg: dict, allow_bare_conference: bool) -> str:
    cleaned = _clean_space(text)
    if not cleaned:
        return ""
    folded = cleaned.casefold()
    if any(neg in folded for neg in cfg["explicit_negative_conference_phrases"]):
        return ""
    stripped = folded
    for phrase in cfg["conference_negative_contexts"]:
        stripped = stripped.replace(phrase, " ")
    for term in cfg["conference_terms"]:
        if term == "conference" and not allow_bare_conference:
            continue
        if _term_pattern(term).search(stripped):
            return term
    return ""


def _is_generic_event_heading(text: str) -> bool:
    cleaned = re.sub(r"[^a-z0-9\s]", "", (text or "").casefold()).strip()
    return not cleaned or cleaned in _GENERIC_EVENT_HEADINGS or len(cleaned) < 5


def _detect_conference(pages: list[ParsedPage], *, cfg: dict, preferred_url: str = ""):
    explicit_negative = False
    matches: list[tuple[int, str, str, str]] = []  # (priority, heading/title, term, url)
    for page_index, page in enumerate(pages):
        is_subpage = page_index > 0
        url_boost = 10 if (preferred_url and page.url == preferred_url) else 0
        if page.title:
            folded = page.title.casefold()
            if any(neg in folded for neg in cfg["explicit_negative_conference_phrases"]):
                explicit_negative = True
            term = _conference_match(page.title, cfg=cfg, allow_bare_conference=True)
            if term:
                title_name = _title_candidate(page.title)
                priority = 4 if term != "conference" else 3
                if is_subpage:
                    priority += 2
                matches.append((priority + url_boost, title_name, term, page.url))

        for block in page.blocks:
            folded = block.text.casefold()
            if any(neg in folded for neg in cfg["explicit_negative_conference_phrases"]):
                explicit_negative = True
            if block.tag in {"h1", "h2", "h3", "h4"}:
                term = _conference_match(block.text, cfg=cfg, allow_bare_conference=True)
                if term:
                    priority = 6 if block.tag == "h1" else 5
                    if is_subpage:
                        priority += 2
                    if len(block.text) <= 120:
                        priority += 1
                    matches.append((priority + url_boost, block.text, term, page.url))

        for link in page.links:
            if link.tag != "a":
                continue
            folded = link.text.casefold()
            if any(neg in folded for neg in cfg["explicit_negative_conference_phrases"]):
                explicit_negative = True
            if link.in_nav or _term_hit(urlsplit(link.href).path, cfg["conference_terms"]):
                term = _conference_match(link.text, cfg=cfg, allow_bare_conference=link.in_nav)
                if term:
                    priority = 2 if link.in_nav else 1
                    matches.append((priority + url_boost, link.text, term, page.url))

    if matches:
        matches.sort(key=lambda item: (-item[0], len(item[1])))
        named = [m for m in matches if not _is_generic_event_heading(m[1]) and len(m[1]) <= 140]
        best = named[0] if named else matches[0]
        event_name = best[1] if not _is_generic_event_heading(best[1]) and len(best[1]) <= 140 else ""
        return "yes", event_name, best[3], "medium"

    if explicit_negative:
        return "no", "", pages[0].url if pages else "", "medium"
    return "", "", "", ""


def _valid_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _extract_dates_from_text(text: str, *, reference_day: date) -> list[tuple[date, date | None, int, int]]:
    """Return upcoming (start_date, end_date, start_pos, end_pos) tuples on or after reference_day."""
    max_year = reference_day.year + 5
    candidates: list[tuple[date, date | None, int, int]] = []
    occupied: list[tuple[int, int]] = []

    def overlaps(start: int, end: int) -> bool:
        return any(not (end <= a or start >= b) for a, b in occupied)

    def add(start_d: date | None, end_d: date | None, start_pos: int, end_pos: int):
        if start_d is None or start_d < reference_day or start_d.year > max_year:
            return
        prefix = text[max(0, start_pos - 30):start_pos]
        if _DATE_NOISE_PREFIX.search(prefix):
            return
        if end_d is not None and end_d < start_d:
            end_d = None
        candidates.append((start_d, end_d, start_pos, end_pos))
        occupied.append((start_pos, end_pos))

    for m in _DATE_CROSS_MONTH.finditer(text):
        year = int(m["year"])
        m1 = _MONTHS[m["m1"].lower()]
        m2 = _MONTHS[m["m2"].lower()]
        add(_valid_date(year, m1, int(m["d1"])), _valid_date(year, m2, int(m["d2"])), m.start(), m.end())

    for m in _DATE_MONTH_FIRST.finditer(text):
        if overlaps(m.start(), m.end()):
            continue
        year = int(m["year"])
        month = _MONTHS[m["month"].lower()]
        end_d = _valid_date(year, month, int(m["d2"])) if m["d2"] else None
        add(_valid_date(year, month, int(m["d1"])), end_d, m.start(), m.end())

    for m in _DATE_DAY_FIRST.finditer(text):
        if overlaps(m.start(), m.end()):
            continue
        year = int(m["year"])
        month = _MONTHS[m["month"].lower()]
        end_d = _valid_date(year, month, int(m["d2"])) if m["d2"] else None
        add(_valid_date(year, month, int(m["d1"])), end_d, m.start(), m.end())

    for m in _DATE_ISO_RANGE.finditer(text):
        if overlaps(m.start(), m.end()):
            continue
        start_d = _valid_date(int(m["y1"]), int(m["m1"]), int(m["d1"]))
        end_d = _valid_date(int(m["y2"]), int(m["m2"]), int(m["d2"])) if m["y2"] else None
        add(start_d, end_d, m.start(), m.end())

    return candidates


def _clean_location_value(raw: str) -> str:
    cleaned = _clean_space(raw).strip(".,;:- ")
    if len(cleaned) < 4 or len(cleaned) > 120 or _HQ_NOISE.search(cleaned):
        return ""
    return cleaned


def _city_state_from_text(text: str) -> str:
    if not text or _HQ_NOISE.search(text):
        return ""
    for m in _CITY_STATE_RE.finditer(text):
        city = m["city"].strip()
        region = m["region"].strip()
        country = (m["country"] or "").strip()
        if region.isupper() and region not in _US_CA_REGIONS:
            continue
        if not region.isupper() and region.casefold() not in _FULL_LOCATION_SUFFIXES:
            continue
        # Reject common false matches like "Registration, IN" or lowercase sentence starts before comma.
        if city.split()[0].casefold() in {"the", "and", "or", "for", "with", "at", "on", "in", "by", "from"}:
            continue
        suffix = f", {country}" if country else ""
        return f"{city}, {region}{suffix}"
    return ""


def _location_from_blocks(blocks: list[TextBlock], anchor_index: int, *, reference_day: date) -> str:
    anchor = blocks[anchor_index]
    # Check the anchor block first, then immediate dateless sibling blocks under the same heading.
    ordered_indices = [anchor_index]
    for offset in (1, 2):
        idx = anchor_index + offset
        if idx >= len(blocks):
            break
        blk = blocks[idx]
        if blk.tag in {"h1", "h2", "h3", "h4"} or blk.heading != anchor.heading:
            break
        if _extract_dates_from_text(blk.text, reference_day=reference_day):
            break
        ordered_indices.append(idx)

    for idx in ordered_indices:
        blk = blocks[idx]
        if blk.in_footer or blk.in_nav or _HQ_NOISE.search(blk.text):
            continue
        labeled = _EXPLICIT_LOCATION.search(blk.text)
        if labeled:
            val = _clean_location_value(labeled[1])
            if val and not re.search(r"\b(tbd|tba|unknown)\b", val, re.I):
                return val
    for idx in ordered_indices:
        blk = blocks[idx]
        if blk.in_footer or blk.in_nav or _HQ_NOISE.search(blk.text):
            continue
        city_state = _city_state_from_text(blk.text)
        if city_state:
            return city_state
    return ""


def _detect_event_date_and_location(pages: list[ParsedPage], *, reference_day: date, cfg: dict):
    found: list[tuple[date, date | None, str, str, int]] = []  # (start_d, end_d, loc, page_url, quality)
    for page_index, page in enumerate(pages):
        page_has_event_context = page_index > 0 or bool(
            _conference_match(page.title, cfg=cfg, allow_bare_conference=True)
            or any(
                b.tag in {"h1", "h2", "h3", "h4"}
                and _conference_match(b.text, cfg=cfg, allow_bare_conference=True)
                for b in page.blocks
            )
        )
        if not page_has_event_context:
            continue

        blocks = page.blocks
        for idx, block in enumerate(blocks):
            if block.in_footer or block.in_nav or _HQ_NOISE.search(block.text):
                continue
            dates = _extract_dates_from_text(block.text, reference_day=reference_day)
            if not dates:
                continue
            has_heading_conf = bool(
                _conference_match(block.heading, cfg=cfg, allow_bare_conference=True)
                or _conference_match(block.text, cfg=cfg, allow_bare_conference=True)
            )
            if not (page_index > 0 or has_heading_conf):
                continue
            location = _location_from_blocks(blocks, idx, reference_day=reference_day)
            quality = (2 if has_heading_conf else 1) + (1 if location else 0)
            for start_d, end_d, _, _ in dates:
                found.append((start_d, end_d, location, page.url, quality))

    if not found:
        return None, None, "", ""
    # Prefer dates near an actual conference/meeting heading over unrelated subpage listings (e.g., webinars).
    conf_scoped = [item for item in found if item[4] >= 2]
    pool = conf_scoped or found
    # §4.2: select the earliest valid event date on or after the current date.
    earliest_date = min(item[0] for item in pool)
    earliest_items = [item for item in pool if item[0] == earliest_date]
    earliest_items.sort(key=lambda item: (-item[4], not bool(item[2]), not bool(item[1])))
    best = earliest_items[0]
    return best[0], best[1], best[2], best[3]


def _host_matches_platform(host: str, platform_domains: dict[str, str]) -> str:
    for domain, label in platform_domains.items():
        if matches_domain(host, domain):
            return label
    return ""


def _detect_platform(pages: list[ParsedPage], site_root: str, *, cfg: dict):
    platform_domains = cfg["platform_domains"]
    platform_keywords = cfg["platform_keywords"]
    excluded_domains = cfg["non_platform_external_domains"]
    reg_terms = cfg["registration_link_terms"]

    known_link_hits: list[tuple[str, str, str]] = []  # (label, host, page_url)
    unknown_reg_hits: list[tuple[str, str]] = []  # (host, page_url)
    keyword_hits: list[tuple[str, str]] = []  # (label, page_url)

    for page in pages:
        for link in page.links:
            parsed = web_url(link.href)
            if parsed is None:
                continue
            host = organization_host(parsed.hostname or "", strip_www=False)
            if not host:
                continue
            known = _host_matches_platform(host, platform_domains)
            if known:
                known_link_hits.append((known, host, page.url))
                continue
            link_root = root_domain(host)
            is_external = bool(link_root and link_root != site_root and not matches_domain(host, site_root))
            is_social_or_noise = any(matches_domain(host, dom) for dom in excluded_domains)
            if is_external and not is_social_or_noise:
                link_context = f"{link.text} {parsed.path} {parsed.query}".strip()
                if _term_hit(link_context, reg_terms):
                    unknown_reg_hits.append((host, page.url))

        for res_url in page.resource_urls:
            parsed = web_url(res_url)
            if parsed is None:
                continue
            host = organization_host(parsed.hostname or "", strip_www=False)
            if not host:
                continue
            known = _host_matches_platform(host, platform_domains)
            if known:
                known_link_hits.append((known, host, page.url))

        page_text = " ".join(
            [page.title] + [b.text for b in page.blocks if not b.in_footer] + [l.text for l in page.links]
        ).casefold()
        for kw, label in sorted(platform_keywords.items(), key=lambda kv: -len(kv[0])):
            if re.search(rf"\b{re.escape(kw)}\b", page_text):
                keyword_hits.append((label, page.url))

    if known_link_hits:
        # Prefer Cvent if found, preserving all distinct known hits if needed.
        labels = list(dict.fromkeys(hit[0] for hit in known_link_hits))
        if len(labels) == 1:
            label, host, evidence_url = known_link_hits[0]
            return {
                "value": "cvent" if label == "Cvent" else label,
                "canonical_kind": "cvent" if label == "Cvent" else "other_detected",
                "detail": None if label == "Cvent" else label,
                "matched_domain": host,
                "evidence_url": evidence_url,
                "confidence": "high",
                "ambiguous": False,
            }
        chosen = next((hit for hit in known_link_hits if hit[0] == "Cvent"), known_link_hits[0])
        return {
            "value": "cvent" if chosen[0] == "Cvent" else chosen[0],
            "canonical_kind": "other_detected",
            "detail": ", ".join(labels),
            "matched_domain": chosen[1],
            "evidence_url": chosen[2],
            "confidence": "high",
            "ambiguous": True,
        }

    if unknown_reg_hits:
        host, evidence_url = unknown_reg_hits[0]
        return {
            "value": "other_detected",
            "canonical_kind": "other_detected",
            "detail": host,
            "matched_domain": host,
            "evidence_url": evidence_url,
            "confidence": "low",
            "ambiguous": len({h for h, _ in unknown_reg_hits}) > 1,
        }

    if keyword_hits:
        labels = list(dict.fromkeys(hit[0] for hit in keyword_hits))
        label, evidence_url = keyword_hits[0]
        return {
            "value": "cvent" if label == "Cvent" else label,
            "canonical_kind": "cvent" if label == "Cvent" else "other_detected",
            "detail": None if label == "Cvent" else label,
            "matched_domain": "",
            "evidence_url": evidence_url,
            "confidence": "medium",
            "ambiguous": len(labels) > 1,
        }
    return None


def _detect_member_count(pages: list[ParsedPage], *, cfg: dict):
    noun_alt = "|".join(re.escape(noun) for noun in sorted(cfg["member_nouns"], key=len, reverse=True))
    pattern = re.compile(
        rf"(?P<num>\d{{1,3}}(?:,\d{{3}})+|\d+)\s*(?P<plus>\+)?\s*(?P<adj>(?:[a-z]+\s+){{0,2}})?"
        rf"(?P<noun>{noun_alt})\b",
        re.IGNORECASE,
    )
    of_pattern = re.compile(
        r"\bmembership\s+(?:of|exceeds|over|more\s+than)\s+(?P<num>\d{1,3}(?:,\d{3})+|\d+)\s*(?P<plus>\+)?\b",
        re.IGNORECASE,
    )
    candidates: list[tuple[int, str, str, str]] = []  # (count, precision, raw_phrase, url)

    for page in pages:
        seen_texts = set()
        for block in page.blocks:
            if block.in_footer or block.in_nav:
                continue
            text = block.text
            if text in seen_texts or len(text) > 1500:
                continue
            seen_texts.add(text)
            for match in pattern.finditer(text):
                raw_num = match["num"]
                adj_words = set((match["adj"] or "").strip().casefold().split())
                if adj_words & _NEGATIVE_MEMBER_ADJ:
                    continue
                prefix = text[max(0, match.start() - 45):match.start()]
                if _NEGATIVE_NUMBER_PREFIX.search(prefix):
                    continue
                # Guard against attendance statements on event pages ("join 2,500 professionals").
                noun = match["noun"].casefold()
                if noun not in {"members", "member", "membership"} and _ATTENDANCE_WORDS.search(prefix + " " + text[match.end():match.end() + 45]):
                    continue
                value = int(raw_num.replace(",", ""))
                has_lower = bool(match["plus"] or _LOWER_BOUND_PREFIX.search(prefix))
                has_approx = bool(_APPROX_PREFIX.search(prefix))
                # Reject standalone 4-digit years like "2026 member guide" unless qualified or comma-formatted.
                if 1900 <= value <= 2099 and "," not in raw_num and not (has_lower or has_approx):
                    continue
                if value < 2 or value > 50_000_000:
                    continue
                precision = "lower_bound" if has_lower else ("approximate" if has_approx else "exact")
                candidates.append((value, precision, match.group(0), page.url))

            for match in of_pattern.finditer(text):
                raw_num = match["num"]
                value = int(raw_num.replace(",", ""))
                if value < 2 or value > 50_000_000:
                    continue
                phrase = match.group(0)
                has_lower = bool(match["plus"] or re.search(r"\b(?:over|more\s+than|exceeds)\b", phrase, re.I))
                precision = "lower_bound" if has_lower else "exact"
                candidates.append((value, precision, phrase, page.url))

    if not candidates:
        return None
    # §4.5: take the largest clearly associated number.
    rank = {"exact": 2, "lower_bound": 1, "approximate": 0}
    candidates.sort(key=lambda item: (-item[0], -rank[item[1]]))
    count, precision, raw_phrase, url = candidates[0]
    return {"count": count, "precision": precision, "raw": raw_phrase, "evidence_url": url}


def _detect_exhibitor_sponsor(pages: list[ParsedPage], *, cfg: dict):
    terms = cfg["exhibitor_sponsor_terms"]
    matches: list[tuple[int, str, str]] = []
    for page in pages:
        for link in page.links:
            if link.tag != "a":
                continue
            hit = _term_hit(link.text, terms) or _term_hit(urlsplit(link.href).path, terms)
            if hit:
                matches.append((3 if link.in_nav else 2, link.href, hit))
        for block in page.blocks:
            if block.in_footer:
                continue
            hit = _term_hit(block.text, terms)
            if hit:
                weight = 2 if block.tag in {"h1", "h2", "h3", "h4"} else 1
                matches.append((weight, page.url, hit))
    if not matches:
        return None
    matches.sort(key=lambda item: -item[0])
    _, evidence_url, term = matches[0]
    return {"value": "yes", "evidence_url": evidence_url, "confidence": "medium", "matched_term": term}


def extract_website_evidence(
    pages: list[CrawlPage],
    *,
    website_url: str,
    observed_at: datetime,
    config=None,
) -> dict:
    """Extract R4-03 deterministic signals and optional event candidate from fetched pages."""
    cfg = crawl_config(config)
    parsed_pages = [parse_crawl_html(page.html, page.final_url or page.url) for page in pages if page.html]
    site_root = root_domain(website_url)
    reference_day = observed_at.date()
    observed_date = reference_day.isoformat()

    signals: list[dict] = []
    start_d, end_d, location, date_url = _detect_event_date_and_location(
        parsed_pages, reference_day=reference_day, cfg=cfg,
    )
    runs_conference, event_name, conf_url, conf_confidence = _detect_conference(
        parsed_pages, cfg=cfg, preferred_url=date_url if start_d is not None else "",
    )
    if start_d and runs_conference != "yes":
        runs_conference = "yes"
        conf_url = conf_url or date_url
        conf_confidence = conf_confidence or "medium"

    if runs_conference:
        signals.append({
            "signal_type": "runs_conference",
            "value": runs_conference,
            "evidence_url": conf_url,
            "observed_at": observed_date,
            "confidence": conf_confidence,
            "source": "website_crawl",
            "detail": {"event_name": event_name} if event_name else {},
        })

    if runs_conference == "yes" and start_d is not None:
        signals.append({
            "signal_type": "next_event_date",
            "value": start_d.isoformat(),
            "evidence_url": date_url,
            "observed_at": observed_date,
            "confidence": "medium",
            "source": "website_crawl",
            "detail": {
                "end_date": end_d.isoformat() if end_d else "",
                "location": location,
                "event_name": event_name,
            },
        })
    elif location:
        signals.append({
            "signal_type": "event_location",
            "value": location,
            "evidence_url": date_url or conf_url,
            "observed_at": observed_date,
            "confidence": "medium",
            "source": "website_crawl",
            "detail": {"event_name": event_name} if event_name else {},
        })

    platform = _detect_platform(parsed_pages, site_root, cfg=cfg)
    if platform is not None:
        signals.append({
            "signal_type": "platform",
            "value": platform["value"],
            "evidence_url": platform["evidence_url"],
            "observed_at": observed_date,
            "confidence": platform["confidence"],
            "source": "website_crawl",
            "detail": {
                "canonical_kind": platform["canonical_kind"],
                "detail": platform["detail"],
                "matched_domain": platform["matched_domain"],
                "ambiguous": platform["ambiguous"],
            },
        })

    member = _detect_member_count(parsed_pages, cfg=cfg)
    if member is not None:
        signals.append({
            "signal_type": "member_count",
            "value": str(member["count"]),
            "evidence_url": member["evidence_url"],
            "observed_at": observed_date,
            "confidence": "medium",
            "source": "website_crawl",
            "detail": {
                "count": member["count"],
                "precision": member["precision"],
                "raw": member["raw"],
            },
        })

    exhibitor_sponsor = _detect_exhibitor_sponsor(parsed_pages, cfg=cfg)
    if exhibitor_sponsor is not None:
        signals.append({
            "signal_type": "exhibitor_sponsor",
            "value": exhibitor_sponsor["value"],
            "evidence_url": exhibitor_sponsor["evidence_url"],
            "observed_at": observed_date,
            "confidence": exhibitor_sponsor["confidence"],
            "source": "website_crawl",
            "detail": {"matched_term": exhibitor_sponsor["matched_term"]},
        })

    event_candidate = None
    strong_platform = platform is not None and platform["confidence"] == "high"
    if runs_conference == "yes" and event_name and (start_d is not None or len(parsed_pages) > 1 or strong_platform):
        page_text = _clean_space(" ".join(
            block.text for pp in parsed_pages for block in pp.blocks if not block.in_nav
        ))[:4000]
        organizer_email = ""
        for pp in parsed_pages:
            for link in pp.links:
                if link.href.casefold().startswith("mailto:"):
                    candidate_email = link.href[7:].split("?", 1)[0].strip().lower()
                    if "@" in candidate_email:
                        organizer_email = candidate_email
                        break
            if organizer_email:
                break
        if not organizer_email and page_text:
            email_match = re.search(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", page_text)
            if email_match:
                organizer_email = email_match.group(0).lower()
        event_candidate = {
            "name": event_name,
            "start_date": start_d.isoformat() if start_d else None,
            "end_date": end_d.isoformat() if end_d else None,
            "location": location or None,
            "url": date_url or conf_url,
            "platform": (platform["detail"] or platform["value"]) if platform else None,
            "source": "website_crawl",
            "page_text": page_text,
            "organizer_email": organizer_email,
            "brand_domain": site_root,
        }

    return {
        "signals": signals,
        "event": event_candidate,
        "summary": {
            "runs_conference": runs_conference or None,
            "event_name": event_name or None,
            "next_event_date": start_d.isoformat() if start_d else None,
            "event_location": location or None,
            "platform": platform["canonical_kind"] if platform else None,
            "platform_detail": platform["detail"] if platform else None,
            "platform_confidence": platform["confidence"] if platform else None,
            "members": member["count"] if member else None,
            "member_precision": member["precision"] if member else None,
            "exhibitor_sponsor": exhibitor_sponsor["value"] if exhibitor_sponsor else None,
        },
    }
