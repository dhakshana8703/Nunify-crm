"""Pure R1-12 named persona model, defaults (architecture.md 4.3), and validation."""

from crm_core.account_profile import ORGANIZATION_TYPES


VALID_TIERS = ("P1", "P2")
VALID_PERSONA_TYPES = tuple(t.casefold() for t in ORGANIZATION_TYPES if t != "Unknown")

SEEDED_PERSONAS = (
    # Corporate
    {
        "org_type": "Corporate", "tier": "P1", "name": "Corporate Event Leadership",
        "title_keywords": ("CMO", "Chief Marketing Officer", "VP Events", "VP of Events", "Head of Events",
                           "VP Marketing", "VP of Marketing", "Head of Field Marketing"),
        "seniorities": ("c_suite", "vp", "head"), "departments": ("marketing", "events"), "active": True,
    },
    {
        "org_type": "Corporate", "tier": "P2", "name": "Corporate Event Operations",
        "title_keywords": ("Event Manager", "Event Marketing Manager", "Marketing Ops"),
        "seniorities": ("manager",), "departments": ("marketing", "events"), "active": True,
    },
    # Association
    {
        "org_type": "Association", "tier": "P1", "name": "Association Executive Leadership",
        "title_keywords": ("Executive Director", "CEO", "Chief Executive Officer", "VP of Meetings and Events",
                           "Director of Meetings and Events", "Director of Meetings", "VP of Education",
                           "VP of Conferences"),
        "seniorities": ("c_suite", "vp", "director"), "departments": ("executive", "events", "education"),
        "active": True,
    },
    {
        "org_type": "Association", "tier": "P2", "name": "Association Meetings & Registration",
        "title_keywords": ("Meetings Manager", "Conference Manager", "Registration Manager", "Membership Director"),
        "seniorities": ("manager", "director"), "departments": ("events", "operations"), "active": True,
    },
    # Agency
    {
        "org_type": "Agency", "tier": "P1", "name": "Agency Production Leadership",
        "title_keywords": ("Founder", "MD", "Managing Director", "Head of Production", "Client Services Director"),
        "seniorities": ("founder", "c_suite", "director", "head"), "departments": ("executive", "operations"),
        "active": True,
    },
    {
        "org_type": "Agency", "tier": "P2", "name": "Agency Senior Delivery",
        "title_keywords": ("Senior Producer", "Event Technology Manager"),
        "seniorities": ("senior", "manager"), "departments": ("production", "events"), "active": True,
    },
    # Organizer
    {
        "org_type": "Organizer", "tier": "P1", "name": "Organizer Executive Leadership",
        "title_keywords": ("CEO", "Chief Executive Officer", "Event Director", "Head of Operations"),
        "seniorities": ("c_suite", "director", "head"), "departments": ("executive", "events", "operations"),
        "active": True,
    },
    {
        "org_type": "Organizer", "tier": "P2", "name": "Organizer Show Operations",
        "title_keywords": ("Conference Producer", "Registration Lead", "Operations Manager", "Exhibitor Sales Manager"),
        "seniorities": ("manager", "senior"), "departments": ("events", "operations"), "active": True,
    },
    # University
    {
        "org_type": "University", "tier": "P1", "name": "University Conference Leadership",
        "title_keywords": ("Director of Conferences", "Director of Events", "Continuing Education Director"),
        "seniorities": ("director",), "departments": ("education", "events"), "active": True,
    },
    {
        "org_type": "University", "tier": "P2", "name": "University Event Coordination",
        "title_keywords": ("Conference Coordinator", "Event Coordinator", "Program Manager"),
        "seniorities": ("manager", "entry"), "departments": ("education", "events"), "active": True,
    },
)


def _split_list(raw):
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        items = [part.strip() for part in str(raw or "").split(",")]
    seen = set()
    cleaned = []
    for item in items:
        if item and item.casefold() not in seen:
            seen.add(item.casefold())
            cleaned.append(item[:100])
    return cleaned


def validate_persona(*, org_type, tier, name, title_keywords, seniorities=(), departments=(), active=True):
    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 120:
        raise ValueError("Enter a persona name between 1 and 120 characters.")
    matched_type = next((t for t in ORGANIZATION_TYPES if t != "Unknown" and t.casefold() == str(org_type or "").strip().casefold()), None)
    if matched_type is None:
        raise ValueError("Choose a valid organization type.")
    clean_tier = str(tier or "").strip().upper()
    if clean_tier not in VALID_TIERS:
        raise ValueError("Choose tier P1 or P2.")
    keywords = _split_list(title_keywords)
    if not keywords:
        raise ValueError("Enter at least one title keyword.")
    return {
        "org_type": matched_type,
        "tier": clean_tier,
        "name": clean_name,
        "title_keywords": keywords,
        "seniorities": _split_list(seniorities),
        "departments": _split_list(departments),
        "active": bool(active),
    }


def persona_search_filters(personas, org_type):
    """Build Apollo people-search filter payload for ``org_type`` (Unknown -> Corporate)."""
    key = (org_type or "").strip().casefold()
    target = "corporate" if key in {"", "unknown"} else key
    active_rows = [p for p in personas if p.get("active") and p["org_type"].casefold() == target]
    if not active_rows:
        active_rows = [p for p in personas if p.get("active") and p["org_type"].casefold() == "corporate"]
    active_rows.sort(key=lambda p: (0 if p["tier"] == "P1" else 1, p.get("id") or 0))
    titles, seniorities, departments = [], [], []
    for row in active_rows:
        for bucket, values in (
            (titles, row.get("title_keywords", ())),
            (seniorities, row.get("seniorities", ())),
            (departments, row.get("departments", ())),
        ):
            for val in values:
                if val and val not in bucket:
                    bucket.append(val)
    return {
        "org_type": target.capitalize(),
        "person_titles": titles[:99],
        "person_seniorities": seniorities,
        "person_departments": departments,
        "persona_ids": [row["id"] for row in active_rows if row.get("id") is not None],
    }
