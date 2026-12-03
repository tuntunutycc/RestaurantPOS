"""Reports API: analytics and summaries."""

from datetime import date, datetime, timedelta
import calendar

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func
from sqlalchemy.orm import Session

from auth import require_roles
from database import get_db
from models import Category, MenuItem, Order, OrderItem, User
from routers.menu import ARCHIVED_CATEGORY_NAME
from rbac import (
    ROLE_ACCOUNT,
    ROLE_CASHIER,
    ROLE_ROOT,
    ROLE_ADMIN,
    ROLE_WAITER,
)
from schemas import (
    CancelledItemCountResponse,
    CancellationsSummaryResponse,
    CashierSalesPointResponse,
    CategorySalesPointResponse,
    DailySalesPointResponse,
    HourlySalesTrendResponse,
    ItemSalesDayPoint,
    ItemSalesResponse,
    ItemSalesRow,
    ItemSalesTrendResponse,
    MonthlySalesPointResponse,
    PromotedStaffSalesResponse,
    SalesPeriodReportResponse,
    StaffSalesPointResponse,
    TopSellingItemResponse,
    TodaySalesSummaryResponse,
)
from services.money import round_kyat, subtract_kyat, to_decimal
from services.payment_totals import (
    cash_part,
    kpay_part,
    mmqr_part,
    mobile_part,
    mobile_unspecified,
    summed,
)
from services.report_access import (
    ACCOUNT_ACCESS_DENIED_DETAIL,
    account_oldest_allowed_start,
    assert_report_date_range,
    paid_ledger_day_clause,
    paid_ledger_month_prefix_clause,
    paid_ledger_year_clause,
)
router = APIRouter(prefix="/api")
DELETED_ITEM_LABEL = "[Deleted Item]"
DELETED_CATEGORY_LABEL = "[Deleted Category]"


def _historical_item_name_expr():
    """Prefer sale-time snapshot; live MenuItem name is fallback for legacy rows."""
    return func.coalesce(
        OrderItem.menu_item_name_at_sale,
        MenuItem.name,
        DELETED_ITEM_LABEL,
    )


def _historical_category_name_expr():
    """Prefer sale-time snapshot; ignore system archive bucket as live category name."""
    return func.coalesce(
        OrderItem.category_name_at_sale,
        case((Category.name == ARCHIVED_CATEGORY_NAME, None), else_=Category.name),
        DELETED_CATEGORY_LABEL,
    )


_DASHBOARD_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_ACCOUNT]
_SUMMARY_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_ACCOUNT, ROLE_CASHIER]
_PAID_STATUSES = ("paid", "completed")


def _parse_sales_period_bounds(period: str, date_value: str) -> tuple[date, date, str]:
    """Return (start_date, end_date, normalized_date_echo) for daily/monthly."""
    normalized_period = (period or "").strip().lower()
    raw = (date_value or "").strip()
    if normalized_period == "daily":
        try:
            day = datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="date must be YYYY-MM-DD for period=daily",
            ) from exc
        return day, day, day.isoformat()
    if normalized_period == "monthly":
        try:
            parsed = datetime.strptime(raw, "%Y-%m")
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="date must be YYYY-MM for period=monthly",
            ) from exc
        year, month = parsed.year, parsed.month
        start = date(year, month, 1)
        last_day = calendar.monthrange(year, month)[1]
        end = date(year, month, last_day)
        return start, end, f"{year:04d}-{month:02d}"
    raise HTTPException(status_code=400, detail="period must be 'daily' or 'monthly'")


@router.get("/reports/sales", response_model=SalesPeriodReportResponse)
def get_sales_period_report(
    period: str = Query(..., description="daily or monthly"),
    report_date: str = Query(
        ...,
        alias="date",
        description="YYYY-MM-DD (daily) or YYYY-MM (monthly)",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """
    Aggregate paid-order sales for one day or one calendar month.
    subtotal_revenue is tax-exclusive (grand_total − tax); grand_total_revenue is tax-inclusive.
    """
    start_day, end_day, date_echo = _parse_sales_period_bounds(period, report_date)
    assert_report_date_range(current_user, start_day, end_day)

    cash_expr = summed(cash_part())
    kpay_expr = summed(kpay_part())
    mmqr_expr = summed(mmqr_part())
    mobile_expr = summed(mobile_part())
    tax_expr = func.coalesce(func.sum(func.coalesce(Order.tax_amount, 0.0)), 0.0)
    grand_expr = func.coalesce(func.sum(Order.total_amount), 0.0)

    row = (
        db.query(
            func.count(Order.id),
            grand_expr,
            tax_expr,
            cash_expr,
            mobile_expr,
            kpay_expr,
            mmqr_expr,
        )
        .filter(
            paid_ledger_day_clause(start_day, end_day),
            Order.status.in_(_PAID_STATUSES),
        )
        .one()
    )
    total_orders = int(row[0] or 0)
    grand_total = round_kyat(row[1])
    total_tax = round_kyat(row[2])
    total_cash = round_kyat(row[3])
    total_mobile = round_kyat(row[4])
    subtotal_revenue = subtract_kyat(grand_total, total_tax)

    return SalesPeriodReportResponse(
        period="monthly" if (period or "").strip().lower() == "monthly" else "daily",
        date=date_echo,
        total_orders=total_orders,
        subtotal_revenue=subtotal_revenue,
        total_tax=total_tax,
        grand_total_revenue=grand_total,
        total_cash=total_cash,
        total_kpay=round_kyat(row[5]),
        total_mmqr=round_kyat(row[6]),
        total_mobile=total_mobile,
    )


@router.get("/reports/summary/today", response_model=TodaySalesSummaryResponse)
def get_today_sales_summary(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_SUMMARY_ROLES)),
):
    """
    Return today's sales summary:
    - total_sales
    - total_orders
    - average_order_value
    """
    from services.voucher import voucher_date_for

    # Ledger day = Myanmar voucher date at checkout (not UTC created_at).
    today_voucher = voucher_date_for()

    q = db.query(
        func.coalesce(func.sum(Order.total_amount), 0.0),
        func.count(Order.id),
        func.coalesce(func.sum(func.coalesce(Order.tax_amount, 0.0)), 0.0),
    ).filter(
        Order.voucher_date == today_voucher,
        Order.status.in_(("paid", "completed")),
    )
    if current_user.role == ROLE_CASHIER:
        q = q.filter(Order.checked_out_by_id == current_user.id)

    total_sales, total_orders, total_tax = q.one()

    total_sales = round_kyat(total_sales)
    total_orders = int(total_orders or 0)
    total_tax = round_kyat(total_tax)
    subtotal_revenue = subtract_kyat(total_sales, total_tax)
    average_order_value = (
        round_kyat(to_decimal(total_sales) / total_orders) if total_orders > 0 else 0.0
    )

    return TodaySalesSummaryResponse(
        total_sales=total_sales,
        total_orders=total_orders,
        average_order_value=average_order_value,
        subtotal_revenue=subtotal_revenue,
        total_tax=total_tax,
        grand_total_revenue=total_sales,
    )


@router.get("/reports/top-items", response_model=list[TopSellingItemResponse])
def get_top_selling_items_today(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """Return today's top 5 selling items by quantity (paid/completed orders only)."""
    from services.voucher import voucher_date_for

    today_voucher = voucher_date_for()

    rows = (
        db.query(
            OrderItem.menu_item_id,
            _historical_item_name_expr().label("menu_item_name"),
            func.coalesce(func.sum(OrderItem.quantity), 0).label("quantity_sold"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .join(MenuItem, MenuItem.id == OrderItem.menu_item_id, isouter=True)
        .filter(
            Order.voucher_date == today_voucher,
            Order.status.in_(("paid", "completed")),
            OrderItem.item_status != "cancelled",
        )
        .group_by(OrderItem.menu_item_id, _historical_item_name_expr())
        .order_by(func.sum(OrderItem.quantity).desc())
        .limit(5)
        .all()
    )

    return [
        TopSellingItemResponse(
            item_name=str(row.menu_item_name or ""),
            quantity_sold=int(row.quantity_sold or 0),
        )
        for row in rows
    ]


@router.get("/reports/item-sales", response_model=ItemSalesResponse)
def get_item_sales_for_day(
    period: str = Query("daily", description="daily or monthly"),
    report_date: str = Query(
        ...,
        alias="date",
        description="YYYY-MM-DD (daily) or YYYY-MM (monthly)",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """All items sold for a day or month: quantity + revenue (paid; cancelled lines out).

    Day/month boundaries use Myanmar voucher ledger dates (``Order.voucher_date``).
    """
    start_day, end_day, date_echo = _parse_sales_period_bounds(period, report_date)
    assert_report_date_range(current_user, start_day, end_day)
    normalized_period = "monthly" if (period or "").strip().lower() == "monthly" else "daily"

    rows = (
        db.query(
            OrderItem.menu_item_id,
            _historical_item_name_expr().label("menu_item_name"),
            func.coalesce(func.sum(OrderItem.quantity), 0).label("quantity_sold"),
            func.coalesce(func.sum(OrderItem.subtotal), 0.0).label("revenue"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .join(MenuItem, MenuItem.id == OrderItem.menu_item_id, isouter=True)
        .filter(
            paid_ledger_day_clause(start_day, end_day),
            Order.status.in_(_PAID_STATUSES),
            OrderItem.item_status != "cancelled",
        )
        .group_by(OrderItem.menu_item_id, _historical_item_name_expr())
        .order_by(func.sum(OrderItem.quantity).desc(), _historical_item_name_expr().asc())
        .all()
    )
    return ItemSalesResponse(
        period=normalized_period,
        date=date_echo,
        items=[
            ItemSalesRow(
                menu_item_id=int(row.menu_item_id or 0),
                item_name=str(row.menu_item_name or DELETED_ITEM_LABEL),
                quantity_sold=int(row.quantity_sold or 0),
                revenue=round_kyat(row.revenue),
            )
            for row in rows
        ],
    )


@router.get("/reports/item-sales/trend", response_model=ItemSalesTrendResponse)
def get_item_sales_trend(
    menu_item_id: int = Query(..., ge=1),
    from_date: str = Query(..., description="YYYY-MM-DD"),
    to_date: str = Query(..., description="YYYY-MM-DD"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """Day-by-day quantity + revenue for one menu item."""
    try:
        start_day = datetime.strptime(from_date.strip(), "%Y-%m-%d").date()
        end_day = datetime.strptime(to_date.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail="from_date/to_date must be YYYY-MM-DD") from None
    if end_day < start_day:
        raise HTTPException(status_code=422, detail="to_date must be on or after from_date") from None
    assert_report_date_range(current_user, start_day, end_day)
    ledger = paid_ledger_day_clause(start_day, end_day)

    name_row = (
        db.query(_historical_item_name_expr().label("menu_item_name"))
        .select_from(OrderItem)
        .join(Order, Order.id == OrderItem.order_id)
        .join(MenuItem, MenuItem.id == OrderItem.menu_item_id, isouter=True)
        .filter(
            OrderItem.menu_item_id == menu_item_id,
            ledger,
            Order.status.in_(_PAID_STATUSES),
            OrderItem.item_status != "cancelled",
        )
        .order_by(Order.voucher_date.desc(), Order.id.desc())
        .first()
    )
    live = db.query(MenuItem).filter(MenuItem.id == menu_item_id).first()
    item_name = (
        str(name_row.menu_item_name)
        if name_row and name_row.menu_item_name
        else (live.name if live else DELETED_ITEM_LABEL)
    )

    day_expr = Order.voucher_date
    rows = (
        db.query(
            day_expr.label("sale_day"),
            func.coalesce(func.sum(OrderItem.quantity), 0).label("quantity_sold"),
            func.coalesce(func.sum(OrderItem.subtotal), 0.0).label("revenue"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .filter(
            OrderItem.menu_item_id == menu_item_id,
            ledger,
            Order.status.in_(_PAID_STATUSES),
            OrderItem.item_status != "cancelled",
            Order.voucher_date.isnot(None),
        )
        .group_by(day_expr)
        .order_by(day_expr.asc())
        .all()
    )
    by_day = {}
    for row in rows:
        raw = str(row.sale_day or "")
        if len(raw) == 8 and raw.isdigit():
            key = f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
        else:
            key = raw
        by_day[key] = ItemSalesDayPoint(
            date=key,
            quantity_sold=int(row.quantity_sold or 0),
            revenue=round_kyat(row.revenue),
        )
    days: list[ItemSalesDayPoint] = []
    cursor = start_day
    while cursor <= end_day:
        key = cursor.isoformat()
        days.append(
            by_day.get(key)
            or ItemSalesDayPoint(date=key, quantity_sold=0, revenue=0.0)
        )
        cursor += timedelta(days=1)

    return ItemSalesTrendResponse(
        menu_item_id=menu_item_id,
        item_name=item_name,
        from_date=start_day.isoformat(),
        to_date=end_day.isoformat(),
        days=days,
    )


@router.get("/reports/hourly-trend", response_model=list[HourlySalesTrendResponse])
def get_hourly_sales_trend_today(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """Return today's hourly sales totals from paid/completed orders (Myanmar ledger day).

    Which orders belong to today follows ``voucher_date`` (Myanmar checkout day).
    The hour is the Myanmar hour of ``paid_at`` (naive UTC checkout instant), so
    the bar matches the cash taken in that hour. Bills paid before ``paid_at``
    existed fall back to ``created_at``.
    """
    from decimal import Decimal

    from services.voucher import VOUCHER_UTC_OFFSET, voucher_date_for

    today_voucher = voucher_date_for()
    rows = (
        db.query(Order.paid_at, Order.created_at, Order.total_amount)
        .filter(
            Order.voucher_date == today_voucher,
            Order.status.in_(("paid", "completed")),
        )
        .all()
    )

    totals = [Decimal("0")] * 24
    for paid_at, created_at, total_amount in rows:
        moment = paid_at or created_at
        if moment is None:
            continue
        local_hour = (moment + VOUCHER_UTC_OFFSET).hour
        totals[local_hour] += to_decimal(total_amount)

    return [
        HourlySalesTrendResponse(hour=f"{hour:02d}:00", total=round_kyat(amount))
        for hour, amount in enumerate(totals)
    ]


@router.get("/reports/daily-sales", response_model=list[DailySalesPointResponse])
def get_daily_sales_history(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """
    Return daily sales totals for a date range (Myanmar voucher ledger days).
    Defaults to last 30 Myanmar days (inclusive) when query params are not provided.
    """
    from services.myanmar_time import myanmar_calendar_date

    today = myanmar_calendar_date()
    effective_end = end_date or today
    effective_start = start_date or (effective_end - timedelta(days=29))
    assert_report_date_range(current_user, effective_start, effective_end)

    rows = (
        db.query(
            Order.voucher_date.label("day_date"),
            func.coalesce(func.sum(Order.total_amount), 0.0).label("total"),
        )
        .filter(
            paid_ledger_day_clause(effective_start, effective_end),
            Order.status.in_(("paid", "completed")),
            Order.voucher_date.isnot(None),
        )
        .group_by(Order.voucher_date)
        .order_by(Order.voucher_date.asc())
        .all()
    )

    out: list[DailySalesPointResponse] = []
    for row in rows:
        raw = str(row.day_date or "")
        if len(raw) == 8 and raw.isdigit():
            day_label = f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
        else:
            day_label = raw
        out.append(
            DailySalesPointResponse(
                date=day_label,
                total=round_kyat(row.total),
            )
        )
    return out


@router.get("/reports/monthly-sales", response_model=list[MonthlySalesPointResponse])
def get_monthly_sales_history(
    year: int | None = Query(default=None, ge=2000, le=2100),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """
    Return monthly sales totals for a given Myanmar calendar year.
    Defaults to the current Myanmar year when year is not provided.
    """
    from services.myanmar_time import myanmar_calendar_date

    target_year = year or myanmar_calendar_date().year
    if current_user.role == ROLE_ACCOUNT:
        oldest = account_oldest_allowed_start()
        if date(target_year, 12, 31) < oldest:
            raise HTTPException(status_code=400, detail=ACCOUNT_ACCESS_DENIED_DETAIL)

    # voucher_date is YYYYMMDD — month = characters 5-6.
    month_expr = func.substr(Order.voucher_date, 5, 2)
    rows = (
        db.query(
            month_expr.label("month_num"),
            func.coalesce(func.sum(Order.total_amount), 0.0).label("total"),
        )
        .filter(
            paid_ledger_year_clause(target_year),
            Order.status.in_(("paid", "completed")),
            Order.voucher_date.isnot(None),
        )
        .group_by(month_expr)
        .order_by(month_expr.asc())
        .all()
    )

    return [
        MonthlySalesPointResponse(
            month=calendar.month_abbr[int(row.month_num)],
            total=round_kyat(row.total),
        )
        for row in rows
    ]


@router.get("/reports/category-sales", response_model=list[CategorySalesPointResponse])
def get_category_sales_breakdown(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """
    Return category-level sales totals for the current Myanmar calendar month.
    Includes paid/completed orders only.
    """
    from services.myanmar_time import myanmar_calendar_date

    mm = myanmar_calendar_date()
    category_name = _historical_category_name_expr()
    rows = (
        db.query(
            category_name.label("category_name"),
            func.coalesce(func.sum(OrderItem.subtotal), 0.0).label("total_sales"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .join(MenuItem, MenuItem.id == OrderItem.menu_item_id, isouter=True)
        .join(Category, Category.id == MenuItem.category_id, isouter=True)
        .filter(
            paid_ledger_month_prefix_clause(mm.year, mm.month),
            Order.status.in_(("paid", "completed")),
            OrderItem.item_status != "cancelled",
        )
        .group_by(category_name)
        .order_by(func.sum(OrderItem.subtotal).desc())
        .all()
    )

    return [
        CategorySalesPointResponse(
            category_name=str(row.category_name or "Uncategorized"),
            total_sales=round_kyat(row.total_sales),
        )
        for row in rows
    ]


@router.get("/reports/cancellations", response_model=CancellationsSummaryResponse)
def get_cancellations_summary(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_DASHBOARD_ROLES)),
):
    """
    Return cancellation analytics:
    - total_cancelled_items (summed by quantity)
    - total_lost_revenue (summed by subtotal)
    - top_cancelled_items (highest cancelled quantities by item)
    """
    total_cancelled_items, total_lost_revenue = (
        db.query(
            func.coalesce(func.sum(OrderItem.quantity), 0),
            func.coalesce(func.sum(OrderItem.subtotal), 0.0),
        )
        .filter(OrderItem.item_status == "cancelled")
        .one()
    )

    item_name = _historical_item_name_expr()
    top_rows = (
        db.query(
            item_name.label("item_name"),
            func.coalesce(func.sum(OrderItem.quantity), 0).label("cancel_count"),
        )
        .join(MenuItem, MenuItem.id == OrderItem.menu_item_id, isouter=True)
        .filter(OrderItem.item_status == "cancelled")
        .group_by(item_name)
        .order_by(func.sum(OrderItem.quantity).desc())
        .limit(5)
        .all()
    )

    return CancellationsSummaryResponse(
        total_cancelled_items=int(total_cancelled_items or 0),
        total_lost_revenue=round_kyat(total_lost_revenue),
        top_cancelled_items=[
            CancelledItemCountResponse(
                item_name=str(row.item_name or ""),
                count=int(row.cancel_count or 0),
            )
            for row in top_rows
        ],
    )


_STAFF_REPORT_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_ACCOUNT]
_ORDER_STAFF_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_WAITER]


@router.get("/reports/sales/by-cashier", response_model=list[CashierSalesPointResponse])
def get_sales_by_cashier(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_STAFF_REPORT_ROLES)),
):
    """Per-cashier checkout totals split by Cash / KPay / MMQR.

    A cashier is the login account that confirmed the payment
    (Order.checked_out_by_id). See specs/feature-payment-kpay-mmqr.
    """
    from services.myanmar_time import myanmar_calendar_date

    today = myanmar_calendar_date()
    effective_end = end_date or today
    effective_start = start_date or effective_end
    assert_report_date_range(current_user, effective_start, effective_end)

    q = (
        db.query(
            User.id.label("user_id"),
            User.username.label("username"),
            User.role.label("role"),
            func.coalesce(func.sum(Order.total_amount), 0.0).label("total_sales"),
            func.count(Order.id).label("order_count"),
            summed(cash_part()).label("cash"),
            summed(kpay_part()).label("kpay"),
            summed(mmqr_part()).label("mmqr"),
            summed(mobile_part()).label("mobile"),
        )
        .join(Order, Order.checked_out_by_id == User.id)
        .filter(
            paid_ledger_day_clause(effective_start, effective_end),
            Order.status.in_(("paid", "completed")),
            User.is_deleted.is_(False),
        )
        .group_by(User.id, User.username, User.role)
        .order_by(func.sum(Order.total_amount).desc())
    )

    rows = q.all()
    return [
        CashierSalesPointResponse(
            user_id=int(row.user_id),
            username=str(row.username),
            role=str(row.role),
            total_sales=round_kyat(row.total_sales),
            order_count=int(row.order_count or 0),
            cash=round_kyat(row.cash),
            kpay=round_kyat(row.kpay),
            mmqr=round_kyat(row.mmqr),
            mobile_unspecified=mobile_unspecified(row.mobile, row.kpay, row.mmqr),
        )
        for row in rows
    ]


@router.get("/reports/sales/by-order-staff", response_model=list[StaffSalesPointResponse])
def get_sales_by_order_staff(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_ORDER_STAFF_ROLES)),
):
    """Per-staff order item sales (uses OrderItem.created_by_id)."""
    from services.myanmar_time import myanmar_calendar_date

    today = myanmar_calendar_date()
    effective_end = end_date or today
    effective_start = start_date or effective_end
    if current_user.role == ROLE_ACCOUNT:
        raise HTTPException(status_code=403, detail="Account role cannot view staff order breakdown")
    assert_report_date_range(current_user, effective_start, effective_end)

    q = (
        db.query(
            User.id.label("user_id"),
            User.username.label("username"),
            User.role.label("role"),
            func.coalesce(func.sum(OrderItem.subtotal), 0.0).label("total_sales"),
            func.count(OrderItem.id).label("order_count"),
        )
        .join(OrderItem, OrderItem.created_by_id == User.id)
        .join(Order, Order.id == OrderItem.order_id)
        .filter(
            paid_ledger_day_clause(effective_start, effective_end),
            Order.status.in_(("paid", "completed")),
            OrderItem.item_status != "cancelled",
            User.is_deleted.is_(False),
        )
        .group_by(User.id, User.username, User.role)
        .order_by(func.sum(OrderItem.subtotal).desc())
    )
    if current_user.role == ROLE_WAITER:
        q = q.filter(User.id == current_user.id)

    rows = q.all()
    return [
        StaffSalesPointResponse(
            user_id=int(row.user_id),
            username=str(row.username),
            role=str(row.role),
            total_sales=round_kyat(row.total_sales),
            order_count=int(row.order_count or 0),
        )
        for row in rows
    ]


_PROMOTED_REPORT_ROLES = [ROLE_ROOT, ROLE_ADMIN, ROLE_WAITER]


@router.get("/reports/sales/promoted-by-waiter", response_model=list[PromotedStaffSalesResponse])
def get_promoted_sales_by_waiter(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(_PROMOTED_REPORT_ROLES)),
):
    """Per-staff promoted menu item sales (OrderItem lines for MenuItem.is_promoted)."""
    from services.myanmar_time import myanmar_calendar_date

    today = myanmar_calendar_date()
    effective_end = end_date or today
    effective_start = start_date or effective_end
    assert_report_date_range(current_user, effective_start, effective_end)

    q = (
        db.query(
            User.id.label("user_id"),
            User.username.label("username"),
            User.role.label("role"),
            func.coalesce(func.sum(OrderItem.subtotal), 0.0).label("total_sales"),
            func.coalesce(func.sum(OrderItem.quantity), 0).label("quantity"),
            func.count(OrderItem.id).label("line_count"),
        )
        .join(OrderItem, OrderItem.created_by_id == User.id)
        .join(Order, Order.id == OrderItem.order_id)
        .join(MenuItem, MenuItem.id == OrderItem.menu_item_id)
        .filter(
            MenuItem.is_promoted.is_(True),
            paid_ledger_day_clause(effective_start, effective_end),
            Order.status.in_(("paid", "completed")),
            OrderItem.item_status != "cancelled",
            User.is_deleted.is_(False),
        )
        .group_by(User.id, User.username, User.role)
        .order_by(func.sum(OrderItem.subtotal).desc())
    )
    if current_user.role == ROLE_WAITER:
        q = q.filter(User.id == current_user.id)

    rows = q.all()
    return [
        PromotedStaffSalesResponse(
            user_id=int(row.user_id),
            username=str(row.username),
            role=str(row.role),
            total_sales=round_kyat(row.total_sales),
            quantity=int(row.quantity or 0),
            line_count=int(row.line_count or 0),
        )
        for row in rows
    ]
