"""Format datetimes for printed kitchen / receipt slips.

Order timestamps in the DB are stored as naive UTC (``datetime.utcnow`` defaults).
Slips show Myanmar Standard Time (UTC+06:30), matching voucher calendar days —
not the host OS timezone (which made print-test times look \"wrong\" on UTC servers).
"""

from __future__ import annotations

from datetime import datetime, timezone, tzinfo

from services.myanmar_time import MYANMAR_TZ


def format_slip_datetime(
    value: datetime | None,
    *,
    local_tz: tzinfo | None = None,
) -> str | None:
    """Return ``YYYY-MM-DD HH:MM:SS`` in Myanmar time (or ``local_tz`` in tests)."""
    if value is None:
        return None
    if not isinstance(value, datetime):
        return str(value)
    if value.tzinfo is None:
        # Naive values in this app are UTC (SQLAlchemy ``default=datetime.utcnow``).
        aware = value.replace(tzinfo=timezone.utc)
    else:
        aware = value
    target = local_tz if local_tz is not None else MYANMAR_TZ
    local = aware.astimezone(target)
    return local.strftime("%Y-%m-%d %H:%M:%S")
