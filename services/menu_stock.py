"""Menu stock: cart UI reserves locally; DB decrements at submit; no restore on cancel.

See specs/feature-menu-stock.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from fastapi import HTTPException
from sqlalchemy import case, update
from sqlalchemy.orm import Session

from models import MenuItem, Order, OrderItem


def _line_status(oi: OrderItem) -> str:
    return str(getattr(oi, "item_status", getattr(oi, "status", "pending")) or "pending").strip().lower()


def _aggregate_needed(lines: Iterable[Mapping[str, Any] | Any]) -> dict[int, int]:
    needed: dict[int, int] = {}
    for line in lines:
        if isinstance(line, Mapping):
            mid = int(line.get("menu_item_id") or 0)
            qty = int(line.get("quantity") or 0)
        else:
            mid = int(getattr(line, "menu_item_id", 0) or 0)
            qty = int(getattr(line, "quantity", 0) or 0)
        if mid < 1 or qty < 1:
            continue
        needed[mid] = needed.get(mid, 0) + qty
    return needed


def assert_stock_for_lines(db: Session, lines: Iterable[Mapping[str, Any] | Any]) -> None:
    """Refuse order create/submit when tracked stock is insufficient (incl. 0)."""
    needed = _aggregate_needed(lines)
    if not needed:
        return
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
            detail="Not enough stock to place order: " + "; ".join(shortages),
        )


def apply_submit_stock(
    db: Session, lines: Iterable[Mapping[str, Any] | Any]
) -> tuple[list[MenuItem], list[MenuItem]]:
    """Decrement tracked stock for lines being submitted (same transaction as insert).

    Call only after ``assert_stock_for_lines``.
    Returns ``(touched, flipped_unavailable)``. Cancel after submit does **not**
    restore stock.
    """
    needed = _aggregate_needed(lines)
    if not needed:
        return [], []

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
            detail="Not enough stock to place order: " + "; ".join(shortages),
        )

    touched: list[MenuItem] = []
    flipped: list[MenuItem] = []
    for mid, qty in sorted(needed.items()):
        item = by_id.get(mid)
        if item is None or not bool(getattr(item, "track_stock", False)):
            continue
        was_available = bool(getattr(item, "is_available", True))
        # Atomic conditional update prevents negative stock even under concurrent writers.
        res = db.execute(
            update(MenuItem)
            .where(
                MenuItem.id == mid,
                MenuItem.is_deleted.is_(False),
                MenuItem.track_stock.is_(True),
                MenuItem.is_available.is_(True),
                MenuItem.stock_qty >= qty,
            )
            .values(
                stock_qty=MenuItem.stock_qty - qty,
                is_available=case(
                    (MenuItem.stock_qty - qty <= 0, False),
                    else_=MenuItem.is_available,
                ),
            )
        )
        if res.rowcount != 1:
            db.expire(item)
            refreshed = db.get(MenuItem, mid)
            have = int(getattr(refreshed, "stock_qty", 0) or 0) if refreshed else 0
            raise HTTPException(
                status_code=400,
                detail=f"Not enough stock to place order: {item.name} (need {qty}, have {have})",
            )
        db.expire(item)
        updated_item = db.get(MenuItem, mid)
        if updated_item is None:
            continue
        if int(getattr(updated_item, "stock_qty", 0) or 0) <= 0 and was_available:
            if not bool(getattr(updated_item, "is_available", True)):
                flipped.append(updated_item)
        touched.append(updated_item)
    db.flush()
    return touched, flipped


def apply_checkout_stock(db: Session, order: Order) -> list[MenuItem]:
    """No-op at checkout — stock already decremented at submit.

    Kept so older call sites / imports do not break; always returns [].
    """
    _ = db, order
    return []
