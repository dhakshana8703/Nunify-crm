"""Stage historical Cvent recovery candidates into Source review (Admin approval only).

Strictly read-only with respect to master_cvent_events.json, accounts, source_records,
people, credit_jobs, and suppression. Writes only to source_runs and source_run_rows
with result='review' when --apply is explicitly supplied.
"""

import argparse
import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

import cvent_import
from crm_core.ingest import PLACEHOLDER_NAMES
from crm_core.suppression import matches_organization_domain
from crm_store import connect, table_exists
from organization_identity import is_platform_domain, normalized_words, organization_host, root_domain
from source_run_store import initialize as initialize_source_runs
from workflow_store import suppression_rules, timestamp


RECOVERY_INPUT_NAME = "cvent-historical-recovery"
EXTRA_FREE_DOMAINS = {
    "aol.com", "icloud.com", "me.com", "live.com", "msn.com", "proton.me", "protonmail.com",
    "mail.com", "ymail.com", "comcast.net", "att.net", "verizon.net", "sbcglobal.net",
    "mac.com", "qq.com", "163.com", "gmx.com", "zoho.com", "fastmail.com", "bellsouth.net",
    "charter.net", "cox.net", "earthlink.net", "optonline.net", "btinternet.com", "googlemail.com",
    "mailchimp.com", "constantcontact.com", "eventbrite.com", "cvent.com", "cventevents.com",
    "cvent-production.com", "noreply.com", "no-reply.com", "salesforcemail.com", "hubspot.com",
    "email.com",
}
GENERIC_ORGANIZERS = set(PLACEHOLDER_NAMES) | {
    "event", "register", "cvent", "meetings", "meeting", "conference", "conferences",
    "webinar", "webinars", "summit", "expo", "admin", "info", "team",
    "events team", "event team", "conference team", "meeting planning", "marketing", "support",
}
STOPWORDS = {
    "the", "of", "and", "for", "in", "on", "at", "to", "by", "with", "a", "an",
    "inc", "llc", "ltd", "corp", "corporation", "company", "co",
}
KNOWN_EVENT_MICROSITES = {
    "ami-events.com", "bloombergevents.com", "bloomberglive.com",
    "magnetforensicsevents.com", "microcapconferences.com", "novogradacevents.com",
    "ntlevents.com", "qshesummits.com", "weissinvestmentsummit2027.com",
}
AGENCY_VENDOR_HINTS = (
    "marriott", "hilton", "hyatt", "sheraton", "westin", "intercontinental", "wyndham",
    "hotel", "hotels", "resort", "resorts", "convention", "venue", "banquet", "catering",
    "eventsllc", "eventmgmt", "eventmanagement", "eventplanning", "eventpro", "dmc",
    "experiential", "eventagency", "conferenceplus", "meetingplan", "meetingmgmt",
    "helmsbriscoe", "conferencedirect", "hpn", "experient", "maritz", "freeman", "ges.com",
    "onpeak", "associationsmgt", "opptravel", "prime-intl", "magnetik", "mosaique", "agency",
)
EMAIL_RE = re.compile(r"[\w.+-]+@([\w.-]+\.[a-z]{2,})", re.I)


def _extract_email_roots(raw_row):
    roots = set()
    for field in ("contact_email", "creator_email", "general_emails"):
        value = raw_row.get(field)
        text = " ".join(map(str, value)) if isinstance(value, list) else str(value or "")
        for match in EMAIL_RE.findall(text.lower()):
            host = organization_host(match)
            root = root_domain(host)
            if root and root not in EXTRA_FREE_DOMAINS and not is_platform_domain(host):
                roots.add(root)
    return roots


def _is_agency_or_microsite(domain):
    label = domain.split(".")[0]
    return (
        domain in KNOWN_EVENT_MICROSITES
        or any(hint in domain for hint in AGENCY_VENDOR_HINTS)
        or bool(re.search(r"(events|summits|conferences)$", label))
    )


def _load_db_snapshot(connection):
    rules = [rule for rule in suppression_rules(connection) if rule["kind"] == "domain"]
    merge_links = {}
    if table_exists(connection, "account_merges"):
        merge_links = dict(connection.execute("SELECT from_id, to_id FROM account_merges").fetchall())

    def canonical(account_id):
        while account_id in merge_links:
            next_id = merge_links[account_id]
            if next_id >= account_id:
                raise ValueError("Account merge history must point to a lower ID.")
            account_id = next_id
        return account_id

    accounts_by_root = defaultdict(list)
    for row in connection.execute("SELECT id, domain FROM accounts WHERE deleted_at IS NULL ORDER BY id").fetchall():
        root = root_domain(row[1])
        if root:
            accounts_by_root[root].append(canonical(row[0]))

    sources_by_account = defaultdict(set)
    for source, account_id in connection.execute(
        "SELECT source, account_id FROM source_records WHERE account_id IS NOT NULL",
    ).fetchall():
        sources_by_account[canonical(account_id)].add(source)
    if table_exists(connection, "imported_source_evidence"):
        for source_slug, account_id in connection.execute(
            "SELECT source_slug, account_id FROM imported_source_evidence WHERE account_id IS NOT NULL",
        ).fetchall():
            sources_by_account[canonical(account_id)].add(source_slug)

    return rules, accounts_by_root, sources_by_account


def _existing_cvent_ids(connection):
    linked = {
        row[0]
        for row in connection.execute(
            "SELECT source_id FROM source_records WHERE source = 'cvent' AND account_id IS NOT NULL",
        ).fetchall()
    }
    staged = set()
    if table_exists(connection, "source_run_rows") and table_exists(connection, "source_runs"):
        staged = {
            row[0]
            for row in connection.execute("""
                SELECT json_extract(sr.payload_json, '$.source_id')
                FROM source_run_rows sr
                JOIN source_runs r ON r.id = sr.run_id
                WHERE r.source_slug = 'cvent' AND r.input_name = ?
                  AND COALESCE(json_extract(sr.payload_json, '$.source_id'), '') <> ''
            """, (RECOVERY_INPUT_NAME,)).fetchall()
        }
    return linked, staged


def _build_candidates(export_path):
    export_path = Path(export_path)
    raw = json.loads(export_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, list) or not raw:
        raise ValueError("master_cvent_events.json must be a non-empty JSON list.")
    directory = export_path.parent
    known = defaultdict(set)
    for host, name in cvent_import._known_domains(directory).items():
        clean = organization_host(host)
        if clean and not is_platform_domain(clean):
            for key in cvent_import._names(name):
                known[key].add(cvent_import._legacy_domain(clean))
    catalog = cvent_import._company_domains(directory)
    known_roots = {
        root_domain(k) for k in cvent_import._known_domains(directory)
        if root_domain(k) and not is_platform_domain(organization_host(k))
    }
    comp_roots = {
        dom for vals in catalog.values() for dom in vals if dom and not is_platform_domain(dom)
    }

    nonplat_roots = {
        root_domain(organization_host(r.get("client_domain")))
        for r in raw
        if organization_host(r.get("client_domain")) and not is_platform_domain(organization_host(r.get("client_domain")))
    }

    candidates = []
    counts = Counter()
    for raw_row in raw:
        rec = dict(cvent_import._record(raw_row, catalog, known), duplicate=False, shared_domain=False)
        if rec["error"]:
            counts["excluded_unresolved"] += 1
            continue
        client_host = organization_host(raw_row.get("client_domain"))
        email_roots = _extract_email_roots(raw_row)
        organizer = rec["details"]["organizer_company"]
        flags = []
        if rec["details"].get("date_review"):
            flags.append("date_review")

        if client_host and not is_platform_domain(client_host):
            candidate_root = root_domain(client_host)
            in_nonplat = True
        elif client_host.endswith(".cventevents.com") or (client_host and client_host != "web.cvent.com" and is_platform_domain(client_host)):
            counts["excluded_platform"] += 1
            continue
        else:
            in_nonplat = False
            if (
                not organizer
                or normalized_words(organizer) in GENERIC_ORGANIZERS
                or "@" in organizer
                or (" " not in organizer and len(organizer) > 15)
                or not email_roots
            ):
                counts["excluded_unresolved"] += 1
                continue
            org_c = "".join(re.findall(r"[a-z0-9]+", organizer.lower()))
            org_ns = "".join(w for w in re.findall(r"[a-z0-9]+", organizer.lower()) if w not in STOPWORDS)
            matches = sorted(
                dm for dm in email_roots if re.sub(r"[^a-z0-9]", "", dm.split(".")[0]) in (org_c, org_ns)
            )
            if len(matches) != 1:
                counts["excluded_unresolved"] += 1
                continue
            candidate_root = matches[0]
            if candidate_root in nonplat_roots:
                in_nonplat = True

        alternate_domains = sorted(email_roots - {candidate_root})
        if alternate_domains:
            flags.append("alternate_email_roots")
        if candidate_root in comp_roots or candidate_root in known_roots:
            flags.append("in_legacy_catalog")
        if " " in organizer:
            flags.append("multiword_organizer")
        if organizer and " " not in organizer and len(organizer) > 15:
            flags.append("slug_organizer")
        if _is_agency_or_microsite(candidate_root):
            flags.append("agency_or_microsite_hint")

        candidates.append((rec, candidate_root, in_nonplat, alternate_domains, flags))
    return candidates, counts


def _classify_for_snapshot(rules, accounts_by_root, sources_by_account, candidate_root, in_nonplat, flags):
    if is_platform_domain(candidate_root):
        return None, "excluded_platform", ""
    if any(matches_organization_domain(candidate_root, rule["value"]) for rule in rules):
        return None, "excluded_suppressed", ""
    existing_ids = accounts_by_root.get(candidate_root, ())
    if existing_ids:
        canonical_id = existing_ids[0]
        sources = sources_by_account.get(canonical_id, set())
        if "cvent" in sources:
            return None, "skipped_existing_cvent", ""
        if "directory" in sources:
            return (
                "directory_merge_candidate",
                "staged_events",
                f"Needs double review. Candidate matches existing Directory account #{canonical_id}. Link to add Cvent signal.",
            )
        return None, "skipped_existing_other", ""
    if _is_agency_or_microsite(candidate_root):
        return (
            "agency_or_microsite_review",
            "staged_events",
            "Needs double review. Possible event microsite or agency domain. Verify parent organization before approving.",
        )
    if in_nonplat and "slug_organizer" not in flags:
        return (
            "strong_non_platform",
            "staged_events",
            "Needs double review. Non-platform event website present. Verify first-party HTTPS page and approve manually.",
        )
    return (
        "web_cvent_review",
        "staged_events",
        "Needs double review. web.cvent.com email-domain clue only. Verify first-party website and separate agencies before approving.",
    )


def stage_recovery(connection, export_path, *, apply=False):
    if apply:
        initialize_source_runs(connection)
    candidates, summary = _build_candidates(export_path)
    linked_ids, already_staged_ids = _existing_cvent_ids(connection)
    rules, accounts_by_root, sources_by_account = _load_db_snapshot(connection)
    to_insert = []
    class_counts = Counter()

    for rec, candidate_root, in_nonplat, alternate_domains, flags in candidates:
        sid = rec["source_id"]
        if sid in linked_ids:
            summary["skipped_already_linked"] += 1
            continue
        if sid in already_staged_ids:
            summary["skipped_already_staged"] += 1
            continue
        recovery_class, bucket, detail = _classify_for_snapshot(
            rules, accounts_by_root, sources_by_account, candidate_root, in_nonplat, flags,
        )
        summary[bucket] += 1
        if recovery_class is None:
            continue
        payload = dict(rec, details=dict(
            rec["details"],
            candidate_domain=candidate_root,
            recovery_class=recovery_class,
            recovery_flags=flags,
            alternate_domains=alternate_domains,
        ))
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        if EMAIL_RE.search(serialized):
            raise ValueError("Refusing to stage payload containing an email address.")
        to_insert.append((serialized, detail))
        class_counts[recovery_class] += 1

    result = dict(summary)
    result["by_class"] = dict(class_counts)
    result["inserted_rows"] = 0
    result["run_id"] = None

    if apply and to_insert:
        run_id = connection.execute("""
            INSERT INTO source_runs(source_slug, input_name, trigger, state, queued_at, finished_at)
            VALUES ('cvent', ?, 'manual', 'ready', ?, ?)
        """, (RECOVERY_INPUT_NAME, timestamp(), timestamp())).lastrowid
        # Batch insert in chunks to avoid hundreds of network round-trips on remote PostgreSQL.
        for start in range(0, len(to_insert), 50):
            chunk = to_insert[start:start + 50]
            placeholders = ", ".join("(?, ?, ?, 'review', ?)" for _ in chunk)
            params = []
            for offset, (serialized, detail) in enumerate(chunk, start=start + 1):
                params.extend((run_id, offset, serialized, detail))
            connection.execute(
                f"INSERT INTO source_run_rows(run_id, row_number, payload_json, result, detail) VALUES {placeholders}",
                params,
            )
        result["inserted_rows"] = len(to_insert)
        result["run_id"] = run_id

    return result


def main():
    parser = argparse.ArgumentParser(description="Stage Cvent historical recovery candidates for Admin review.")
    parser.add_argument("--export", required=True, help="Path to master_cvent_events.json (read-only).")
    parser.add_argument("--db", default=os.environ.get("DATABASE_URL"), help="SQLite file or PostgreSQL URL.")
    parser.add_argument("--apply", action="store_true", help="Write review-only rows (default is dry-run).")
    args = parser.parse_args()
    if not args.db:
        parser.error("Provide --db or set DATABASE_URL.")
    with connect(args.db) as connection:
        if args.apply:
            with connection:
                summary = stage_recovery(connection, args.export, apply=True)
        else:
            summary = stage_recovery(connection, args.export, apply=False)
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
