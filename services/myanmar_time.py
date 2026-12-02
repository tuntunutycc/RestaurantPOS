"""Myanmar calendar day helpers shared by vouchers, reports, and slip times.

DB timestamps are naive UTC. Ledger \"today\" and voucher dates use Myanmar
Standard Time (UTC+06:30), not UTC midnight.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone, tzinfo

from services.voucher import VOUCHER_UTC_OFFSET, voucher_date_for

MYANMAR_TZ: tzinfo = timezone(VOUCHER_UTC_OFFSET)


def myanmar_calendar_date(now_utc: datetime | None = None) -> date:
    """Calendar date in Myanmar for a naive/aware UTC instant."""
    return datetime.strptime(voucher_date_for(now_utc), "%Y%m%d").date()


def myanmar_day_bounds_utc(day: date) -> tuple[datetime, datetime]:
    """UTC-naive [start, end) covering one Myanmar calendar ``day``.

    Myanmar midnight = UTC previous day 17:30.
    """
    start = datetime.combine(day, time.min) - VOUCHER_UTC_OFFSET
    end = start + timedelta(days=1)
    return start, end


def myanmar_today_bounds_utc(now_utc: datetime | None = None) -> tuple[datetime, datetime]:
    return myanmar_day_bounds_utc(myanmar_calendar_date(now_utc))
