"""Format datetimes for printed kitchen / receipt slips.

Order timestamps in the DB are stored as naive UTC (``datetime.utcnow`` defaults).
Slips must show the POS machine's local wall clock so staff see the same time as
the computer clock.
"""

from __future__ import annotations

from datetime import datetime, timezone, tzinfo


def format_slip_datetime(
    value: datetime | None,
    *,
    local_tz: tzinfo | None = None,
) -> str | None:
    """Return ``YYYY-MM-DD HH:MM:SS`` in the host local timezone, or ``None``.

    ``local_tz`` is for tests; production callers omit it so the OS timezone is used.
    """
    if value is None:
        return None
    if not isinstance(value, datetime):
        return str(value)
    if value.tzinfo is None:
        # Naive values in this app are UTC (SQLAlchemy ``default=datetime.utcnow``).
        aware = value.replace(tzinfo=timezone.utc)
    else:
        aware = value
    local = aware.astimezone(local_tz) if local_tz is not None else aware.astimezone()
    return local.strftime("%Y-%m-%d %H:%M:%S")
