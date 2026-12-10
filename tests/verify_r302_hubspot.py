"""Opt-in R3-02 acceptance through the normal SDR and Admin forms in a fresh local CRM.

The R3-01 configuration source is read-only. The synthetic workspace is resumable by run ID.
The only remote write target allowed by this verifier is the specified developer test portal.
"""

import argparse
import json
import os
import sys
import time
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import create_app
from crm_core.hubspot_delivery import AmbiguousHubSpotWrite, SafeHubSpotFailure
from crm_store import connect
from hubspot_delivery_provider import HubSpotDeliveryProvider
from hubspot_provider import HubSpotError, _VERSION, _secure_connection
from hubspot_store import SqlHubSpotStore
from test_workflow import RenderedForm
from workflow_store import DEMO_PASSWORD, transaction

PORTAL = "248280177"
OWNER = "106438801"
CONFIG_FIELDS = ("credential", "account_id", "pipelines", "owners", "pipeline_id", "stage_id", "deal_template")
PUBLIC_FIELDS = ("handoff_id", "company_id", "contact_id", "deal_id", "note_id", "meeting_id", "existing_deal", "attempts")


class CheckFailed(Exception):
    pass


def require(condition, description):
    if not condition:
        raise CheckFailed(description)


def post(client, origin, action, values):
    form = RenderedForm(action)
    page = client.get(origin)
    require(page.status_code == 200, "Cannot open the local acceptance screen.")
    form.feed(page.get_data(as_text=True))
    require(form.found and form.hidden.get("csrf_token"), "Expected authorized form is missing.")
    response = client.post(action, data={**form.hidden, **values})
    require(response.status_code == 303, f"Local form returned HTTP {response.status_code}.")
    return response.location


def login(app, email):
    client = app.test_client()
    post(client, "/login", "/login", {"email": email, "password": DEMO_PASSWORD})
    return client


def synthetic_email(domain, label):
    # The developer API rejects .example as an email TLD. example.com is IANA-reserved.
    return f"{domain.split('.')[0]}-{label}@example.com"


def synthetic_fixture(db, settings, domain, company):
    ae = db.execute("SELECT id FROM users WHERE email='ae@example.test'").fetchone()[0]
    found = db.execute("SELECT id FROM accounts WHERE domain=?", (domain,)).fetchone()
    if found:
        require(db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1, "Unexpected local workspace records.")
        return found[0], ae
    fields = ", ".join(f"{key}=?" for key in CONFIG_FIELDS)
    db.execute(f"UPDATE hubspot_settings SET {fields} WHERE singleton=1", tuple(settings[key] for key in CONFIG_FIELDS))
    db.execute("""INSERT INTO hubspot_ae_mappings(user_id,owner_id,region) VALUES (?,?,'India')
                  ON CONFLICT(user_id) DO UPDATE SET owner_id=excluded.owner_id,region=excluded.region""", (ae, OWNER))
    require(db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0, "Expected an empty synthetic database.")
    sdr = db.execute("SELECT id FROM users WHERE email='riya@example.test'").fetchone()[0]
    db.execute("UPDATE users SET name='Synthetic SDR' WHERE id=?", (sdr,))
    db.execute("UPDATE users SET name='Synthetic AE' WHERE id=?", (ae,))
    account = db.execute("""INSERT INTO accounts(identity_key,domain,root_domain,name,organization_type,platform)
                            VALUES (?,?,?,?,'Association','cvent')""", (domain, domain, domain, company)).lastrowid
    db.execute("INSERT INTO account_work(account_id,owner_id,revision) VALUES (?,?,1)", (account, sdr))
    now = datetime.now(timezone.utc).isoformat()
    db.execute("""INSERT INTO source_records(source,source_id,source_url,source_file,account_id,details_json,raw_json)
                  VALUES ('cvent',?,?,'synthetic acceptance',?,?,'{}')""",
               (domain, f"https://{domain}/synthetic", account, json.dumps({"event_name":"Synthetic conference"})))
    view = db.execute("INSERT INTO sales_views(name,created_by,created_at) VALUES ('Synthetic events play',?,?)",
                      (sdr, now)).lastrowid
    campaign = db.execute("INSERT INTO campaigns(name,view_id,created_by,created_at) VALUES ('Synthetic campaign',?,?,?)",
                          (view, sdr, now)).lastrowid
    for label in ("one", "two"):
        person = db.execute("""INSERT INTO people(account_id,name,email,persona,origin)
                               VALUES (?,?,?,'P1','manual')""",
                            (account, f"Synthetic {label}", synthetic_email(domain, label))).lastrowid
        db.execute("INSERT INTO campaign_members(campaign_id,person_id,added_by,added_at) VALUES (?,?,?,?)",
                   (campaign, person, sdr, now))
        db.execute("""INSERT INTO activities(account_id,person_id,actor_id,channel,outcome,direction,note,occurred_at)
                      VALUES (?,?,?,'call','connected','outbound','Synthetic acceptance conversation',?)""",
                   (account, person, sdr, datetime.now(timezone.utc).isoformat()))
    return account, ae


def checkpoint(db, person):
    return db.execute("""SELECT d.*,h.hubspot_status,h.idempotency_key FROM hubspot_deliveries d
                         JOIN handoffs h ON h.id=d.handoff_id WHERE h.person_id=?""", (person,)).fetchone()


class LoseAcceptedNoteResponse:
    """Inject a single client-side failure after HubSpot acknowledges the synthetic note."""

    def __init__(self, real):
        self.real = real

    @contextmanager
    def session(self, key, expected):
        with self.real.session(key, expected) as api:
            create = api.create

            def create_with_lost_response(kind, properties, associations=()):
                identifier = create(kind, properties, associations)
                if kind == "notes":
                    raise AmbiguousHubSpotWrite()
                return identifier

            api.create = create_with_lost_response
            yield api


class DiagnosticProvider(HubSpotDeliveryProvider):
    """Report failed HTTP operation and status, without parameters, headers, body or IDs."""

    def __init__(self):
        def connect_with_safe_diagnostic(host, timeout):
            connection = _secure_connection(host, timeout)
            getresponse = connection.getresponse

            def get_checked_response():
                response = getresponse()
                if response.status != 400:
                    return response
                read = response.read

                def checked_read(*args):
                    raw = read(*args)
                    # Output only known machine validation codes. Provider messages can carry PII.
                    if b"INVALID_EMAIL" in raw:
                        print("Provider validation code: INVALID_EMAIL", flush=True)
                    return raw

                response.read = checked_read
                return response

            connection.getresponse = get_checked_response
            return connection

        super().__init__(connect_with_safe_diagnostic)

    @contextmanager
    def session(self, key, expected_account_id):
        with super().session(key, expected_account_id) as api:
            request = api.api.request
            public_segments = {"contacts", "companies", "deals", "notes", "meetings", "search",
                               "associations", "default", "batch", "read", "details"}

            def checked(method, path, payload=None, **options):
                try:
                    return request(method, path, payload, **options)
                except HubSpotError as error:
                    parts = path.partition("?")[0].split("/")
                    operation = "/".join(part for part in parts if part in public_segments)
                    print("Developer API rejected or interrupted:", method, operation,
                          getattr(error, "status", "no status"), flush=True)
                    raise

            api.api.request = checked
            yield api


def object_properties(api, kind, identifier, names):
    data = api.api.request("GET", f"/crm/objects/{_VERSION}/{kind}/{identifier}?" +
                           urlencode({"properties": ",".join(names)}))
    require(str(data.get("id")) == str(identifier), f"{kind} returned a different record.")
    return data["properties"]


def verify_remote(provider, key, rows, domain, company, full_attribution):
    one, two = rows
    with provider.session(key, PORTAL) as api:
        require(api.find_company(domain) == one["company_id"], "Company domain did not match.")
        for row, email in zip(rows, (synthetic_email(domain, "one"), synthetic_email(domain, "two"))):
            require(api.find_contact(email) == row["contact_id"], "Contact email did not match.")
            require(row["company_id"] in api._associated_ids("contacts", row["contact_id"], "companies"),
                    "Contact-company association is missing.")
            note = object_properties(api, "notes", row["note_id"], ["hs_note_body"])
            body = note["hs_note_body"]
            require("Synthetic acceptance conversation" in body and "Why this account" in body and
                    "Synthetic handoff context" in body, "The remote note is missing handoff context or activity.")
        deal_id = one["deal_id"]
        require(one["company_id"] == two["company_id"] and deal_id == two["deal_id"] and two["existing_deal"],
                "The second handoff did not reuse the original open deal.")
        require(api.open_deals(one["company_id"]) == [deal_id], "Expected exactly one associated open deal.")
        # Only the index omission is simulated here. The fallback must issue a real
        # deal read and a real reverse deal-company association read on this portal.
        with patch.object(api, "_associated_values", return_value=()):
            require(api.open_deals(one["company_id"], known_deal_ids=(deal_id,)) == [deal_id],
                    "Known deal status or its reverse company association could not be verified.")
        require(set(api._associated_ids("deals", deal_id, "contacts")) == {one["contact_id"], two["contact_id"]},
                "Deal contact links differ from the two synthetic contacts.")
        require(set(api._associated_ids("deals", deal_id, "notes")) == {one["note_id"], two["note_id"]},
                "Expected exactly two deal notes after replay.")
        require(api._associated_ids("deals", deal_id, "meetings") == [one["meeting_id"]] and not two["meeting_id"],
                "Expected exactly one meeting.")
        props = object_properties(api, "deals", deal_id, ["dealname","pipeline","dealstage","hubspot_owner_id",
                                                          "outbound_sdr","outbound_tool_id"])
        require(company in props["dealname"] and props["pipeline"] == "default" and
                props["dealstage"] == "appointmentscheduled" and props["hubspot_owner_id"] == OWNER and
                props["outbound_sdr"] == "Synthetic SDR" and
                props["outbound_tool_id"] == "nunify-handoff-" + one["idempotency_key"],
                "Deal identity, owner, naming, attribution, pipeline or stage differed.")
        if full_attribution:
            expected = {"outbound_source":"Cvent", "outbound_sdr":"Synthetic SDR", "outbound_account_type":"Association",
                        "outbound_platform":"cvent", "outbound_play":"Synthetic events play"}
            for kind, record, marker in (("companies", one["company_id"], "nunify-account-" + str(one["account_id"])),
                                         ("deals", deal_id, props["outbound_tool_id"])):
                fields = object_properties(api, kind, record, [*expected, "outbound_tool_id"])
                require(all(fields.get(k) == value for k, value in {**expected, "outbound_tool_id":marker}.items()),
                        f"{kind} attribution readback differed from the six synthetic CRM facts.")
        meeting = object_properties(api, "meetings", one["meeting_id"], ["hs_meeting_start_time","hs_meeting_body"])
        saved = one["booked_at"]
        require(datetime.fromisoformat(meeting["hs_meeting_start_time"]) == datetime.fromisoformat(saved),
                "The remote booked meeting instant differs from the CRM.")
        require(one["idempotency_key"] in meeting["hs_meeting_body"], "Meeting marker differs.")


def run(args):
    os.environ["CRM_HANDOFF_EMAIL_ENABLED"] = "0"
    os.environ["CRM_APOLLO_ALLOW_PAID"] = "0"
    os.environ.pop("APOLLO_API_KEY", None)
    os.environ.pop("DATABASE_URL", None)
    source = args.settings_db.resolve(strict=True)
    require(source.is_file(), "The R3-01 configuration source must be a local database file.")
    with closing(connect(source, read_only=True)) as original:
        settings = dict(original.execute("SELECT * FROM hubspot_settings WHERE singleton=1").fetchone())
        require((str(settings["account_id"]), settings["pipeline_id"], settings["stage_id"]) ==
                (PORTAL, "default", "appointmentscheduled"), "Local R3-01 test configuration differs.")
        mapping = original.execute("SELECT 1 FROM hubspot_ae_mappings WHERE owner_id=? AND region='India'",
                                   (OWNER,)).fetchone()
        require(mapping, "Expected test owner and region were not found.")
        key = SqlHubSpotStore(original).stored_key()
    provider = DiagnosticProvider()
    with provider.session(key, PORTAL) as api:
        require(api.api.verify(PORTAL) == PORTAL, "Developer test account identity verification failed.")
    print(f"Verified developer test account {PORTAL}.", flush=True)
    if args.check_only:
        return

    identifier = UUID(args.run_id).hex
    domain = f"nunify-r302-{identifier}.example"
    company = f"Synthetic Nunify R3-02 {identifier[:12]}"
    folder = ROOT / "instance" / ("r302-live-" + identifier)
    folder.mkdir(parents=True, exist_ok=True)
    database = folder / "synthetic.sqlite3"
    require(source != database.resolve(), "The data source must be separate from the synthetic workspace.")
    app = create_app(database, demo=True)
    app.config.update(TESTING=True, CRM_HUBSPOT_TEST_ACCOUNT_ID=PORTAL, HUBSPOT_DELIVERY_PROVIDER=provider)
    with closing(connect(database)) as db, transaction(db):
        account, ae = synthetic_fixture(db, settings, domain, company)
        people = [r[0] for r in db.execute("SELECT id FROM people WHERE account_id=? ORDER BY id", (account,))]
        submitted = db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0]
        full_attribution = db.execute("SELECT COUNT(*) FROM campaign_members").fetchone()[0] == 2
    require(len(people) == 2, "Expected two fictional contacts.")
    if not submitted:
        with provider.session(key, PORTAL) as api:
            require(api.find_company(domain) is None and
                    all(api.find_contact(synthetic_email(domain, label)) is None for label in ("one", "two")),
                    "Synthetic identities already exist outside this run; stopped before mutation.")

    rep = login(app, "riya@example.test")
    admin = login(app, "admin@example.test")
    path = f"/accounts/{account}"
    rows = []
    elapsed = []
    for i, person in enumerate(people):
        data = dict(person_id=person, ae_id=ae, outcome="meeting_booked" if i == 0 else "pricing_requested",
                    context="Synthetic handoff context for the Nunify acceptance exercise only.",
                    next_step="Synthetic acceptance review.")
        if i == 0:
            data["meeting_at"] = (datetime.now(timezone.utc) + timedelta(days=4)).strftime("%Y-%m-%dT12:00")
        with closing(connect(database, read_only=True)) as db:
            row = checkpoint(db, person)
        start = time.monotonic()
        if row is None:
            app.config["HUBSPOT_DELIVERY_PROVIDER"] = LoseAcceptedNoteResponse(provider) if i == 1 else provider
            post(rep, path, path + "/handoffs", data)
            app.config["HUBSPOT_DELIVERY_PROVIDER"] = provider
        with closing(connect(database, read_only=True)) as db:
            row = checkpoint(db, person)
        require(row is not None, "The SDR form did not create a delivery.")
        if row["hubspot_status"] != "pushed" and (submitted or i == 1):
            if row["lease_until"]:
                until = datetime.fromisoformat(row["lease_until"])
                while datetime.now(timezone.utc) < until:
                    remaining = (until - datetime.now(timezone.utc)).total_seconds()
                    time.sleep(max(0, min(remaining + 0.1, 15)))
            detail = "/handoffs/" + str(row["handoff_id"])
            post(admin, detail, detail + "/hubspot/retry", {})
        with closing(connect(database, read_only=True)) as db:
            row = dict(checkpoint(db, person))
            row["account_id"] = account
            row["booked_at"] = db.execute("SELECT meeting_at FROM handoffs WHERE person_id=?", (person,)).fetchone()[0]
        require(row["hubspot_status"] == "pushed", f"Delivery {i+1} stopped: {row['error_code']} ({row['error_message']})")
        elapsed.append(round(time.monotonic() - start, 3))
        # A repeated SDR submission for the same person must not create another remote object.
        post(rep, path, path + "/handoffs", data)
        rows.append(row)
    for delay in (0, 2, 5, 10):
        time.sleep(delay)
        try:
            verify_remote(provider, key, rows, domain, company, full_attribution)
            break
        except CheckFailed:
            if delay == 10:
                raise
    with closing(connect(database, read_only=True)) as db:
        require(db.execute("SELECT COUNT(*) FROM handoffs").fetchone()[0] == 2, "Repeated SDR form created a handoff.")
        require(db.execute("SELECT stage FROM account_work WHERE account_id=?", (account,)).fetchone()[0] == "handed_off",
                "Local account did not advance to Handed off.")
        require([r[0] for r in db.execute("SELECT outreach_status FROM people ORDER BY id")] == ["handed_off"] * 2,
                "Local people did not advance to Handed off.")
    print(json.dumps({"portal":PORTAL, "run":identifier, "outcomes":["pushed","pushed"],
                      "delivery_seconds_this_invocation":elapsed, "existing_open_deal_reused":True,
                      "checked_all_six_attribution_fields_on_both_objects":full_attribution,
                      "remote_records":{"companies":1,"contacts":2,"deals":1,"notes":2,"meetings":1},
                      "verified_ids":[{k:r[k] for k in PUBLIC_FIELDS} for r in rows]}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings-db", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--run-id", help="Fresh UUID for a new synthetic test. Reuse for recovery.")
    group.add_argument("--check-only", action="store_true")
    try:
        run(parser.parse_args())
    except (CheckFailed, HubSpotError, SafeHubSpotFailure) as exc:
        print("Verification stopped:", exc)
        sys.exit(1)
    except Exception as exc:
        print("Verification stopped unexpectedly:", type(exc).__name__)
        sys.exit(2)
