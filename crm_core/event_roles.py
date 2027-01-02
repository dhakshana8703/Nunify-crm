"""Deterministic R1-10 event-organization role detection (pure core, no LLM or I/O)."""

import re

from organization_identity import root_domain


ROLE_PHRASES = (
    ("in partnership with", "partner"),
    ("produced by", "producer"),
    ("managed by", "producer"),
    ("organized by", "producer"),
    ("hosted by", "host"),
    ("sponsored by", "sponsor"),
    ("powered by", "sponsor"),
)
_PHRASE_MAP = {phrase: role for phrase, role in ROLE_PHRASES}
_STOP_BOUNDARY = r"(?:[.,;:\n\r()\[\]|]|(?i:\band\s+(?:hosted|produced|managed|organized|sponsored|powered|in partnership)\b)|$)"
_PHRASE_REGEX = re.compile(
    r"\b(?P<phrase>(?i:" + "|".join(re.escape(p) for p, _ in ROLE_PHRASES) + r"))\s+(?P<org>[A-Z][A-Za-z0-9&'.,\- ]{1,80}?)(?=" + _STOP_BOUNDARY + r")",
)
VALID_EVENT_ORG_ROLES = ("host", "client", "producer", "sponsor", "venue")


def _clean_org(name):
    cleaned = re.sub(r"\s+", " ", (name or "").strip(" .,;:-"))
    return cleaned[:120]


def _normalize_role(role):
    # "in partnership with" maps to client alongside the primary host/producer per R1-10 allowed roles.
    if role == "partner":
        return "client"
    return role if role in VALID_EVENT_ORG_ROLES else "host"


def detect_event_roles(
    *,
    organizer_name="",
    organizer_email="",
    brand_domain="",
    page_text="",
    venue_name="",
    agency_domains=(),
):
    """Return structured role assignments without creating accounts or calling LLMs.

    Each item has keys: ``role``, ``name``, ``domain``, ``create_account``, ``reason``.
    """
    roles = []
    seen = set()
    agency_roots = {root for item in (agency_domains or ()) if (root := root_domain(item))}
    org_name = _clean_org(organizer_name)
    email_domain = ""
    if "@" in (organizer_email or ""):
        email_domain = root_domain(organizer_email.rsplit("@", 1)[1])
    brand_root = root_domain(brand_domain)

    def add(role, name, domain="", *, create_account=True, reason="rule"):
        norm_role = _normalize_role(role)
        clean_name = _clean_org(name)
        norm_domain = root_domain(domain) if domain else ""
        key = (norm_role, norm_domain or clean_name.casefold())
        if not (clean_name or norm_domain) or key in seen:
            return
        seen.add(key)
        roles.append({
            "role": norm_role,
            "name": clean_name or norm_domain,
            "domain": norm_domain,
            "create_account": bool(create_account),
            "reason": reason,
        })

    # 1. Explicit page-text phrase detection (7 R1-10 phrases).
    if page_text:
        for match in _PHRASE_REGEX.finditer(page_text):
            phrase = match.group("phrase").casefold()
            add(_PHRASE_MAP[phrase], match.group("org"), reason=f"phrase:{phrase}")

    # 2. Known R1-07 agency domain list -> producer.
    if email_domain and email_domain in agency_roots:
        add("producer", org_name or email_domain, email_domain, reason="agency_domain")
    elif brand_root and brand_root in agency_roots:
        add("producer", org_name or brand_root, brand_root, reason="agency_domain")

    # 3. Organizer email domain differs from brand domain -> producer + client.
    if email_domain and brand_root and email_domain != brand_root:
        add("producer", org_name or email_domain, email_domain, reason="email_vs_brand")
        add("client", brand_root, brand_root, reason="email_vs_brand")

    # 4. Fallback: if no account-linkable role matched, single organizer stays host.
    if not any(item["create_account"] for item in roles) and (org_name or brand_root or email_domain):
        fallback_domain = brand_root or email_domain
        add("host", org_name or fallback_domain, fallback_domain, reason="default_host")

    # 5. Structured venue metadata is recorded with create_account=False (never creates an account).
    if _clean_org(venue_name):
        add("venue", venue_name, "", create_account=False, reason="structured_venue")

    return roles
