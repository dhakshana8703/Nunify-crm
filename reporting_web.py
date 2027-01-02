"""Admin-only Overview reporting screen and audited CSV exports (R5-05)."""

from flask import Blueprint, Response, abort, render_template, request

from account_export_ops import _csv_cell
from account_facts_store import crm_business_day
from crm_core.reporting import (
    BREAKDOWN_KEYS,
    BREAKDOWN_LABELS,
    EXPORT_TABLES,
    FUNNEL_STAGES,
    PENDING_DECISIONS,
    SOURCE_OVERLAP_NOTICE,
    csv_decimal,
    csv_percent,
    export_audit_details,
    format_decimal,
    format_money,
    format_percent,
    render_csv,
    rolling_windows,
    validate_breakdown,
    validate_date_range,
)
from growth_ops import admin
from reporting_store import SqlReportingStore
from workflow_store import transaction
from workflow_web import db, now


bp = Blueprint("reporting", __name__)


def _parse_filters(source_args):
    try:
        breakdown = validate_breakdown(source_args.get("breakdown"))
        start_date, end_date = validate_date_range(
            source_args.get("start_date"),
            source_args.get("end_date"),
        )
    except ValueError as error:
        abort(400, str(error))
    return breakdown, start_date, end_date


def _export_payload(store, table_name, *, breakdown, start_date, end_date, windows):
    if table_name == "funnel":
        rows = store.funnel_rows(breakdown, start_date=start_date, end_date=end_date)
        conv_headers = [
            f"{FUNNEL_STAGES[i - 1]}_to_{FUNNEL_STAGES[i]}"
            for i in range(1, len(FUNNEL_STAGES))
        ]
        headers = (
            BREAKDOWN_LABELS[breakdown],
            *FUNNEL_STAGES,
            *conv_headers,
            "Credits spent",
            "Credits per positive",
            "Contacts touched",
            "Positives per 100 touched",
            "HubSpot pipeline (by currency)",
            "HubSpot won (by currency)",
        )
        data = [
            (
                row["label"],
                *(row["stage_counts"][s] for s in FUNNEL_STAGES),
                *(csv_percent(row["conversions"][key]) for key in conv_headers),
                csv_decimal(row["credits"]),
                csv_decimal(row["credits_per_positive"]),
                row["contacts_touched"],
                csv_decimal(row["positives_per_100"]),
                row["pipeline_csv"],
                row["won_csv"],
            )
            for row in rows
        ]
        return f"nunify-funnel-{breakdown}.csv", headers, data
    if table_name == "reps":
        rows = store.rep_summary_rows(windows, start_date=start_date, end_date=end_date)
        headers = (
            "Rep",
            "Accounts owned",
            "Touches (7d)",
            "Touches (30d)",
            "Replies",
            "Positives",
            "Handoffs",
            "Won",
            "Credits used",
        )
        data = [
            (
                row["rep_name"],
                row["accounts_owned"],
                row["touches_7d"],
                row["touches_30d"],
                row["replies"],
                row["positives"],
                row["handoffs"],
                row["won"],
                csv_decimal(row["credits"]),
            )
            for row in rows
        ]
        return "nunify-rep-summary.csv", headers, data
    if table_name == "source_overlap":
        rows = store.source_overlap_rows(start_date=start_date, end_date=end_date)
        headers = ("Source", "Accounts", "Positives", "Credits", "Credits per positive")
        data = [
            (
                row["source_name"],
                row["accounts"],
                row["positives"],
                csv_decimal(row["credits"]),
                csv_decimal(row["credits_per_positive"]),
            )
            for row in rows
        ]
        return "nunify-source-overlap.csv", headers, data
    if table_name == "currency_totals":
        rows = store.deal_currency_rows(start_date=start_date, end_date=end_date)
        headers = (
            "Currency",
            "Pipeline value (open)",
            "Pipeline deals",
            "Won value",
            "Won deals",
            "Missing amounts",
            "Invalid amounts",
        )
        data = [
            (
                row["currency"],
                csv_decimal(row["pipeline_total"]),
                row["pipeline_count"],
                csv_decimal(row["won_total"]),
                row["won_count"],
                row["missing_amount_count"],
                row["invalid_amount_count"],
            )
            for row in rows
        ]
        return "nunify-hubspot-currency-totals.csv", headers, data
    if table_name == "campaigns":
        rows = store.campaign_member_summary(start_date=start_date, end_date=end_date)
        headers = (
            "Campaign",
            "Play",
            "Channel",
            "Status",
            "Unique members",
            "Unique sent",
            "Unique replies",
            "Reply rate (of sent)",
            "Unique positives (post-enrollment)",
            "Positive rate (of sent)",
            "Unique bounces",
            "Unique unsubscribed",
        )
        data = [
            (
                row["name"],
                row["play_name"],
                row["channel"],
                row["status"],
                row["members"],
                row["sent"],
                row["replies"],
                csv_percent(row["reply_rate"]),
                row["positives"],
                csv_percent(row["positive_rate"]),
                row["bounces"],
                row["unsubscribed"],
            )
            for row in rows
        ]
        return "nunify-campaign-summary.csv", headers, data
    abort(404)


@bp.get("/overview", endpoint="overview")
def overview():
    admin()
    breakdown, start_date, end_date = _parse_filters(request.args)
    store = SqlReportingStore(db())
    today = crm_business_day(now())
    windows = rolling_windows(today)
    return render_template(
        "overview.html",
        business_today=today,
        windows=windows,
        breakdown=breakdown,
        breakdown_keys=BREAKDOWN_KEYS,
        breakdown_labels=BREAKDOWN_LABELS,
        funnel_stages=FUNNEL_STAGES,
        start_date=start_date.isoformat() if start_date else "",
        end_date=end_date.isoformat() if end_date else "",
        funnel_rows=store.funnel_rows(breakdown, start_date=start_date, end_date=end_date),
        rep_rows=store.rep_summary_rows(windows, start_date=start_date, end_date=end_date),
        credits=store.credit_summary(start_date=start_date, end_date=end_date),
        currency_rows=store.deal_currency_rows(start_date=start_date, end_date=end_date),
        campaigns=store.campaign_member_summary(start_date=start_date, end_date=end_date),
        sources=store.source_overlap_rows(start_date=start_date, end_date=end_date),
        pending_review=store.pending_review_summary(),
        source_overlap_notice=SOURCE_OVERLAP_NOTICE,
        pending_decisions=PENDING_DECISIONS,
        format_decimal=format_decimal,
        format_money=format_money,
        format_percent=format_percent,
    )


@bp.post("/overview/export/<table_name>", endpoint="export_table")
def export_table(table_name):
    if table_name not in EXPORT_TABLES:
        abort(404)
    connection = db()
    store = SqlReportingStore(connection)
    today = crm_business_day(now())
    windows = rolling_windows(today)
    with transaction(connection):
        user = admin(connection=connection)
        breakdown, start_date, end_date = _parse_filters(request.form)
        filename, headers, rows = _export_payload(
            store,
            table_name,
            breakdown=breakdown,
            start_date=start_date,
            end_date=end_date,
            windows=windows,
        )
        payload = render_csv(headers, rows, _csv_cell)
        store.audit(
            user["id"],
            "overview_report_export",
            export_audit_details(
                table_name,
                len(rows),
                breakdown=breakdown if table_name == "funnel" else None,
                start_date=start_date,
                end_date=end_date,
            ),
            now(),
        )
    return Response(
        payload,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
