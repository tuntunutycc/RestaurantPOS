"""Printed slip times use the computer local timezone (not raw UTC)."""

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from services.slip_time import format_slip_datetime


def test_naive_utc_converts_to_myanmar_local():
    # 03:30 UTC → 10:00 in Asia/Yangon (UTC+06:30)
    utc_naive = datetime(2026, 11, 25, 3, 30, 0)
    assert (
        format_slip_datetime(utc_naive, local_tz=ZoneInfo("Asia/Yangon"))
        == "2026-11-25 10:00:00"
    )


def test_aware_utc_converts_to_myanmar_local():
    value = datetime(2026, 11, 25, 3, 30, 0, tzinfo=timezone.utc)
    assert (
        format_slip_datetime(value, local_tz=ZoneInfo("Asia/Yangon"))
        == "2026-11-25 10:00:00"
    )


def test_none_returns_none():
    assert format_slip_datetime(None) is None
