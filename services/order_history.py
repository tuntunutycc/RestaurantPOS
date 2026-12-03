"""Daily order history query + Excel (.xlsx) export (paid and/or cancelled)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from io import BytesIO
from typing import Iterable, Literal

from sqlalchemy import and_, exists, or_
from sqlalchemy.orm import Session, joinedload

from models import Order, OrderItem, User
from services.money import add_kyat, percent_of_kyat, round_kyat, to_decimal

_PAID_STATUSES = ("paid", "completed")
_CANCELLED_STATUSES = ("cancelled",)
DiscountFilter = Literal["all", "order", "item", "any"]
StatusFilter = Literal["paid", "cancelled", "all"]


def parse_history_date(raw: str) -> date:
    return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """UTC-naive [start, end) for one Myanmar calendar day (ledger aligned)."""
    from services.myanmar_time import myanmar_day_bounds_utc

    return myanmar_day_bounds_utc(day)


def _item_status(oi: OrderItem) -> str:
    return str(getattr(oi, "item_status", getattr(oi, "status", "pending")) or "pending").strip().lower()


def active_lines(order: Order) -> list[OrderItem]:
    return [
        oi
        for oi in (order.order_items or [])
        if _item_status(oi) != "cancelled"
    ]


def cancelled_lines(order: Order) -> list[OrderItem]:
    return [
        oi
        for oi in (order.order_items or [])
        if _item_status(oi) == "cancelled"
    ]


def order_cancel_scope(order: Order) -> str | None:
    """``full`` = whole bill cancelled; ``partial`` = paid bill with some voided lines."""
    status = str(getattr(order, "status", "") or "").strip().lower()
    voids = cancelled_lines(order)
    if status == "cancelled":
        return "full"
    if status in _PAID_STATUSES and voids:
        return "partial"
    return None


def cancelled_amount(order: Order) -> float:
    return add_kyat(*(getattr(oi, "subtotal", 0.0) or 0.0 for oi in cancelled_lines(order)))


def _lines_in_id_order(order: Order) -> list[OrderItem]:
    """Stable bill order so staff can see kept + voided lines together."""
    return sorted(
        list(order.order_items or []),
        key=lambda oi: int(getattr(oi, "id", 0) or 0),
    )


def history_lines_for_order(
    order: Order, *, list_status: StatusFilter = "paid"
) -> list[OrderItem]:
    """Lines shown for a history list mode.

    - Fully cancelled bills: cancelled lines (all voided).
    - Partial cancel (paid + some voids): **all** lines (kept + voided) so Admin
      can see which item(s) the cashier cancelled — paid, cancelled, and all filters.
    - Paid with no voids: active lines only.
    """
    normalized = (list_status or "paid").strip().lower() or "paid"
    status = str(getattr(order, "status", "") or "").strip().lower()
    voids = cancelled_lines(order)

    if status == "cancelled":
        return voids or _lines_in_id_order(order)

    # Paid / completed with partial voids → show full line list on every filter.
    if voids:
        return _lines_in_id_order(order)

    if normalized == "cancelled":
        return []
    return active_lines(order)


def order_has_checkout_discount(order: Order) -> bool:
    dtype = (getattr(order, "discount_type", None) or "").strip().lower()
    dval = float(getattr(order, "discount_value", 0.0) or 0.0)
    return dtype in ("percentage", "amount") and dval > 0


def item_discount_total(order: Order) -> float:
    total = 0.0
    for oi in active_lines(order):
        unit = float(getattr(oi, "unit_discount_at_sale", 0.0) or 0.0)
        qty = int(getattr(oi, "quantity", 1) or 1)
        if unit > 0 and qty > 0:
            total = add_kyat(total, to_decimal(unit) * qty)
    return round_kyat(total)


def order_discount_amount(order: Order) -> float:
    """Checkout discount money applied against active line subtotals."""
    subtotal = add_kyat(*(getattr(oi, "subtotal", 0.0) or 0.0 for oi in active_lines(order)))
    dtype = (getattr(order, "discount_type", None) or "").strip().lower()
    dval = float(getattr(order, "discount_value", 0.0) or 0.0)
    if dval < 0:
        dval = 0.0
    if dtype == "percentage" and dval > 0:
        return percent_of_kyat(subtotal, dval)
    if dtype == "amount" and dval > 0:
        return round_kyat(min(to_decimal(dval), to_decimal(subtotal)))
    return 0.0


def cashier_display_name(order: Order) -> str | None:
    user = getattr(order, "checked_out_by", None)
    if user is not None and getattr(user, "username", None):
        return str(user.username)
    name = (getattr(order, "cashier_name", None) or "").strip()
    return name or None


def cancelled_by_display_name(oi: OrderItem) -> str | None:
    user = getattr(oi, "cancelled_by", None)
    if user is not None and getattr(user, "username", None):
        return str(user.username)
    return None


def build_daily_voucher_rows(orders: Iterable[Order]) -> list[dict]:
    """Group paid orders into voucher rows (shared voucher_no on table settle)."""
    groups: dict[str, list[Order]] = {}
    for order in orders:
        status = str(getattr(order, "status", "") or "").strip().lower()
        if status not in _PAID_STATUSES:
            continue
        key = (getattr(order, "voucher_no", None) or "").strip() or f"#{int(order.id)}"
        groups.setdefault(key, []).append(order)

    rows: list[dict] = []
    for voucher_no, members in groups.items():
        members_sorted = sorted(members, key=lambda o: int(getattr(o, "id", 0) or 0))
        first = members_sorted[0]
        total = add_kyat(*(getattr(o, "total_amount", 0.0) or 0.0 for o in members_sorted))
        rows.append(
            {
                "voucher_no": voucher_no,
                "voucher_date": getattr(first, "voucher_date", None),
                "order_ids": [int(o.id) for o in members_sorted],
                "order_count": len(members_sorted),
                "total_amount": total,
                "payment_method": getattr(first, "payment_method", None),
                "cashier_name": cashier_display_name(first),
                "created_at": getattr(first, "created_at", None),
                "order_type": getattr(first, "order_type", None),
                "table_id": getattr(first, "table_id", None),
                "customer_name": getattr(first, "customer_name", None),
            }
        )
    rows.sort(key=lambda r: (r.get("voucher_no") or "", r["order_ids"][0] if r["order_ids"] else 0))
    return rows


def query_daily_orders(
    db: Session,
    day: date,
    *,
    status: StatusFilter = "paid",
    discount: DiscountFilter = "all",
    cashier_id: int | None = None,
) -> list[Order]:
    start, end = day_bounds(day)
    normalized_status = (status or "paid").strip().lower()
    has_cancelled_line = exists().where(
        OrderItem.order_id == Order.id,
        OrderItem.item_status == "cancelled",
    )
    if normalized_status == "cancelled":
        # Full void (order.status=cancelled) OR paid voucher with at least one voided line.
        status_filter = or_(
            Order.status.in_(_CANCELLED_STATUSES),
            and_(Order.status.in_(_PAID_STATUSES), has_cancelled_line),
        )
    elif normalized_status == "all":
        status_filter = Order.status.in_(_PAID_STATUSES + _CANCELLED_STATUSES)
    else:
        status_filter = Order.status.in_(_PAID_STATUSES)

    voucher_day = day.strftime("%Y%m%d")
    # Paid bills key off voucher_date (checkout Myanmar day). Legacy rows without
    # a voucher fall back to created_at inside the Myanmar UTC window.
    day_filter = or_(
        Order.voucher_date == voucher_day,
        and_(
            Order.voucher_date.is_(None),
            Order.created_at >= start,
            Order.created_at < end,
        ),
    )
    q = (
        db.query(Order)
        .options(
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.cancelled_by),
            joinedload(Order.checked_out_by),
        )
        .filter(
            status_filter,
            day_filter,
        )
    )
    if cashier_id is not None:
        # paid/vouchers -> who checked out; cancelled -> who voided a line;
        # all -> either (specs/feature-history-access D4).
        checked_out_by = and_(
            Order.status.in_(_PAID_STATUSES),
            Order.checked_out_by_id == int(cashier_id),
        )
        cancelled_by = exists().where(
            OrderItem.order_id == Order.id,
            OrderItem.item_status == "cancelled",
            OrderItem.cancelled_by_id == int(cashier_id),
        )
        if normalized_status == "cancelled":
            q = q.filter(cancelled_by)
        elif normalized_status == "all":
            q = q.filter(or_(checked_out_by, cancelled_by))
        else:
            q = q.filter(checked_out_by)
    # Discount filters only apply to paid/completed bills.
    if normalized_status != "cancelled":
        normalized = (discount or "all").strip().lower()
        if normalized == "order":
            q = q.filter(
                Order.discount_type.in_(("percentage", "amount")),
                Order.discount_value > 0,
            )
        elif normalized == "item":
            q = q.filter(
                exists().where(
                    OrderItem.order_id == Order.id,
                    OrderItem.item_status != "cancelled",
                    OrderItem.unit_discount_at_sale > 0,
                )
            )
        elif normalized == "any":
            q = q.filter(
                or_(
                    and_(
                        Order.discount_type.in_(("percentage", "amount")),
                        Order.discount_value > 0,
                    ),
                    exists().where(
                        OrderItem.order_id == Order.id,
                        OrderItem.item_status != "cancelled",
                        OrderItem.unit_discount_at_sale > 0,
                    ),
                )
            )
    return q.order_by(Order.created_at.asc(), Order.id.asc()).all()


def query_daily_paid_orders(
    db: Session,
    day: date,
    *,
    discount: DiscountFilter = "all",
) -> list[Order]:
    """Backward-compatible alias: paid/completed only."""
    return query_daily_orders(db, day, status="paid", discount=discount)


def line_item_detail_text(oi: OrderItem) -> str:
    name = (
        getattr(oi, "menu_item_name_at_sale", None)
        or getattr(getattr(oi, "menu_item", None), "name", None)
        or "[Deleted Item]"
    )
    parts = [str(name)]
    if bool(getattr(oi, "is_takeaway", False)):
        parts[0] = f"{parts[0]} (ပါဆယ်)"
    for raw in getattr(oi, "selected_modifiers", None) or []:
        if not isinstance(raw, dict):
            continue
        mod_name = str(raw.get("name") or "").strip()
        if not mod_name:
            continue
        try:
            qty = int(raw.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 1
        if qty < 1:
            qty = 1
        parts.append(f"+ {mod_name}" if qty == 1 else f"+ {mod_name} x{qty}")
    note = (getattr(oi, "note", None) or getattr(oi, "special_instructions", None) or "").strip()
    if note:
        parts.append(f"Note: {note}")
    if _item_status(oi) == "cancelled":
        who = cancelled_by_display_name(oi) or "Unknown"
        parts.append(f"Cancelled by: {who}")
    return " | ".join(parts)


def build_daily_history_xlsx(
    orders: Iterable[Order],
    day: date,
    *,
    list_status: StatusFilter = "paid",
) -> bytes:
    try:
        from openpyxl import Workbook
    except ImportError as exc:  # pragma: no cover - env missing dependency
        raise RuntimeError(
            "Excel export requires openpyxl. Install with: pip install openpyxl"
        ) from exc

    wb = Workbook()
    ws = wb.active
    ws.title = "Daily Orders"
    ws.append(
        [
            "Order ID",
            "Voucher No",
            "Status",
            "Cancel Scope",
            "Time",
            "Cashier",
            "Order Discount",
            "Item Discount Total",
            "Item Details",
            "Qty",
            "Total Price",
            "Cancelled By",
        ]
    )

    for order in orders:
        created = getattr(order, "created_at", None)
        # Same Myanmar wall clock as the history screen. Raw strftime showed UTC.
        from services.slip_time import format_slip_datetime

        time_label = format_slip_datetime(created) or "" if isinstance(created, datetime) else ""
        cashier = cashier_display_name(order) or ""
        order_disc = order_discount_amount(order)
        item_disc = item_discount_total(order)
        order_status = str(getattr(order, "status", "") or "")
        scope = order_cancel_scope(order) or ""
        lines = history_lines_for_order(order, list_status=list_status)
        if not lines:
            ws.append(
                [
                    int(order.id),
                    order.voucher_no or "",
                    order_status,
                    scope,
                    time_label,
                    cashier,
                    order_disc,
                    item_disc,
                    "(no items)",
                    0,
                    float(getattr(order, "total_amount", 0.0) or 0.0),
                    "",
                ]
            )
            continue
        for oi in lines:
            ws.append(
                [
                    int(order.id),
                    order.voucher_no or "",
                    order_status,
                    scope,
                    time_label,
                    cashier,
                    order_disc,
                    item_disc,
                    line_item_detail_text(oi),
                    int(getattr(oi, "quantity", 1) or 1),
                    float(getattr(oi, "subtotal", 0.0) or 0.0),
                    cancelled_by_display_name(oi) or "",
                ]
            )

    ws.append([])
    ws.append(["Report date", day.isoformat()])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def list_history_cashiers(db: Session) -> list[User]:
    """Dropdown source: live cashiers + anyone who has checked out or cancelled something."""
    checked_out = db.query(Order.checked_out_by_id).filter(
        Order.checked_out_by_id.isnot(None)
    )
    voided = db.query(OrderItem.cancelled_by_id).filter(
        OrderItem.cancelled_by_id.isnot(None)
    )
    return (
        db.query(User)
        .filter(
            or_(
                and_(User.role == "cashier", User.is_deleted.is_(False)),
                User.id.in_(checked_out),
                User.id.in_(voided),
            )
        )
        .order_by(User.username.asc(), User.id.asc())
        .all()
    )
