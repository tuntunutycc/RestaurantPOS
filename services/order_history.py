"""Daily paid-order history query + Excel (.xlsx) export."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from io import BytesIO
from typing import Iterable, Literal

from sqlalchemy import and_, exists, or_
from sqlalchemy.orm import Session, joinedload

from models import Order, OrderItem

_PAID_STATUSES = ("paid", "completed")
DiscountFilter = Literal["all", "order", "item", "any"]


def parse_history_date(raw: str) -> date:
    return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day)
    end = start + timedelta(days=1)
    return start, end


def _item_status(oi: OrderItem) -> str:
    return str(getattr(oi, "item_status", getattr(oi, "status", "pending")) or "pending").strip().lower()


def active_lines(order: Order) -> list[OrderItem]:
    return [
        oi
        for oi in (order.order_items or [])
        if _item_status(oi) != "cancelled"
    ]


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
            total += unit * qty
    return round(total, 2)


def order_discount_amount(order: Order) -> float:
    """Checkout discount money applied against active line subtotals."""
    subtotal = sum(float(getattr(oi, "subtotal", 0.0) or 0.0) for oi in active_lines(order))
    dtype = (getattr(order, "discount_type", None) or "").strip().lower()
    dval = float(getattr(order, "discount_value", 0.0) or 0.0)
    if dval < 0:
        dval = 0.0
    if dtype == "percentage" and dval > 0:
        return round(subtotal * (dval / 100.0), 2)
    if dtype == "amount" and dval > 0:
        return round(min(dval, subtotal), 2)
    return 0.0


def cashier_display_name(order: Order) -> str | None:
    user = getattr(order, "checked_out_by", None)
    if user is not None and getattr(user, "username", None):
        return str(user.username)
    name = (getattr(order, "cashier_name", None) or "").strip()
    return name or None


def query_daily_paid_orders(
    db: Session,
    day: date,
    *,
    discount: DiscountFilter = "all",
) -> list[Order]:
    start, end = day_bounds(day)
    q = (
        db.query(Order)
        .options(
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.checked_out_by),
        )
        .filter(
            Order.status.in_(_PAID_STATUSES),
            Order.created_at >= start,
            Order.created_at < end,
        )
    )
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
    return " | ".join(parts)


def build_daily_history_xlsx(orders: Iterable[Order], day: date) -> bytes:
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
            "Time",
            "Cashier",
            "Order Discount",
            "Item Discount Total",
            "Item Details",
            "Qty",
            "Total Price",
        ]
    )

    for order in orders:
        created = getattr(order, "created_at", None)
        time_label = (
            created.strftime("%Y-%m-%d %H:%M:%S")
            if isinstance(created, datetime)
            else ""
        )
        cashier = cashier_display_name(order) or ""
        order_disc = order_discount_amount(order)
        item_disc = item_discount_total(order)
        lines = active_lines(order)
        if not lines:
            ws.append(
                [
                    int(order.id),
                    order.voucher_no or "",
                    time_label,
                    cashier,
                    order_disc,
                    item_disc,
                    "(no active items)",
                    0,
                    float(getattr(order, "total_amount", 0.0) or 0.0),
                ]
            )
            continue
        for oi in lines:
            ws.append(
                [
                    int(order.id),
                    order.voucher_no or "",
                    time_label,
                    cashier,
                    order_disc,
                    item_disc,
                    line_item_detail_text(oi),
                    int(getattr(oi, "quantity", 1) or 1),
                    float(getattr(oi, "subtotal", 0.0) or 0.0),
                ]
            )

    ws.append([])
    ws.append(["Report date", day.isoformat()])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
