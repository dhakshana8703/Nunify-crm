"""Personal activity and handoff counts on the rep's calendar."""

from datetime import datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from crm_core.activity import REPLIES


class TodayCountStore(Protocol):
    def count_outbound_touches(self, user_id, start, observed): ...

    def count_inbound_replies(self, user_id, start, observed, outcomes): ...

    def count_requested_handoffs(self, user_id, start, observed): ...


def today_counters(store: TodayCountStore, sdr_id, timezone_name, observed):
    zone = ZoneInfo(timezone_name)
    day = observed.astimezone(zone).date()
    start_of_day = datetime.combine(day, time.min, zone)
    start_of_week = datetime.combine(day - timedelta(days=day.weekday()), time.min, zone)
    start_of_month = datetime.combine(day.replace(day=1), time.min, zone)
    return {
        "touches_today": store.count_outbound_touches(sdr_id, start_of_day, observed),
        "replies_this_week": store.count_inbound_replies(sdr_id, start_of_week, observed, sorted(REPLIES)),
        "positives_this_month": store.count_requested_handoffs(sdr_id, start_of_month, observed),
    }
