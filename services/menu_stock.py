"""Menu stock: decrement only at checkout (specs/feature-menu-stock)."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import MenuItem, Order, OrderItem


def _line_status(oi: OrderItem) -> str:
    return str(getattr(oi, "item_status", getattr(oi, "status", "pending")) or "pending").strip().lower()


def apply_checkout_stock(db: Session, order: Order) -> list[MenuItem]:
    """Decrement tracked stock for non-cancelled lines of a paid checkout.

    Raises ``HTTPException(400)`` when any tracked item would go below zero.
    Returns menu items that reached 0 and were marked unavailable.
    """
    needed: dict[int, int] = {}
    for oi in order.order_items or []:
        if _line_status(oi) == "cancelled":
            continue
        qty = int(getattr(oi, "quantity", 1) or 1)
        if qty < 1:
            continue
        mid = int(getattr(oi, "menu_item_id", 0) or 0)
        if mid:
            needed[mid] = needed.get(mid, 0) + qty
    if not needed:
        return []

    items = (
        db.query(MenuItem)
        .filter(MenuItem.id.in_(list(needed.keys())))
        .order_by(MenuItem.id)
        .all()
    )
    by_id = {int(item.id): item for item in items}
    shortages: list[str] = []
    for mid, qty in needed.items():
        item = by_id.get(mid)
        if item is None or not bool(getattr(item, "track_stock", False)):
            continue
        stock = int(getattr(item, "stock_qty", 0) or 0)
        if stock < qty:
            shortages.append(f"{item.name} (need {qty}, have {stock})")
    if shortages:
        raise HTTPException(
            status_code=400,
            detail="Not enough stock at checkout: " + "; ".join(shortages),
        )

    flipped: list[MenuItem] = []
    for mid, qty in needed.items():
        item = by_id.get(mid)
        if item is None or not bool(getattr(item, "track_stock", False)):
            continue
        item.stock_qty = int(getattr(item, "stock_qty", 0) or 0) - qty
        if item.stock_qty <= 0:
            item.stock_qty = 0
            if bool(getattr(item, "is_available", True)):
                item.is_available = False
                flipped.append(item)
    db.flush()
    return flipped
