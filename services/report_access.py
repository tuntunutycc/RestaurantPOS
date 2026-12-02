"""Report access helpers: date-range policy and role checks."""

from datetime import date, datetime, time, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import and_, or_

from models import Order, User
from rbac import (
    ACCOUNT_MAX_REPORT_DAYS,
    FULL_REPORT_ROLES,
    ROLE_ACCOUNT,
    ROLE_ADMIN,
    ROLE_CASHIER,
    ROLE_ROOT,
)

ACCOUNT_ACCESS_DENIED_DETAIL = (
    "Access denied. Accountant access is strictly limited to the last 90 days of financial data."
)


def account_oldest_allowed_start() -> date:
    """Earliest start_date (inclusive) for account role: Myanmar today minus (90 - 1) days."""
    from services.myanmar_time import myanmar_calendar_date

    return myanmar_calendar_date() - timedelta(days=ACCOUNT_MAX_REPORT_DAYS - 1)


def assert_report_date_range(user: User, start: date, end: date) -> None:
    if start > end:
        raise HTTPException(status_code=400, detail="start_date cannot be after end_date")
    if user.role == ROLE_ACCOUNT:
        span = (end - start).days + 1
        if span > ACCOUNT_MAX_REPORT_DAYS:
            raise HTTPException(status_code=400, detail=ACCOUNT_ACCESS_DENIED_DETAIL)
        oldest = account_oldest_allowed_start()
        if start < oldest:
            raise HTTPException(status_code=400, detail=ACCOUNT_ACCESS_DENIED_DETAIL)


def dt_range_for_dates(start: date, end: date) -> tuple[datetime, datetime]:
    """UTC-naive range covering Myanmar calendar dates ``start``..``end`` inclusive."""
    from services.myanmar_time import myanmar_day_bounds_utc

    start_dt, _ = myanmar_day_bounds_utc(start)
    _, end_dt = myanmar_day_bounds_utc(end)
    return start_dt, end_dt


def voucher_date_str(day: date) -> str:
    """``YYYYMMDD`` ledger key for a Myanmar calendar date."""
    return day.strftime("%Y%m%d")


def paid_ledger_day_clause(start: date, end: date) -> Any:
    """Filter paid money by Myanmar ``voucher_date`` (checkout day).

    Legacy paid rows without ``voucher_date`` fall back to ``created_at`` inside
    the same Myanmar day window so old history is not dropped.
    """
    vd_start = voucher_date_str(start)
    vd_end = voucher_date_str(end)
    start_dt, end_dt = dt_range_for_dates(start, end)
    return or_(
        and_(Order.voucher_date >= vd_start, Order.voucher_date <= vd_end),
        and_(
            Order.voucher_date.is_(None),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        ),
    )


def paid_ledger_month_prefix_clause(year: int, month: int) -> Any:
    """Filter paid money for one Myanmar calendar month (``YYYYMM``)."""
    prefix = f"{year:04d}{month:02d}"
    start = date(year, month, 1)
    if month == 12:
        end = date(year, 12, 31)
    else:
        end = date(year, month + 1, 1) - timedelta(days=1)
    start_dt, end_dt = dt_range_for_dates(start, end)
    return or_(
        Order.voucher_date.like(f"{prefix}%"),
        and_(
            Order.voucher_date.is_(None),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        ),
    )


def paid_ledger_year_clause(year: int) -> Any:
    """Filter paid money for one Myanmar calendar year."""
    start = date(year, 1, 1)
    end = date(year, 12, 31)
    start_dt, end_dt = dt_range_for_dates(start, end)
    return or_(
        Order.voucher_date.like(f"{year:04d}%"),
        and_(
            Order.voucher_date.is_(None),
            Order.created_at >= start_dt,
            Order.created_at < end_dt,
        ),
    )


def can_view_store_reports(user: User) -> bool:
    return user.role in FULL_REPORT_ROLES or user.role in (ROLE_ROOT, ROLE_ADMIN)


def can_view_staff_breakdown(user: User) -> bool:
    return user.role in (ROLE_ROOT, ROLE_ADMIN)


def can_view_all_waiter_sales(user: User) -> bool:
    return user.role in (ROLE_ROOT, ROLE_ADMIN)
