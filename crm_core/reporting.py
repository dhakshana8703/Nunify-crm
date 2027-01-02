"""Pure reporting calculations, validation, and CSV shaping for R5-05."""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


FUNNEL_STAGES = (
    "discovered",
    "qualified",
    "enriched",
    "assigned",
    "working",
    "engaged",
    "positive",
    "handed_off",
    "won",
)
BREAKDOWN_KEYS = ("source", "organization_type", "platform", "play", "rep", "region")
BREAKDOWN_LABELS = {
    "source": "Source",
    "organization_type": "Account type",
    "platform": "Platform",
    "play": "Play",
    "rep": "Rep",
    "region": "Region",
}
EXPORT_TABLES = ("funnel", "reps", "campaigns", "source_overlap", "currency_totals")
UNKNOWN_CURRENCY = "Unknown"
SOURCE_OVERLAP_NOTICE = (
    "Each account appears once per source. An account can contribute to multiple "
    "source rows, including its credits and deal values."
)
PENDING_DECISIONS = (
    "Funnel counting: ever reached vs. current stage only.",
    "Date range: event date per metric vs. discovery cohort (note: period-based conversion can exceed 100%).",
    "Touches: whether automated sequencer emails count alongside manual calls, emails, and LinkedIn touches.",
    "Campaign rate denominator: unique sent members vs. total campaign members.",
    "Rep attribution: current account owner vs. rep who performed the activity or handoff.",
)
_PERCENT_QUANT = Decimal("0.1")
_MONEY_QUANT = Decimal("0.01")


def validate_breakdown(value: str | None) -> str:
    cleaned = (value or "source").strip().lower()
    if cleaned not in BREAKDOWN_KEYS:
        raise ValueError(f"Unsupported breakdown: {cleaned}")
    return cleaned


def validate_date_range(start_raw: str | None, end_raw: str | None) -> tuple[date | None, date | None]:
    start = _parse_iso_date(start_raw, "start date") if start_raw and start_raw.strip() else None
    end = _parse_iso_date(end_raw, "end date") if end_raw and end_raw.strip() else None
    if start is not None and end is not None and start > end:
        raise ValueError("Start date must be on or before end date.")
    return start, end


def _parse_iso_date(raw: str, label: str) -> date:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as error:
        raise ValueError(f"Enter a valid {label} (YYYY-MM-DD).") from error


def rolling_windows(today: date) -> dict[str, tuple[date, date]]:
    """Return inclusive 7-day and 30-day windows ending on the business date."""
    return {
        "last_7_days": (today - timedelta(days=6), today),
        "last_30_days": (today - timedelta(days=29), today),
    }


def safe_ratio(numerator: int | Decimal, denominator: int | Decimal) -> Decimal | None:
    """Return numerator / denominator as Decimal, or None when denominator <= 0."""
    denom = Decimal(str(denominator))
    if denom <= 0:
        return None
    return Decimal(str(numerator)) / denom


def stage_conversion(current_count: int, previous_count: int) -> Decimal | None:
    return safe_ratio(current_count, previous_count)


def credits_per_positive(credits: Decimal | int | str, positives: int) -> Decimal | None:
    return safe_ratio(Decimal(str(credits)), positives)


def positives_per_100(positives: int, contacts_touched: int) -> Decimal | None:
    ratio = safe_ratio(positives, contacts_touched)
    return None if ratio is None else ratio * Decimal(100)


def format_percent(ratio: Decimal | None) -> str:
    """Format ratio (0..1+) as a percentage string, or '-' when undefined."""
    if ratio is None:
        return "-"
    percent = (ratio * Decimal(100)).quantize(_PERCENT_QUANT, rounding=ROUND_HALF_UP)
    return f"{percent}%"


def csv_percent(ratio: Decimal | None) -> str:
    """Format ratio for CSV: blank when denominator is zero, never '0%'."""
    if ratio is None:
        return ""
    return format_percent(ratio)


def format_decimal(value: Decimal | None, places: int = 2) -> str:
    if value is None:
        return "-"
    quant = Decimal(1).scaleb(-places)
    return f"{Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP)}"


def csv_decimal(value: Decimal | None, places: int = 2) -> str:
    if value is None:
        return ""
    return format_decimal(value, places=places)


def parse_deal_amount(raw: object) -> tuple[Decimal | None, str]:
    """Parse TEXT amount strictly via Decimal. Returns (amount, status).

    status is one of: 'ok', 'missing', 'invalid'.
    """
    if raw is None:
        return None, "missing"
    if isinstance(raw, bool):
        return None, "invalid"
    text = str(raw).strip()
    if not text:
        return None, "missing"
    try:
        parsed = Decimal(text)
    except InvalidOperation:
        return None, "invalid"
    if not parsed.is_finite():
        return None, "invalid"
    return parsed, "ok"


def normalize_currency(raw: object) -> str:
    if not isinstance(raw, str):
        return UNKNOWN_CURRENCY
    cleaned = raw.strip().upper()
    return cleaned or UNKNOWN_CURRENCY


def aggregate_deal_values(rows) -> list[dict]:
    """Group HubSpot pipeline ('open') and won ('won') amounts by currency.

    Never converts or sums across currencies. Tracks missing/invalid amounts.
    """
    buckets: dict[str, dict] = {}
    for row in rows:
        outcome = (row["outcome"] or "").strip().lower()
        if outcome not in {"open", "won"}:
            continue
        currency = normalize_currency(row["currency"])
        bucket = buckets.setdefault(currency, {
            "currency": currency,
            "pipeline_total": Decimal("0"),
            "won_total": Decimal("0"),
            "pipeline_count": 0,
            "won_count": 0,
            "missing_amount_count": 0,
            "invalid_amount_count": 0,
        })
        if outcome == "open":
            bucket["pipeline_count"] += 1
        else:
            bucket["won_count"] += 1
        amount, status = parse_deal_amount(row["amount"])
        if status == "missing":
            bucket["missing_amount_count"] += 1
        elif status == "invalid":
            bucket["invalid_amount_count"] += 1
        elif outcome == "open":
            bucket["pipeline_total"] += amount
        else:
            bucket["won_total"] += amount
    return sorted(
        buckets.values(),
        key=lambda item: (item["currency"] == UNKNOWN_CURRENCY, item["currency"]),
    )


def format_money(value: Decimal) -> str:
    quantized = value.quantize(_MONEY_QUANT, rounding=ROUND_HALF_UP)
    return f"{quantized:,.2f}"


def format_currency_buckets(buckets: list[dict], field: str, *, csv_mode: bool = False) -> str:
    """Format per-currency totals without ever summing across currencies."""
    parts = []
    for bucket in buckets:
        count_field = "pipeline_count" if field == "pipeline_total" else "won_count"
        if int(bucket.get(count_field) or 0) <= 0:
            continue
        amount = Decimal(str(bucket.get(field) or "0"))
        parts.append(f"{bucket['currency']} {format_money(amount)}")
    if not parts:
        return "" if csv_mode else "-"
    return "; ".join(parts)


def summarize_funnel_row(
    label: str,
    stage_counts: dict[str, int],
    *,
    credits: Decimal,
    positives: int,
    contacts_touched: int,
    deal_rows,
) -> dict:
    """Build one funnel breakdown row with stage conversions and per-currency deal values."""
    counts = {stage: int(stage_counts.get(stage, 0)) for stage in FUNNEL_STAGES}
    conversions = {}
    prev_stage = None
    for stage in FUNNEL_STAGES:
        if prev_stage is not None:
            conversions[f"{prev_stage}_to_{stage}"] = stage_conversion(counts[stage], counts[prev_stage])
        prev_stage = stage
    deal_buckets = aggregate_deal_values(deal_rows)
    return {
        "label": label,
        "stage_counts": counts,
        "conversions": conversions,
        "credits": Decimal(str(credits)),
        "positives": int(positives),
        "credits_per_positive": credits_per_positive(credits, positives),
        "contacts_touched": int(contacts_touched),
        "positives_per_100": positives_per_100(positives, contacts_touched),
        "deal_buckets": deal_buckets,
        "pipeline_summary": format_currency_buckets(deal_buckets, "pipeline_total"),
        "won_summary": format_currency_buckets(deal_buckets, "won_total"),
        "pipeline_csv": format_currency_buckets(deal_buckets, "pipeline_total", csv_mode=True),
        "won_csv": format_currency_buckets(deal_buckets, "won_total", csv_mode=True),
    }


def render_csv(headers, rows, cell_sanitizer) -> str:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow([cell_sanitizer(h) for h in headers])
    for row in rows:
        writer.writerow([cell_sanitizer(value) for value in row])
    return buffer.getvalue()


def export_audit_details(
    table_name: str,
    row_count: int,
    *,
    breakdown: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict:
    details = {
        "scope": "all",
        "table": table_name,
        "rows": row_count,
    }
    if breakdown:
        details["breakdown"] = breakdown
    if start_date is not None:
        details["start_date"] = start_date.isoformat()
    if end_date is not None:
        details["end_date"] = end_date.isoformat()
    return details
