"""Orders API: create and manage orders."""

import logging
import math
from datetime import datetime
from typing import Any

from pydantic import BaseModel, field_validator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from auth import get_current_user, require_roles
from database import get_db
from models import MenuItem, Order, OrderItem, Table, User
from rbac import CHECKOUT_ROLES, ORDER_CANCEL_ROLES, ORDER_HISTORY_ROLES, POS_ORDER_ROLES
from services.order_history import (
    build_daily_history_xlsx,
    parse_history_date,
)
from services.item_names import order_line_display_name
from services.menu_links import resolve_linked_modifier
from services.money import (
    add_kyat,
    percent_of_kyat,
    round_kyat,
    subtract_kyat,
    to_decimal,
)
from services.voucher import MAX_VOUCHER_ATTEMPTS, assign_shared_voucher, assign_voucher
from services.printing.health import check_routes_health_async, warning_for_offline_routes
from services.printing.routes import resolve_printer_route
from services.printing.print_log import get_print_logger
from services.printing.settings import load_kitchen_slip_copies, load_kitchen_slip_mode
from services.printing.print_jobs import (
    create_kitchen_jobs_for_batch,
    create_receipt_job,
    enqueue_print_jobs,
    job_to_dict,
    list_failed_jobs,
    list_order_jobs,
    receipt_warning_for_job,
    requeue_failed_jobs,
    wait_for_job_terminal,
)
from schemas import (
    MAX_MENU_MONEY,
    ActiveTakeawayOrderResponse,
    DailyOrderHistoryLine,
    HistoryCashierOption,
    DailyOrderHistoryOrder,
    DailyOrderHistoryResponse,
    DailyVoucherHistoryResponse,
    DailyVoucherHistoryRow,
    MenuItemResponse,
    OrderCheckoutRequest,
    OrderCheckoutResponse,
    TableCheckoutResponse,
    OrderCreateResponse,
    OrderCreate,
    OrderDetailsResponse,
    OrderItemDetail,
    OrderItemDetailsResponse,
    OrderItemStatusUpdateRequest,
    OrderResponseDetail,
    OrderStatusUpdateResponse,
    OrderStatusLiteral,
    OrderSubmitRequest,
    OrderSubmitResponse,
    PrintJobResponse,
    PrintRetryResponse,
    SelectedModifier,
)

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


def _ensure_multi_order_table_indexes(db: Session) -> None:
    """Drop legacy one-active-order UNIQUE indexes (own short txn; before BEGIN IMMEDIATE)."""
    try:
        from services.schema_repair import drop_legacy_one_active_order_indexes

        if db.in_transaction():
            db.commit()
        drop_legacy_one_active_order_indexes(db)
        if db.in_transaction():
            db.commit()
    except Exception:
        logger.exception("Failed ensuring multi-order-per-table indexes")


def _commit_order_write(db: Session) -> None:
    """Commit an order insert; heal legacy UNIQUE indexes and ask client to retry if needed."""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        msg = str(getattr(exc, "orig", None) or exc).lower()
        if "idx_one_active_order" in msg or "unique" in msg or "table_id" in msg:
            _ensure_multi_order_table_indexes(db)
            raise HTTPException(
                status_code=503,
                detail=(
                    "Database schema was updated for multiple orders per table. "
                    "Please submit the order again."
                ),
            ) from exc
        raise


OPEN_ORDER_STATUSES = ("open", "dining")
DELETED_ITEM_LABEL = "[Deleted Item]"
DELETED_USER_LABEL = "[Deleted User]"
_ORDER_CANCEL_ROLE_SET = frozenset(str(r).lower() for r in ORDER_CANCEL_ROLES)


def _require_order_cancel_role(user: User) -> None:
    """Submitted-order cancel: root/admin always; cashier only when can_cancel_orders."""
    role = str(getattr(user, "role", "") or "").strip().lower()
    if role in ("root", "admin"):
        return
    if role not in _ORDER_CANCEL_ROLE_SET:
        raise HTTPException(
            status_code=403,
            detail="Only admin or cashier can cancel submitted order items",
        )
    if not bool(getattr(user, "can_cancel_orders", True)):
        raise HTTPException(
            status_code=403,
            detail="Cancel permission is disabled for this user",
        )


def _normalized_item_status_value(item_status) -> str:
    return str(getattr(item_status, "value", item_status or "pending")).strip().lower()


def _recalculate_order_total_excluding_cancelled(order: Order) -> float:
    subtotal = add_kyat(
        *(
            getattr(oi, "subtotal", 0.0) or 0.0
            for oi in (order.order_items or [])
            if _normalized_item_status_value(getattr(oi, "item_status", None)) != "cancelled"
        )
    )
    discount_type = (getattr(order, "discount_type", None) or "").strip().lower() or None
    discount_value = float(getattr(order, "discount_value", 0.0) or 0.0)
    if discount_value < 0:
        discount_value = 0.0

    discount_amount = 0.0
    if discount_type == "percentage" and discount_value > 0:
        discount_amount = percent_of_kyat(subtotal, discount_value)
    elif discount_type == "amount" and discount_value > 0:
        discount_amount = min(round_kyat(discount_value), subtotal)

    return subtract_kyat(subtotal, discount_amount, floor_zero=True)


def _order_has_non_cancelled_items(order: Order) -> bool:
    return any(
        _normalized_item_status_value(getattr(oi, "item_status", None)) != "cancelled"
        for oi in (order.order_items or [])
    )


def _release_table_if_order_fully_cancelled(db: Session, order: Order) -> tuple[Table | None, bool]:
    """
    When every line item is cancelled, finalize the order and free the table
    only if no sibling unpaid Order IDs remain on that table.
    Returns (released_table, order_auto_cancelled).
    """
    if _order_has_non_cancelled_items(order):
        return None, False

    order_status = str(getattr(order, "status", "") or "").strip().lower()
    if order_status == "paid":
        return None, False

    order_auto_cancelled = order_status != "cancelled"
    if order_auto_cancelled:
        order.status = "cancelled"
    order.total_amount = _recalculate_order_total_excluding_cancelled(order)

    if order.table_id is None:
        return None, order_auto_cancelled

    table = db.query(Table).filter(Table.id == order.table_id).first()
    if not table:
        return None, order_auto_cancelled

    status_value = getattr(table.status, "value", table.status)
    if status_value == "available":
        return None, order_auto_cancelled

    # Order-ID bills: other submits on the same table must keep it occupied.
    if _table_has_other_open_orders(db, int(table.id), {int(order.id)}):
        return None, order_auto_cancelled

    table.status = "available"
    return table, order_auto_cancelled


def _stamp_line_cancelled(oi: OrderItem, actor: User | None) -> None:
    """Mark a line cancelled and record who/when (safe no-op if already cancelled)."""
    if _normalized_item_status_value(getattr(oi, "item_status", None)) == "cancelled":
        return
    oi.item_status = "cancelled"
    if actor is not None and getattr(actor, "id", None) is not None:
        oi.cancelled_by_id = int(actor.id)
    if getattr(oi, "cancelled_at", None) is None:
        from datetime import datetime

        oi.cancelled_at = datetime.utcnow()


def _cancel_order_items_and_release_table(
    db: Session, order: Order, actor: User | None = None
) -> Table | None:
    """Mark all items cancelled, finalize order, and release dine-in table if alone."""
    for oi in order.order_items or []:
        _stamp_line_cancelled(oi, actor)

    order_status = str(getattr(order, "status", "") or "").strip().lower()
    if order_status != "paid":
        order.status = "cancelled"
        order.total_amount = _recalculate_order_total_excluding_cancelled(order)

    if order.table_id is None:
        return None

    table = db.query(Table).filter(Table.id == order.table_id).first()
    if not table:
        return None

    status_value = getattr(table.status, "value", table.status)
    if status_value == "available":
        return None

    if _table_has_other_open_orders(db, int(table.id), {int(order.id)}):
        return None

    table.status = "available"
    return table


def _table_number_from_table(table: Table) -> int:
    """Best-effort integer table number for legacy UI/response compatibility."""
    try:
        return int(str(table.name_or_number).strip())
    except Exception:
        return int(table.id)


def _table_print_label(table: Table) -> str:
    """Table name exactly as configured (same text the cashier receipt prints).

    ``_table_number_from_table`` falls back to ``table.id`` for non-numeric names, so it
    must never be printed on a slip: a table called "Office" (id 32) would read "Table 32".
    """
    name = str(getattr(table, "name_or_number", "") or "").strip()
    return name or f"#{table.id}"


def _normalize_selected_modifier_dict(raw) -> dict | None:
    """Normalize one selected modifier; drop empty names; quantity defaults to 1."""
    if hasattr(raw, "model_dump"):
        data = raw.model_dump(mode="json")
    elif isinstance(raw, dict):
        data = dict(raw)
    else:
        return None
    name = str(data.get("name") or "").strip()
    if not name:
        return None
    try:
        price = float(data.get("price") or 0.0)
    except Exception:
        price = 0.0
    try:
        quantity = int(data.get("quantity") or 1)
    except Exception:
        quantity = 1
    if quantity < 1:
        quantity = 1
    group = data.get("group")
    group_value = str(group).strip() if group is not None and str(group).strip() else None
    return {
        "name": name,
        "price": price,
        "group": group_value,
        "quantity": quantity,
    }


def _selected_modifiers_payload(raw_modifiers, menu_item=None, db=None) -> list[dict]:
    """Normalize validated modifier objects into JSON-serializable dicts.

    With ``menu_item`` and ``db`` (every order path), an add-on that is a **linked** option
    of that menu item is priced by the server from the live menu (the price and
    ``linked_menu_item_id`` the client sent are ignored) and its snapshot carries
    ``linked_menu_item_id``. Any other add-on keeps the client's price and gets no extra
    key (specs/feature-linked-addons FR-L4).
    """
    payload = []
    for m in raw_modifiers or []:
        normalized = _normalize_selected_modifier_dict(m)
        if normalized is None:
            continue
        if menu_item is not None and db is not None:
            resolved = resolve_linked_modifier(
                db, menu_item, normalized.get("group"), normalized.get("name")
            )
            if resolved is not None:
                normalized["price"], normalized["linked_menu_item_id"] = resolved
        payload.append(normalized)
    return payload


def _selected_modifiers_total(selected_modifiers: list[dict]) -> float:
    total = 0.0
    for m in selected_modifiers or []:
        try:
            unit = to_decimal(m.get("price") or 0.0)
            qty = int(m.get("quantity") or 1)
            if qty < 1:
                qty = 1
            total = add_kyat(total, unit * qty)
        except Exception:
            continue
    return round_kyat(total)


def _round_money(value) -> float:
    """Normalize computed money values to whole Kyat (1 Kyat, ROUND_HALF_UP)."""
    return round_kyat(value)


def _active_order_items(order: Order) -> list[OrderItem]:
    return [
        oi
        for oi in (order.order_items or [])
        if _normalized_item_status_value(getattr(oi, "item_status", None)) != "cancelled"
    ]


def _active_lines_subtotal(order: Order) -> float:
    return add_kyat(*(getattr(i, "subtotal", 0.0) or 0.0 for i in _active_order_items(order)))


def _receipt_item_dict(oi: OrderItem) -> dict[str, Any]:
    qty = int(getattr(oi, "quantity", 1) or 1)
    if qty < 1:
        qty = 1
    line_sub = float(getattr(oi, "subtotal", 0.0) or 0.0)
    unit_tax = float(getattr(oi, "unit_tax_at_sale", 0.0) or 0.0)
    snap_name = (getattr(oi, "menu_item_name_at_sale", None) or "").strip()
    live_name = getattr(getattr(oi, "menu_item", None), "name", None)
    return {
        "order_id": int(getattr(oi, "order_id", 0) or 0) or None,
        "name": snap_name or live_name or DELETED_ITEM_LABEL,
        "quantity": qty,
        "subtotal": line_sub,
        "unit_tax_at_sale": unit_tax,
        "line_amount_pre_tax": subtract_kyat(line_sub, to_decimal(unit_tax) * qty, floor_zero=True),
        "selected_modifiers": list(getattr(oi, "selected_modifiers", None) or []),
        "is_takeaway": bool(getattr(oi, "is_takeaway", False)),
        "note": (
            getattr(oi, "note", None) or getattr(oi, "special_instructions", None)
        ),
    }


def _resolve_checkout_payment(body: OrderCheckoutRequest, final_total: float) -> dict:
    """
    Resolve how the bill is paid: cash / KPay / MMQR parts, cash handed over,
    change and the stored payment_method. See specs/feature-payment-kpay-mmqr.

    - Amounts given (cash_amount / kpay_amount / mmqr_amount): KPay + MMQR are
      exact and may not exceed the total; cash covers the rest and any excess
      cash is change.
    - Otherwise payment_method + amount_tendered: the whole bill is one method.
    """
    final_total = _round_money(final_total)
    final_total_d = to_decimal(final_total)
    has_explicit_amounts = any(
        value is not None
        for value in (body.cash_amount, body.kpay_amount, body.mmqr_amount)
    )

    if has_explicit_amounts:
        raw_cash_d = max(to_decimal(body.cash_amount), to_decimal(0))
        raw_kpay_d = to_decimal(body.kpay_amount)
        raw_mmqr_d = to_decimal(body.mmqr_amount)
        raw_mobile_d = raw_kpay_d + raw_mmqr_d

        kpay = _round_money(raw_kpay_d)
        mmqr = _round_money(raw_mmqr_d)
        mobile = add_kyat(kpay, mmqr)
        if raw_mobile_d > final_total_d or to_decimal(mobile) > final_total_d:
            # Never decide which of the two transfers to reduce.
            raise HTTPException(
                status_code=400,
                detail=(
                    f"KPay + MMQR ({float(raw_mobile_d):.2f}) is more than the total ({final_total:.2f})"
                ),
            )
        if (raw_cash_d + raw_mobile_d) < final_total_d:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Payment amounts ({float(raw_cash_d + raw_mobile_d):.2f}) are less than total ({final_total:.2f})"
                ),
            )
        cash_tendered = _round_money(raw_cash_d)
        paid_sum = add_kyat(cash_tendered, mobile)
        if paid_sum < final_total:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Payment amounts ({paid_sum:.2f}) are less than total ({final_total:.2f})"
                ),
            )
        applied_cash = subtract_kyat(final_total, mobile)
        # Change comes only from excess cash handed over.
        change = subtract_kyat(cash_tendered, applied_cash)
        if change < 0:
            raise HTTPException(
                status_code=400,
                detail="Cash amount is insufficient after applying KPay / MMQR",
            )
        used = [
            name
            for name, amount in (("cash", applied_cash), ("kpay", kpay), ("mmqr", mmqr))
            if amount > 0
        ]
        if len(used) > 1:
            method = "split"
        else:
            method = used[0] if used else "cash"
        return {
            "payment_method": method,
            "cash_amount": applied_cash,
            "kpay_amount": kpay,
            "mmqr_amount": mmqr,
            "mobile_money_amount": mobile,
            "amount_tendered": cash_tendered,
            "change_amount": change,
        }

    method = body.payment_method
    if method not in ("cash", "kpay", "mmqr"):
        raise HTTPException(
            status_code=422,
            detail="payment_method must be 'cash', 'kpay' or 'mmqr' when amounts are omitted",
        )
    if body.amount_tendered is None:
        raise HTTPException(status_code=422, detail="amount_tendered is required")
    raw_tendered_d = to_decimal(body.amount_tendered)
    if raw_tendered_d < final_total_d:
        raise HTTPException(
            status_code=400,
            detail=f"Amount tendered ({float(raw_tendered_d):.2f}) is less than total ({final_total:.2f})",
        )
    if method != "cash" and raw_tendered_d > final_total_d:
        # A transfer is an exact amount: there is no change to give back.
        label = "KPay" if method == "kpay" else "MMQR"
        raise HTTPException(
            status_code=400,
            detail=f"{label} amount ({float(raw_tendered_d):.2f}) must equal the total ({final_total:.2f})",
        )
    tendered = _round_money(raw_tendered_d)
    change = subtract_kyat(tendered, final_total)
    return {
        "payment_method": method,
        "cash_amount": final_total if method == "cash" else 0.0,
        "kpay_amount": final_total if method == "kpay" else 0.0,
        "mmqr_amount": final_total if method == "mmqr" else 0.0,
        "mobile_money_amount": 0.0 if method == "cash" else final_total,
        "amount_tendered": tendered,
        "change_amount": change,
    }


def _display_menu_item_name(order_item: OrderItem) -> str:
    # Sold-as name first (specs/feature-snapshot-first-names): a rename never rewrites old lines.
    return order_line_display_name(order_item, DELETED_ITEM_LABEL)


def _display_waiter_name(order_item: OrderItem) -> str | None:
    created_by = getattr(order_item, "created_by", None)
    if created_by is not None and not bool(getattr(created_by, "is_deleted", False)):
        return getattr(created_by, "username", None)
    if getattr(order_item, "created_by_id", None) is not None:
        return DELETED_USER_LABEL
    return None


def _resolve_order_waiter_name(order: Order) -> str | None:
    """Staff who opened the order (Order.created_by_id)."""
    created_by = getattr(order, "created_by", None)
    if created_by is not None and not bool(getattr(created_by, "is_deleted", False)):
        return getattr(created_by, "username", None)
    if getattr(order, "created_by_id", None) is not None:
        return DELETED_USER_LABEL
    return None


def _resolve_order_served_by_name(order: Order) -> str | None:
    """Staff who submitted the latest batch (most recent add-on)."""
    latest_oi = None
    try:
        latest_oi = max(order.order_items, key=lambda x: getattr(x, "batch_number", 1))
    except Exception:
        latest_oi = None
    if latest_oi is None:
        return None
    return _display_waiter_name(latest_oi)


def _resolve_unit_base_price(menu_item: MenuItem, *, is_takeaway: bool = False) -> float:
    """Effective base before discount/tax (takeaway_price or catalog price)."""
    if is_takeaway:
        raw_takeaway = getattr(menu_item, "takeaway_price", None)
        if raw_takeaway is not None:
            return float(raw_takeaway)
    return float(menu_item.price)


def _menu_item_discount_config(menu_item: MenuItem, effective_base: float) -> tuple[str, float]:
    discount_type = str(getattr(menu_item, "discount_type", "none") or "none").strip().lower()
    discount_value = float(getattr(menu_item, "discount_value", 0.0) or 0.0)
    if discount_type not in ("percentage", "fixed"):
        discount_type = "none"
    if discount_value < 0:
        discount_value = 0.0
    if discount_type == "none":
        try:
            legacy_sale = float(getattr(menu_item, "discount_price", 0) or 0)
        except Exception:
            legacy_sale = 0.0
        if legacy_sale > 0 and effective_base > legacy_sale:
            discount_type = "fixed"
            discount_value = _round_money(effective_base - legacy_sale)
    return discount_type, discount_value


def _calculate_unit_discount_amount(
    base_price: float, discount_type: str, discount_value: float
) -> float:
    if discount_type == "percentage" and discount_value > 0:
        # Like a fixed discount, never more than the price itself.
        return min(percent_of_kyat(base_price, discount_value), _round_money(base_price))
    if discount_type == "fixed" and discount_value > 0:
        return min(_round_money(discount_value), _round_money(base_price))
    return 0.0


def _menu_item_tax_config(menu_item: MenuItem) -> tuple[str, float]:
    tax_type = str(getattr(menu_item, "tax_type", "none") or "none").strip().lower()
    tax_value = float(getattr(menu_item, "tax_value", 0.0) or 0.0)
    if tax_type not in ("percentage", "fixed"):
        tax_type = "none"
    if tax_value < 0:
        tax_value = 0.0
    return tax_type, tax_value


def _calculate_unit_tax_amount(base_price: float, tax_type: str, tax_value: float) -> float:
    if tax_type == "percentage" and tax_value > 0:
        return percent_of_kyat(base_price, tax_value)
    if tax_type == "fixed" and tax_value > 0:
        return _round_money(tax_value)
    return 0.0


def _calculate_order_line_pricing(
    menu_item: MenuItem,
    *,
    is_takeaway: bool,
    quantity: int,
    selected_modifiers: list[dict],
) -> tuple[float, float, float, float]:
    """Return (base_price, unit_discount, unit_tax, line_subtotal) for one order line."""
    raw_base = _resolve_unit_base_price(menu_item, is_takeaway=is_takeaway)
    disc_type, disc_val = _menu_item_discount_config(menu_item, raw_base)
    tax_type, tax_value = _menu_item_tax_config(menu_item)
    if (
        not math.isfinite(raw_base)
        or raw_base < 0
        or raw_base > MAX_MENU_MONEY
        or (disc_type != "none" and (not math.isfinite(disc_val) or disc_val < 0 or disc_val > MAX_MENU_MONEY))
        or (tax_type != "none" and (not math.isfinite(tax_value) or tax_value < 0 or tax_value > MAX_MENU_MONEY))
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"The price of '{menu_item.name}' is not valid, so it cannot be ordered. "
                "Please ask the manager to check the menu."
            ),
        )
    base_price = _round_money(raw_base)
    unit_discount = _calculate_unit_discount_amount(base_price, disc_type, disc_val)
    discounted_price = subtract_kyat(base_price, unit_discount, floor_zero=True)
    unit_tax = _calculate_unit_tax_amount(discounted_price, tax_type, tax_value)
    modifiers_total = _selected_modifiers_total(selected_modifiers)
    unit_final = add_kyat(discounted_price, unit_tax, modifiers_total)
    line_subtotal = _round_money(to_decimal(unit_final) * int(quantity))
    # Refuse (before anything is saved) a line that cannot be a real amount, e.g. a
    # price that was stored badly before menu input was validated.
    if not math.isfinite(line_subtotal) or line_subtotal < 0:
        raise HTTPException(
            status_code=400,
            detail=(
                f"The price of '{menu_item.name}' is not valid, so it cannot be ordered. "
                "Please ask the manager to check the menu."
            ),
        )
    return base_price, unit_discount, unit_tax, line_subtotal


def _order_lines_tax_total(order: Order) -> float:
    total = 0.0
    for oi in order.order_items or []:
        if _normalized_item_status_value(getattr(oi, "item_status", None)) == "cancelled":
            continue
        unit_tax = to_decimal(getattr(oi, "unit_tax_at_sale", 0.0) or 0.0)
        total = add_kyat(total, unit_tax * int(getattr(oi, "quantity", 0) or 0))
    return _round_money(total)


def _order_price_breakdown(order: Order) -> dict[str, float]:
    """Subtotal, discount, tax, and grand total for non-cancelled lines.

    Prefer sale snapshots: Subtotal = (base + modifiers) × qty,
    Discount = item unit discounts × qty, Tax = unit tax × qty,
    Grand = stored line subtotals (already discounted + taxed + modifiers).

    Legacy lines without ``unit_price_at_sale`` fall back to
    Subtotal ≈ line.subtotal − tax so Subtotal − Discount + Tax = Grand.
    """
    breakdown_subtotal = 0.0
    breakdown_discount_total = 0.0
    breakdown_tax_total = 0.0
    breakdown_grand_total = 0.0
    for oi in order.order_items or []:
        if _normalized_item_status_value(getattr(oi, "item_status", None)) == "cancelled":
            continue
        qty = int(getattr(oi, "quantity", 0) or 0)
        line_subtotal = _round_money(getattr(oi, "subtotal", 0.0) or 0.0)
        unit_tax = to_decimal(getattr(oi, "unit_tax_at_sale", 0.0) or 0.0)
        line_tax = _round_money(unit_tax * qty)
        raw_base = getattr(oi, "unit_price_at_sale", None)
        if raw_base is None:
            breakdown_subtotal = add_kyat(
                breakdown_subtotal, subtract_kyat(line_subtotal, line_tax, floor_zero=True)
            )
            breakdown_tax_total = add_kyat(breakdown_tax_total, line_tax)
            breakdown_grand_total = add_kyat(breakdown_grand_total, line_subtotal)
            continue
        base = to_decimal(raw_base or 0.0)
        unit_discount = to_decimal(getattr(oi, "unit_discount_at_sale", 0.0) or 0.0)
        modifiers_total = to_decimal(
            _selected_modifiers_total(getattr(oi, "selected_modifiers", []) or [])
        )
        breakdown_subtotal = add_kyat(breakdown_subtotal, (base + modifiers_total) * qty)
        breakdown_discount_total = add_kyat(breakdown_discount_total, unit_discount * qty)
        breakdown_tax_total = add_kyat(breakdown_tax_total, line_tax)
        breakdown_grand_total = add_kyat(breakdown_grand_total, line_subtotal)
    return {
        "breakdown_subtotal": _round_money(breakdown_subtotal),
        "breakdown_discount_total": _round_money(breakdown_discount_total),
        "breakdown_tax_total": _round_money(breakdown_tax_total),
        "breakdown_grand_total": _round_money(breakdown_grand_total),
    }


async def _broadcast_table_status_changed(request: Request, table: Table) -> None:
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast(
            "table_status_changed",
            {
                "table_id": table.id,
                "name_or_number": table.name_or_number,
                "zone_id": table.zone_id,
                "status": getattr(table.status, "value", table.status),
            },
        )
        await manager.broadcast("table_grid_updated", {"refresh": True})


def _stock_touch_payloads(touched: list, flipped: list) -> list[tuple[dict, bool]]:
    """Serialize stock updates before commit (session may expire after)."""
    flipped_ids = {int(i.id) for i in flipped}
    out: list[tuple[dict, bool]] = []
    for item in touched:
        payload = MenuItemResponse.model_validate(item).model_dump(mode="json")
        out.append((payload, int(item.id) in flipped_ids))
    return out


async def _broadcast_stock_payloads(manager, payloads: list[tuple[dict, bool]]) -> None:
    """Push updated stock_qty (and sold-out flips) to Waiter/Counter clients."""
    if not manager or not payloads:
        return
    for payload, flipped in payloads:
        await manager.broadcast("menu_item_updated", payload)
        if flipped:
            await manager.broadcast("menu_item_availability_toggled", payload)


async def _broadcast_order_cancelled(
    request: Request,
    order: Order,
    released_table: Table | None = None,
) -> None:
    if released_table:
        await _broadcast_table_status_changed(request, released_table)
    manager = getattr(request.app.state, "ws_manager", None)
    if not manager:
        return
    payload = {
        "id": order.id,
        "order_id": order.id,
        "status": order.status,
        "table_id": order.table_id,
        "order_type": (order.order_type or "dine_in"),
        "total_amount": float(order.total_amount),
    }
    await manager.broadcast("order_updated", payload)
    await manager.broadcast("order_cancelled", payload)
    if (order.order_type or "").strip().lower() == "takeaway":
        await manager.broadcast("takeaways_updated", payload)


def _build_order_item_details_response(oi: OrderItem) -> OrderItemDetailsResponse:
    return OrderItemDetailsResponse(
        id=oi.id,
        menu_item_id=oi.menu_item_id,
        menu_item_name=_display_menu_item_name(oi),
        quantity=oi.quantity,
        subtotal=float(oi.subtotal),
        unit_price_at_sale=float(getattr(oi, "unit_price_at_sale", 0.0) or 0.0),
        unit_discount_at_sale=float(getattr(oi, "unit_discount_at_sale", 0.0) or 0.0),
        unit_tax_at_sale=float(getattr(oi, "unit_tax_at_sale", 0.0) or 0.0),
        item_status=getattr(getattr(oi, "item_status", None), "value", getattr(oi, "item_status", "pending")),
        waiter_name=_display_waiter_name(oi),
        selected_modifiers=getattr(oi, "selected_modifiers", []) or [],
        note=getattr(oi, "note", None) or getattr(oi, "special_instructions", None),
        special_instructions=getattr(oi, "special_instructions", None),
        is_takeaway=bool(getattr(oi, "is_takeaway", False)),
    )


@router.post("/orders/", response_model=OrderCreateResponse)
async def create_order(
    request: Request,
    order_data: OrderCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """
    Create or add to an order for a table (table-centric). If table already has an open/dining
    order, appends items to it; otherwise creates a new order. Keeps one active order per table.
    """
    if not order_data.items:
        raise HTTPException(status_code=400, detail="Order must have at least one item")

    normalized_order_type = (order_data.order_type or "dine_in").strip().lower()
    if normalized_order_type not in ("dine_in", "takeaway"):
        raise HTTPException(status_code=400, detail="order_type must be 'dine_in' or 'takeaway'")

    from services.sqlite_lock import begin_immediate_async

    _ensure_multi_order_table_indexes(db)
    await begin_immediate_async(db)

    try:
        table = None
        table_number = None
        if normalized_order_type == "dine_in":
            if order_data.table_id is None:
                raise HTTPException(status_code=400, detail="table_id is required for dine_in orders")
            table = db.query(Table).filter(Table.id == order_data.table_id).first()
            if not table:
                raise HTTPException(status_code=404, detail=f"Table id {order_data.table_id} not found")
            table_number = _table_number_from_table(table)

        # Dine-in always opens a new Order ID (no append/batch). Stock gate before insert.
        from services.menu_stock import apply_submit_stock, assert_stock_for_lines

        assert_stock_for_lines(db, order_data.items)

        total_amount = 0.0
        order_items_data = []
        for line in order_data.items:
            menu_item = (
                db.query(MenuItem)
                .filter(MenuItem.id == line.menu_item_id, MenuItem.is_deleted.is_(False))
                .first()
            )
            if not menu_item:
                raise HTTPException(status_code=404, detail=f"Menu item with id {line.menu_item_id} not found")
            if not bool(getattr(menu_item, "is_available", True)):
                raise HTTPException(
                    status_code=400,
                    detail=f"'{menu_item.name}' is sold out.",
                )
            if line.quantity < 1:
                raise HTTPException(status_code=400, detail=f"Quantity for {menu_item.name} must be at least 1")
            selected_modifiers = _selected_modifiers_payload(line.selected_modifiers, menu_item, db)
            is_takeaway = bool(getattr(line, "is_takeaway", False))
            base_price, unit_discount, unit_tax, subtotal = _calculate_order_line_pricing(
                menu_item,
                is_takeaway=is_takeaway,
                quantity=line.quantity,
                selected_modifiers=selected_modifiers,
            )
            note_value = (line.note or line.special_instructions or "").strip() or None
            total_amount = _round_money(total_amount + subtotal)
            order_items_data.append(
                {
                    "menu_item_id": line.menu_item_id,
                    "quantity": line.quantity,
                    "subtotal": subtotal,
                    "selected_modifiers": selected_modifiers,
                    "note": note_value,
                    "special_instructions": note_value,
                    "menu_item_name_at_sale": menu_item.name,
                    "unit_price_at_sale": base_price,
                    "unit_discount_at_sale": unit_discount,
                    "unit_tax_at_sale": unit_tax,
                    "category_name_at_sale": getattr(getattr(menu_item, "category", None), "name", None),
                    "is_takeaway": is_takeaway,
                }
            )

        # Decrement after sold-out validation so a 0→unavailable flip does not block this submit.
        stock_touched, stock_flipped = apply_submit_stock(db, order_data.items)

        db_order = Order(
            table_id=table.id if table else None,
            table_number=table_number,
            order_type=normalized_order_type,
            customer_name=(order_data.customer_name or "").strip() or None,
            status="open",
            total_amount=_round_money(total_amount),
            created_by_id=current_user.id,
        )
        db.add(db_order)
        db.flush()
        for item_data in order_items_data:
            db.add(
                OrderItem(
                    order_id=db_order.id,
                    menu_item_id=item_data["menu_item_id"],
                    quantity=item_data["quantity"],
                    subtotal=_round_money(item_data["subtotal"]),
                    batch_number=1,
                    batch_status="pending",
                    created_by_id=current_user.id,
                    selected_modifiers=item_data["selected_modifiers"],
                    note=item_data["note"],
                    special_instructions=item_data["special_instructions"],
                    menu_item_name_at_sale=item_data["menu_item_name_at_sale"],
                    unit_price_at_sale=item_data["unit_price_at_sale"],
                    unit_discount_at_sale=item_data["unit_discount_at_sale"],
                    unit_tax_at_sale=item_data["unit_tax_at_sale"],
                    category_name_at_sale=item_data["category_name_at_sale"],
                    is_takeaway=item_data.get("is_takeaway", False),
                )
            )
        previous_status = table.status if table else None
        if table:
            table.status = "occupied"
        stock_payloads = _stock_touch_payloads(stock_touched, stock_flipped)
        _commit_order_write(db)
        db.refresh(db_order)
    except BaseException:
        if db.in_transaction():
            db.rollback()
        raise
    if table and previous_status != table.status:
        await _broadcast_table_status_changed(request, table)
    full_order = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(Order.id == db_order.id)
        .first()
    )
    payload = OrderResponseDetail.model_validate(full_order)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast("order_created", payload.model_dump(mode="json"))
        await _broadcast_stock_payloads(manager, stock_payloads)
    return {
        "id": db_order.id,
        "table_number": db_order.table_number,
        "status": db_order.status,
        "total_amount": db_order.total_amount,
    }


@router.get("/orders/", response_model=list[OrderResponseDetail])
def list_orders(
    status: list[str] | None = Query(None, description="Filter by status(es), e.g. status=pending&status=open"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """List orders, optionally filtered by status. Eager-loads items and menu_item to avoid N+1."""
    q = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .order_by(Order.created_at.desc())
    )
    if status:
        q = q.filter(Order.status.in_(status))
    orders = q.all()
    return [OrderResponseDetail.model_validate(o) for o in orders]


@router.get("/orders/active-takeaways", response_model=list[ActiveTakeawayOrderResponse])
def list_active_takeaways(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """
    Return all active (unpaid) takeaway orders with their related order items.
    """
    orders = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(
            Order.order_type == "takeaway",
            Order.status != "paid",
            Order.status != "cancelled",
        )
        .order_by(Order.created_at.desc())
        .all()
    )

    payload: list[ActiveTakeawayOrderResponse] = []
    for order in orders:
        items = [_build_order_item_details_response(oi) for oi in (order.order_items or [])]
        breakdown = _order_price_breakdown(order)
        payload.append(
            ActiveTakeawayOrderResponse(
                id=order.id,
                table_id=getattr(order, "table_id", None),
                order_type=getattr(order, "order_type", "takeaway"),
                customer_name=getattr(order, "customer_name", None),
                waiter_name=_resolve_order_waiter_name(order),
                served_by_name=_resolve_order_served_by_name(order),
                total_amount=float(order.total_amount),
                created_at=order.created_at,
                items=items,
                **breakdown,
            )
        )
    return payload


# Statuses that mean "this table has an order ready for checkout" (Cashier view)
CHECKOUT_ORDER_STATUSES = ("open", "dining", "completed", "pending")

# Prefer newest open order when a single "active" order is still requested.
_STATUS_PRIORITY = {"open": 0, "dining": 1, "completed": 2, "pending": 3}


def _canonical_order_for_table(orders):
    """Newest open/dining order for compatibility with callers that expect one row."""
    if not orders:
        return None
    return min(
        orders,
        key=lambda o: (_STATUS_PRIORITY.get(o.status, 99), -o.id),
    )


def _load_open_orders_for_table(db: Session, table_id: int) -> list[Order]:
    return (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.table),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(
            Order.table_id == table_id,
            Order.status.in_(CHECKOUT_ORDER_STATUSES),
        )
        .order_by(Order.id.asc())
        .all()
    )


def _table_has_other_open_orders(db: Session, table_id: int, exclude_order_ids: set[int]) -> bool:
    q = (
        db.query(Order.id)
        .filter(
            Order.table_id == table_id,
            Order.status.in_(OPEN_ORDER_STATUSES),
        )
    )
    if exclude_order_ids:
        q = q.filter(~Order.id.in_(list(exclude_order_ids)))
    return q.first() is not None


@router.get("/orders/tables", response_model=list[OrderResponseDetail])
def list_orders_by_table(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """List every unpaid dine-in order (multiple Order IDs per table allowed)."""
    q = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(Order.status.in_(CHECKOUT_ORDER_STATUSES))
        .order_by(Order.table_id, Order.id)
    )
    orders = q.all()
    return [
        OrderResponseDetail.model_validate(o)
        for o in orders
        if getattr(o, "table_id", None) is not None
    ]


@router.get("/orders/active-by-table/{table_id}", response_model=list[OrderResponseDetail])
def get_active_order_by_table(
    table_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """All unpaid open orders for a table (each submit = its own Order ID)."""
    orders = _load_open_orders_for_table(db, table_id)
    if not orders:
        # Legacy clients sometimes matched table_number == table_id
        orders = (
            db.query(Order)
            .options(
                joinedload(Order.created_by),
                joinedload(Order.order_items).joinedload(OrderItem.menu_item),
                joinedload(Order.order_items).joinedload(OrderItem.created_by),
            )
            .filter(
                Order.table_number == table_id,
                Order.status.in_(CHECKOUT_ORDER_STATUSES),
            )
            .order_by(Order.id.asc())
            .all()
        )
    if not orders:
        raise HTTPException(status_code=404, detail=f"No order found for table {table_id}")
    return [OrderResponseDetail.model_validate(o) for o in orders]


class OrderStatusUpdate(BaseModel):
    """Request body for updating order status."""

    status: OrderStatusLiteral

    @field_validator("status", mode="before")
    @classmethod
    def normalize_status(cls, v):
        return str(v or "").strip().lower()


@router.put("/orders/{order_id}/status", response_model=OrderStatusUpdateResponse)
async def update_order_status(
    request: Request,
    order_id: int,
    body: OrderStatusUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """Update an order's status (e.g. completed). Broadcasts order_updated via WebSocket."""
    order = (
        db.query(Order)
        .options(joinedload(Order.order_items))
        .filter(Order.id == order_id)
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    normalized_status = (body.status or "").strip().lower()
    current_status = str(getattr(order, "status", "") or "").strip().lower()
    # FR-QA-1: a settled/voided bill is final (money is already recorded).
    if current_status in ("paid", "completed", "cancelled") and normalized_status != current_status:
        raise HTTPException(
            status_code=400,
            detail=f"Order is already {current_status}; its status cannot be changed",
        )
    # FR-QA-2: this endpoint is not a way around checkout.
    if normalized_status == "paid":
        raise HTTPException(
            status_code=400,
            detail="Use checkout to pay an order (it records the payment and voucher)",
        )
    if normalized_status == "completed" and current_status != "paid":
        raise HTTPException(
            status_code=400,
            detail="Unpaid order cannot be marked completed without full payment; use checkout",
        )
    if normalized_status == "completed" and current_user.role not in CHECKOUT_ROLES:
        raise HTTPException(
            status_code=403,
            detail="Only cashier or admin can complete an order",
        )
    released_table = None
    if normalized_status == "cancelled":
        _require_order_cancel_role(current_user)
        released_table = _cancel_order_items_and_release_table(
            db, order, actor=current_user
        )
    else:
        order.status = normalized_status

    db.commit()
    db.refresh(order)
    if released_table:
        await _broadcast_table_status_changed(request, released_table)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast("order_updated", {"id": order.id, "status": order.status})
    return {"id": order.id, "status": order.status}


@router.post("/orders/{order_id}/cancel", response_model=OrderStatusUpdateResponse)
async def cancel_order(
    request: Request,
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ORDER_CANCEL_ROLES)),
):
    """Cancel an entire active order, release its table if any, and broadcast realtime updates."""
    _require_order_cancel_role(current_user)
    order = (
        db.query(Order)
        .options(joinedload(Order.order_items))
        .filter(Order.id == order_id)
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    order_status = str(getattr(order, "status", "") or "").strip().lower()
    if order_status == "paid":
        raise HTTPException(status_code=400, detail="Cannot cancel a paid order")
    if order_status == "cancelled":
        raise HTTPException(status_code=400, detail="Order is already cancelled")

    released_table = _cancel_order_items_and_release_table(
        db, order, actor=current_user
    )
    db.commit()
    db.refresh(order)
    await _broadcast_order_cancelled(request, order, released_table)
    return {"id": order.id, "status": order.status}


def _daily_history_line(oi: OrderItem) -> DailyOrderHistoryLine:
    raw_mods = getattr(oi, "selected_modifiers", None) or []
    modifiers: list[SelectedModifier] = []
    for raw in raw_mods:
        if isinstance(raw, SelectedModifier):
            modifiers.append(raw)
            continue
        if not isinstance(raw, dict):
            continue
        try:
            modifiers.append(SelectedModifier.model_validate(raw))
        except Exception:
            name = str(raw.get("name") or "").strip()
            if not name:
                continue
            modifiers.append(
                SelectedModifier(
                    name=name,
                    price=float(raw.get("price") or 0.0),
                    group=raw.get("group"),
                    quantity=max(1, int(raw.get("quantity") or 1)),
                    linked_menu_item_id=raw.get("linked_menu_item_id"),
                )
            )
    from services.order_history import cancelled_by_display_name

    return DailyOrderHistoryLine(
        id=int(oi.id),
        menu_item_name=_display_menu_item_name(oi),
        quantity=int(getattr(oi, "quantity", 1) or 1),
        subtotal=float(getattr(oi, "subtotal", 0.0) or 0.0),
        is_takeaway=bool(getattr(oi, "is_takeaway", False)),
        selected_modifiers=modifiers,
        note=(getattr(oi, "note", None) or getattr(oi, "special_instructions", None)),
        item_status=_normalized_item_status_value(getattr(oi, "item_status", None)),
        cancelled_by_name=cancelled_by_display_name(oi),
        cancelled_at=getattr(oi, "cancelled_at", None),
    )


def _build_daily_history_response(
    day_label: str,
    orders: list[Order],
    *,
    list_status: str = "paid",
) -> DailyOrderHistoryResponse:
    from services.order_history import (
        cancelled_amount,
        cashier_display_name,
        history_lines_for_order,
        item_discount_total,
        order_cancel_scope,
        order_discount_amount,
    )

    normalized_list = (list_status or "paid").strip().lower() or "paid"
    payload: list[DailyOrderHistoryOrder] = []
    grand = 0.0
    for order in orders:
        total = float(getattr(order, "total_amount", 0.0) or 0.0)
        void_total = cancelled_amount(order)
        # Cancelled list grand total = money voided; paid/all = charged totals.
        grand += void_total if normalized_list == "cancelled" else total
        dtype = (getattr(order, "discount_type", None) or "").strip().lower() or None
        dval = float(getattr(order, "discount_value", 0.0) or 0.0)
        payload.append(
            DailyOrderHistoryOrder(
                id=int(order.id),
                voucher_no=order.voucher_no,
                status=str(getattr(order, "status", "") or ""),
                cancel_scope=order_cancel_scope(order),
                created_at=order.created_at,
                total_amount=total,
                cancelled_amount=void_total,
                order_type=getattr(order, "order_type", "dine_in") or "dine_in",
                customer_name=getattr(order, "customer_name", None),
                table_id=getattr(order, "table_id", None),
                payment_method=getattr(order, "payment_method", None),
                cash_amount=getattr(order, "cash_amount", None),
                kpay_amount=getattr(order, "kpay_amount", None),
                mmqr_amount=getattr(order, "mmqr_amount", None),
                mobile_money_amount=getattr(order, "mobile_money_amount", None),
                cashier_name=cashier_display_name(order),
                order_discount_type=dtype if dtype in ("percentage", "amount") else None,
                order_discount_value=dval if dtype in ("percentage", "amount") else 0.0,
                order_discount_amount=order_discount_amount(order),
                item_discount_total=item_discount_total(order),
                items=[
                    _daily_history_line(oi)
                    for oi in history_lines_for_order(order, list_status=normalized_list)  # type: ignore[arg-type]
                ],
            )
        )
    return DailyOrderHistoryResponse(
        date=day_label,
        orders=payload,
        order_count=len(payload),
        grand_total=_round_money(grand),
    )


_DISCOUNT_FILTERS = ("all", "order", "item", "any")
_HISTORY_STATUS_FILTERS = ("paid", "cancelled", "all")


def _normalize_history_status(raw: str) -> str:
    return (raw or "paid").strip().lower() or "paid"


def _assert_history_day_allowed(user: User, day) -> None:
    """Account is bounded to the same 90-day lookback as its reports (FR-A3)."""
    if str(getattr(user, "role", "") or "").strip().lower() != "account":
        return
    from services.report_access import (
        ACCOUNT_ACCESS_DENIED_DETAIL,
        account_oldest_allowed_start,
    )

    if day < account_oldest_allowed_start():
        raise HTTPException(status_code=400, detail=ACCOUNT_ACCESS_DENIED_DETAIL)


@router.get("/orders/daily-history", response_model=DailyOrderHistoryResponse)
def list_daily_order_history(
    date: str = Query(..., description="Calendar day YYYY-MM-DD"),
    discount: str = Query(
        "all",
        description="Filter: all | order (checkout discount) | item (line discount) | any",
    ),
    status: str = Query(
        "paid",
        description="paid (default) | cancelled | all",
    ),
    cashier_id: int | None = Query(
        None,
        description="Only this cashier: checkout (paid) / voided a line (cancelled)",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ORDER_HISTORY_ROLES)),
):
    """Daily orders for one day (root/admin/cashier/account; account ≤ 90 days)."""
    from services.order_history import query_daily_orders

    try:
        day = parse_history_date(date)
    except ValueError:
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD") from None
    normalized = (discount or "all").strip().lower()
    if normalized not in _DISCOUNT_FILTERS:
        raise HTTPException(
            status_code=422,
            detail="discount must be one of: all, order, item, any",
        )
    status_norm = _normalize_history_status(status)
    if status_norm not in _HISTORY_STATUS_FILTERS:
        raise HTTPException(
            status_code=422,
            detail="status must be one of: paid, cancelled, all",
        )
    _assert_history_day_allowed(current_user, day)
    orders = query_daily_orders(
        db, day, status=status_norm, discount=normalized, cashier_id=cashier_id  # type: ignore[arg-type]
    )
    return _build_daily_history_response(
        day.isoformat(), orders, list_status=status_norm
    )


@router.get("/orders/daily-vouchers", response_model=DailyVoucherHistoryResponse)
def list_daily_voucher_history(
    date: str = Query(..., description="Calendar day YYYY-MM-DD (Myanmar voucher day)"),
    discount: str = Query(
        "all",
        description="Filter: all | order | item | any",
    ),
    cashier_id: int | None = Query(None, description="Only vouchers this cashier checked out"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ORDER_HISTORY_ROLES)),
):
    """Paid vouchers for one day, grouped by voucher number (account ≤ 90 days)."""
    from services.order_history import build_daily_voucher_rows, query_daily_orders

    try:
        day = parse_history_date(date)
    except ValueError:
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD") from None
    normalized = (discount or "all").strip().lower()
    if normalized not in _DISCOUNT_FILTERS:
        raise HTTPException(
            status_code=422,
            detail="discount must be one of: all, order, item, any",
        )
    _assert_history_day_allowed(current_user, day)
    orders = query_daily_orders(
        db, day, status="paid", discount=normalized, cashier_id=cashier_id  # type: ignore[arg-type]
    )
    rows = build_daily_voucher_rows(orders)
    grand = add_kyat(*(r["total_amount"] or 0.0 for r in rows))
    return DailyVoucherHistoryResponse(
        date=day.isoformat(),
        vouchers=[DailyVoucherHistoryRow(**r) for r in rows],
        voucher_count=len(rows),
        grand_total=grand,
    )


@router.get("/orders/history-cashiers", response_model=list[HistoryCashierOption])
def list_history_cashier_options(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ORDER_HISTORY_ROLES)),
):
    """Cashier dropdown for Order / Voucher / Cancelled history."""
    from services.order_history import list_history_cashiers

    return [
        HistoryCashierOption(id=int(u.id), username=str(u.username), role=str(u.role))
        for u in list_history_cashiers(db)
    ]


@router.get("/orders/daily-history/export")
def export_daily_order_history_excel(
    date: str = Query(..., description="Calendar day YYYY-MM-DD"),
    discount: str = Query(
        "all",
        description="Filter: all | order | item | any",
    ),
    status: str = Query(
        "paid",
        description="paid | cancelled | all",
    ),
    cashier_id: int | None = Query(None, description="Only this cashier (see daily-history)"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ORDER_HISTORY_ROLES)),
):
    """Download daily orders as .xlsx (one row per line item)."""
    from services.order_history import query_daily_orders

    try:
        day = parse_history_date(date)
    except ValueError:
        raise HTTPException(status_code=422, detail="date must be YYYY-MM-DD") from None
    normalized = (discount or "all").strip().lower()
    if normalized not in _DISCOUNT_FILTERS:
        raise HTTPException(
            status_code=422,
            detail="discount must be one of: all, order, item, any",
        )
    status_norm = _normalize_history_status(status)
    if status_norm not in _HISTORY_STATUS_FILTERS:
        raise HTTPException(
            status_code=422,
            detail="status must be one of: paid, cancelled, all",
        )
    _assert_history_day_allowed(current_user, day)
    orders = query_daily_orders(
        db, day, status=status_norm, discount=normalized, cashier_id=cashier_id  # type: ignore[arg-type]
    )
    content = build_daily_history_xlsx(
        orders, day, list_status=status_norm  # type: ignore[arg-type]
    )
    filename = f"order-history-{day.isoformat()}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _build_order_details_response(order: Order) -> OrderDetailsResponse:
    """Shared by GET /orders/{id}/details and PUT /orders/{id}/items/{item_id}/status."""
    items = [_build_order_item_details_response(oi) for oi in order.order_items]
    breakdown = _order_price_breakdown(order)
    return OrderDetailsResponse(
        id=order.id,
        table_id=getattr(order, "table_id", None),
        table_number=getattr(order, "table_number", None),
        order_type=getattr(order, "order_type", "dine_in"),
        customer_name=getattr(order, "customer_name", None),
        status=order.status,
        voucher_no=order.voucher_no,
        total_amount=float(order.total_amount),
        tax_amount=float(getattr(order, "tax_amount", 0.0) or 0.0),
        discount_type=getattr(order, "discount_type", None),
        discount_value=float(getattr(order, "discount_value", 0.0) or 0.0),
        created_at=order.created_at,
        waiter_name=_resolve_order_waiter_name(order),
        served_by_name=_resolve_order_served_by_name(order),
        items=items,
        **breakdown,
    )


@router.get("/orders/{order_id}/details", response_model=OrderDetailsResponse)
def get_order_details(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    order = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(Order.id == order_id)
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    return _build_order_details_response(order)


@router.put("/orders/{order_id}/items/{item_id}/status", response_model=OrderDetailsResponse)
async def update_order_item_status(
    request: Request,
    order_id: int,
    item_id: int,
    body: OrderItemStatusUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    order = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(Order.id == order_id)
        .first()
    )
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    oi = next((item for item in (order.order_items or []) if item.id == item_id), None)
    if not oi:
        raise HTTPException(status_code=404, detail="Order item not found")

    normalized_status = (body.status or "").strip().lower()
    allowed = {"pending", "cooking", "served", "cancelled"}
    if normalized_status not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status '{body.status}'. Allowed: pending, cooking, served, cancelled",
        )
    order_status = str(getattr(order, "status", "") or "").strip().lower()
    if normalized_status == "cancelled":
        _require_order_cancel_role(current_user)
        # Spec: item cancel is for active unpaid orders only (money already settled otherwise).
        if order_status in ("paid", "cancelled"):
            raise HTTPException(
                status_code=400,
                detail="Cannot cancel items on a paid or cancelled order",
            )
        _stamp_line_cancelled(oi, current_user)
    else:
        oi.item_status = normalized_status
    # Paid orders store tax-inclusive totals from checkout; never overwrite with pre-tax recalculation.
    if order_status != "paid":
        order.total_amount = _recalculate_order_total_excluding_cancelled(order)

    released_table = None
    order_auto_cancelled = False
    if normalized_status == "cancelled":
        released_table, order_auto_cancelled = _release_table_if_order_fully_cancelled(db, order)

    db.commit()
    updated_order = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(Order.id == order_id)
        .first()
    )
    if not updated_order:
        raise HTTPException(status_code=404, detail="Order not found after update")

    if order_auto_cancelled:
        await _broadcast_order_cancelled(request, updated_order, released_table)
    else:
        if released_table:
            await _broadcast_table_status_changed(request, released_table)

        manager = getattr(request.app.state, "ws_manager", None)
        if manager:
            await manager.broadcast(
                "table_grid_updated",
                {
                    "refresh": True,
                    "order_id": order_id,
                    "item_id": item_id,
                    "table_id": updated_order.table_id,
                    "item_status": _normalized_item_status_value(getattr(oi, "item_status", None)),
                    "total_amount": float(updated_order.total_amount),
                },
            )
            await manager.broadcast(
                "order_updated",
                {
                    "id": updated_order.id,
                    "status": updated_order.status,
                    "total_amount": float(updated_order.total_amount),
                },
            )
            if (updated_order.order_type or "").strip().lower() == "takeaway":
                await manager.broadcast(
                    "takeaways_updated",
                    {
                        "order_id": updated_order.id,
                        "order_type": updated_order.order_type,
                        "status": updated_order.status,
                        "total_amount": float(updated_order.total_amount),
                    },
                )

    return _build_order_details_response(updated_order)


@router.post("/orders/submit", response_model=OrderSubmitResponse)
async def submit_order(
    request: Request,
    body: OrderSubmitRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """
    Submit order endpoint supporting:
    - dine_in: always a **new** Order ID (same table may have many unpaid orders; no batches)
    - takeaway: new order, or append when ``order_id`` is set

    Emits WebSocket ``new_order_batch`` with the new lines (batch_number always 1 for dine-in).
    """
    if not body.items:
        raise HTTPException(status_code=400, detail="Order must have at least one item")

    normalized_order_type = (body.order_type or "dine_in").strip().lower()
    if normalized_order_type not in ("dine_in", "takeaway"):
        raise HTTPException(status_code=400, detail="order_type must be 'dine_in' or 'takeaway'")
    if body.order_id is not None and normalized_order_type != "takeaway":
        raise HTTPException(status_code=400, detail="order_id is only valid for takeaway append")

    # Serialize table-order / checkout-adjacent writes on SQLite.
    from services.sqlite_lock import begin_immediate_async

    # Heal live DBs that still carry the old partial UNIQUE indexes (Order-ID bills).
    _ensure_multi_order_table_indexes(db)
    await begin_immediate_async(db)

    try:
        # Retry of a submit the server already saved (lost response): answer with the
        # first result. Checked inside the write lock so two racing retries cannot both pass.
        from services import submit_idempotency

        replay = submit_idempotency.find_replay(db, current_user.id, body)
        if replay is not None:
            db.rollback()
            return OrderSubmitResponse(
                id=replay.order_id,
                table_number=replay.table_number,
                total_amount=_round_money(replay.total_amount),
                is_new_order=bool(replay.is_new_order),
                message=replay.message,
                warning=None,
            )

        table = None
        table_number = None
        order = None

        if normalized_order_type == "dine_in":
            if body.table_id is None:
                raise HTTPException(status_code=400, detail="table_id is required for dine_in orders")
            table = db.query(Table).filter(Table.id == body.table_id).first()
            if not table:
                raise HTTPException(status_code=404, detail=f"Table id {body.table_id} not found")
            table_number = _table_number_from_table(table)
            # Never append: each dine-in submit gets a fresh Order ID.
            order = None
        elif body.order_id is not None:
            order = (
                db.query(Order)
                .filter(
                    Order.id == body.order_id,
                    Order.order_type == "takeaway",
                    Order.table_id.is_(None),
                    Order.status.in_(OPEN_ORDER_STATUSES),
                )
                .first()
            )
            if not order:
                raise HTTPException(
                    status_code=404,
                    detail=f"Active takeaway order id {body.order_id} not found",
                )

        is_new_order = order is None

        # Stock gate before insert; decrement after sold-out checks (same transaction).
        from services.menu_stock import apply_submit_stock, assert_stock_for_lines

        assert_stock_for_lines(db, body.items)

        prepared_lines: list[dict[str, Any]] = []
        batch_total = 0.0
        for line in body.items:
            menu_item = (
                db.query(MenuItem)
                .options(joinedload(MenuItem.category))
                .filter(MenuItem.id == line.menu_item_id, MenuItem.is_deleted.is_(False))
                .first()
            )
            if not menu_item:
                raise HTTPException(status_code=404, detail=f"Menu item id {line.menu_item_id} not found")
            if not bool(getattr(menu_item, "is_available", True)):
                raise HTTPException(
                    status_code=400,
                    detail=f"'{menu_item.name}' is sold out.",
                )
            if line.quantity < 1:
                raise HTTPException(status_code=400, detail=f"Quantity for {menu_item.name} must be at least 1")
            selected_modifiers = _selected_modifiers_payload(line.selected_modifiers, menu_item, db)
            is_takeaway = bool(getattr(line, "is_takeaway", False))
            base_price, unit_discount, unit_tax, subtotal = _calculate_order_line_pricing(
                menu_item,
                is_takeaway=is_takeaway,
                quantity=line.quantity,
                selected_modifiers=selected_modifiers,
            )
            note_value = (line.note or line.special_instructions or "").strip() or None
            batch_total = _round_money(batch_total + subtotal)
            category = getattr(menu_item, "category", None)
            prepared_lines.append(
                {
                    "menu_item": menu_item,
                    "quantity": line.quantity,
                    "subtotal": subtotal,
                    "selected_modifiers": selected_modifiers,
                    "note": note_value,
                    "base_price": base_price,
                    "unit_discount": unit_discount,
                    "unit_tax": unit_tax,
                    "is_takeaway": is_takeaway,
                    "printer_route": resolve_printer_route(getattr(category, "printer_route", None)),
                }
            )

        # Decrement after sold-out validation so a 0→unavailable flip does not block this submit.
        stock_touched, stock_flipped = apply_submit_stock(db, body.items)

        if order is None:
            order = Order(
                table_id=table.id if table else None,
                table_number=table_number,
                order_type=normalized_order_type,
                customer_name=(body.customer_name or "").strip() or None,
                status="open",
                total_amount=0.0,
                created_by_id=current_user.id,
            )
            db.add(order)
            db.flush()
            new_batch_number = 1
        else:
            # Takeaway append only: keep batch_number bump for slip grouping compat.
            current_max_batch = (
                db.query(func.max(OrderItem.batch_number))
                .filter(OrderItem.order_id == order.id)
                .scalar()
            )
            current_max_batch = current_max_batch or 1
            new_batch_number = current_max_batch + 1

        batch_items_detail: list[OrderItemDetail] = []
        # One entry per submitted line (modifiers stay under that line — Pattern A).
        # Whether they print as separate slips or one combined slip is decided below.
        print_jobs: list[tuple[str, dict[str, Any]]] = []
        # Same order as print_jobs: the order line each slip belongs to.
        print_job_lines: list[OrderItem] = []
        print_meta: dict[str, Any] = {
            "table_number": table_number if table_number is not None else None,
            "order_id": None,  # filled after order exists
            "date": "",
            "batch_number": new_batch_number,
        }

        for prepared in prepared_lines:
            menu_item = prepared["menu_item"]
            order_line = OrderItem(
                order_id=order.id,
                menu_item_id=menu_item.id,
                quantity=prepared["quantity"],
                subtotal=_round_money(prepared["subtotal"]),
                batch_number=new_batch_number,
                batch_status="pending",
                created_by_id=current_user.id,
                selected_modifiers=prepared["selected_modifiers"],
                note=prepared["note"],
                special_instructions=prepared["note"],
                menu_item_name_at_sale=menu_item.name,
                unit_price_at_sale=prepared["base_price"],
                unit_discount_at_sale=prepared["unit_discount"],
                unit_tax_at_sale=prepared["unit_tax"],
                category_name_at_sale=getattr(getattr(menu_item, "category", None), "name", None),
                is_takeaway=prepared["is_takeaway"],
            )
            db.add(order_line)
            db.flush()
            print_job_lines.append(order_line)
            batch_items_detail.append(
                OrderItemDetail(
                    id=order_line.id,
                    menu_item_name=menu_item.name,
                    quantity=prepared["quantity"],
                    subtotal=prepared["subtotal"],
                    unit_price_at_sale=prepared["base_price"],
                    unit_discount_at_sale=prepared["unit_discount"],
                    unit_tax_at_sale=prepared["unit_tax"],
                    batch_number=new_batch_number,
                    menu_item_image_url=getattr(menu_item, "image_url", None),
                    waiter_name=current_user.username,
                    selected_modifiers=prepared["selected_modifiers"],
                    note=prepared["note"],
                    special_instructions=prepared["note"],
                    is_takeaway=prepared["is_takeaway"],
                )
            )
            print_jobs.append(
                (
                    prepared["printer_route"],
                    {
                        "item_name": menu_item.name,
                        "quantity": prepared["quantity"],
                        "note": prepared["note"],
                        "selected_modifiers": prepared["selected_modifiers"],
                        "is_takeaway": prepared["is_takeaway"],
                    },
                )
            )

        # Update order running total and persist
        order.total_amount = _round_money(float(order.total_amount) + batch_total)
        previous_status = table.status if table else None
        if table:
            table.status = "occupied"
        stock_payloads = _stock_touch_payloads(stock_touched, stock_flipped)
        response_message = (
            (
                f"New takeaway order created for {order.customer_name or 'Walk-in'}"
                if is_new_order
                else f"Items added to takeaway order for {order.customer_name or 'Walk-in'} (batch {new_batch_number})"
            )
            if normalized_order_type == "takeaway"
            else (
                f"New order created for Table {table.name_or_number}"
                if is_new_order
                else f"Items added to Table {table.name_or_number}'s existing order (batch {new_batch_number})"
            )
        )
        # The retry key is saved in the same transaction as the order: both or neither.
        submit_idempotency.record(
            db, current_user.id, body, order, is_new_order=is_new_order, message=response_message
        )
        _commit_order_write(db)
        db.refresh(order)
    except BaseException:
        if db.in_transaction():
            db.rollback()
        raise

    print_meta["order_id"] = order.id
    from services.slip_time import format_slip_datetime

    print_meta["date"] = format_slip_datetime(order.created_at) or ""
    # Slip header = the table's configured name (same as the receipt), never its id.
    print_meta["table_number"] = (
        _table_print_label(table)
        if table is not None
        else (order.customer_name or "Takeaway")
    )

    # Broadcast this batch only for Kitchen (KDS)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast(
            "new_order_batch",
            {
                "order_id": order.id,
                "order_type": normalized_order_type,
                "table_id": table.id if table else None,
                "table_number": table_number,
                "batch_number": new_batch_number,
                "is_new_order": is_new_order,
                "created_at": order.created_at.isoformat(),
                "items": [d.model_dump(mode="json") for d in batch_items_detail],
            },
        )
    if table and previous_status != table.status:
        await _broadcast_table_status_changed(request, table)
    if manager:
        await _broadcast_stock_payloads(manager, stock_payloads)

    # Order is already saved. Kitchen slips are recorded and queued per printer
    # (specs/feature-print-queue); the request does not wait for the printer.
    # `warning` carries the offline pre-check; send failures arrive later as
    # print_status='failed' + WebSocket `print_job_updated`.
    print_warning: str | None = None
    if print_jobs:
        routes_used = {route for route, _ in print_jobs}
        # TCP probes run in worker threads: an unplugged printer must not freeze the loop.
        health_results = await check_routes_health_async(db, routes_used)
        print_warning = warning_for_offline_routes(health_results)

        try:
            order_type_value = getattr(order, "order_type", "dine_in")
            customer_name_value = getattr(order, "customer_name", None)
            await begin_immediate_async(db)
            # per_item: one slip per line; combined: one slip per printer route
            # (specs/feature-kitchen-slip-mode).
            jobs = create_kitchen_jobs_for_batch(
                db,
                slip_mode=load_kitchen_slip_mode(db),
                copies=load_kitchen_slip_copies(db),
                order_id=print_meta["order_id"],
                lines=[
                    (printer_route, item_payload, order_line.id)
                    for (printer_route, item_payload), order_line in zip(
                        print_jobs, print_job_lines, strict=True
                    )
                ],
                table_number=print_meta["table_number"],
                date=print_meta["date"],
                batch_number=print_meta["batch_number"],
                order_type=order_type_value,
                customer_name=customer_name_value,
                waiter_name=getattr(current_user, "username", None),
            )
            db.commit()
            await enqueue_print_jobs(db, [job.id for job in jobs])
        except Exception as exc:
            db.rollback()
            reason = str(exc).strip() or exc.__class__.__name__
            logger.exception(
                "Kitchen slips could not be queued order_id=%s", print_meta["order_id"]
            )
            get_print_logger().error(
                "Kitchen slips could not be queued order_id=%s: %s",
                print_meta["order_id"],
                reason,
            )
            fail_msg = (
                f"Order was saved, but kitchen slips could not be queued: {reason}"
            )
            print_warning = (
                f"{print_warning} | {fail_msg}" if print_warning else fail_msg
            )

    return OrderSubmitResponse(
        id=order.id,
        table_number=order.table_number,
        total_amount=_round_money(order.total_amount),
        is_new_order=is_new_order,
        message=response_message,
        warning=print_warning,
    )


@router.post("/orders/{order_id}/checkout", response_model=OrderCheckoutResponse)
@router.put("/orders/{order_id}/checkout", response_model=OrderCheckoutResponse)
async def checkout_order(
    request: Request,
    order_id: int,
    body: OrderCheckoutRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(CHECKOUT_ROLES)),
):
    """
    Finalize payment for an order with optional order-level discount:
    - Recalculate subtotal from order items
    - Apply discount_type/discount_value if provided
    - Ensure final total is never below 0
    - Validate amount_tendered >= final total
    - Set status = 'paid' and store payment + discount details
    - Optionally queue the receipt when issue_receipt=true (never rolls back payment;
      a failed print is recorded on its print job, see specs/feature-print-queue)
    """
    # Serialize writers on SQLite so two cashiers cannot both pass the open-status
    # check and double-settle (file-DB / multi-station Wi-Fi).
    from services.sqlite_lock import begin_immediate_async

    await begin_immediate_async(db)
    try:
        order = (
            db.query(Order)
            .options(
                joinedload(Order.created_by),
                joinedload(Order.table),
                joinedload(Order.order_items).joinedload(OrderItem.menu_item),
                joinedload(Order.order_items).joinedload(OrderItem.created_by),
            )
            .filter(Order.id == order_id)
            .first()
        )
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        order_status = str(getattr(order, "status", "") or "").strip().lower()
        if order_status == "paid":
            raise HTTPException(status_code=400, detail="Order is already paid")
        if order_status == "cancelled":
            raise HTTPException(status_code=400, detail="Cannot checkout a cancelled order")

        if body.issue_receipt and body.printer_id is not None:
            from models import Printer
            from services.printing.settings import seed_default_printers

            seed_default_printers(db)
            selected = (
                db.query(Printer)
                .filter(
                    Printer.id == body.printer_id,
                    Printer.role == "cashier",
                    Printer.is_active.is_(True),
                )
                .first()
            )
            if selected is None:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or inactive cashier printer",
                )

        subtotal = _round_money(sum(
            float(getattr(i, "subtotal", 0.0) or 0.0)
            for i in (order.order_items or [])
            if _normalized_item_status_value(getattr(i, "item_status", None)) != "cancelled"
        ))
        normalized_discount_type = (body.discount_type or "").strip().lower() or None
        discount_value = float(body.discount_value or 0.0)
        if discount_value < 0:
            raise HTTPException(status_code=400, detail="discount_value cannot be negative")
        if normalized_discount_type not in (None, "percentage", "amount"):
            raise HTTPException(status_code=400, detail="discount_type must be 'percentage' or 'amount'")

        discount_amount = 0.0
        if normalized_discount_type == "percentage" and discount_value > 0:
            discount_amount = percent_of_kyat(subtotal, discount_value)
        elif normalized_discount_type == "amount" and discount_value > 0:
            discount_amount = min(_round_money(discount_value), subtotal)

        tax_amount = _order_lines_tax_total(order)
        final_total = subtract_kyat(subtotal, discount_amount, floor_zero=True)

        payment = _resolve_checkout_payment(body, final_total)
        tendered = payment["amount_tendered"]
        change = payment["change_amount"]

        # For takeaway orders, table_id is NULL, so skip table status update safely.
        table = db.query(Table).filter(Table.id == order.table_id).first() if order.table_id is not None else None
        previous_status = table.status if table else None
        # Payment and voucher number are saved in one transaction. If another checkout took
        # the same number at the same moment (unique index), start over with the next one;
        # the payment is never lost because of a number clash (specs/feature-voucher-number).
        # Stock (opt-in) is decremented in the same transaction — only after payment is valid.
        stock_flipped: list = []
        paid_at = datetime.utcnow()
        for attempt in range(1, MAX_VOUCHER_ATTEMPTS + 1):
            order.total_amount = _round_money(final_total)
            order.discount_type = normalized_discount_type
            if normalized_discount_type == "percentage":
                order.discount_value = round(discount_value, 2)
            elif normalized_discount_type == "amount":
                order.discount_value = _round_money(discount_value)
            else:
                order.discount_value = 0.0
            order.payment_method = payment["payment_method"]
            order.cash_amount = payment["cash_amount"]
            order.kpay_amount = payment["kpay_amount"]
            order.mmqr_amount = payment["mmqr_amount"]
            order.mobile_money_amount = payment["mobile_money_amount"]
            order.amount_tendered = _round_money(tendered)
            order.change_amount = _round_money(change)
            order.tax_amount = _round_money(tax_amount)
            order.status = "paid"
            order.paid_at = paid_at
            order.checked_out_by_id = current_user.id
            order.cashier_name = (body.cashier_name or "").strip() or current_user.username
            if table and not _table_has_other_open_orders(db, int(table.id), {int(order.id)}):
                table.status = "available"
            try:
                # Clear so a retry after clash re-picks the next sequence.
                order.voucher_date = None
                order.voucher_seq = None
                assign_voucher(db, order)
                from services.menu_stock import apply_checkout_stock

                stock_flipped = apply_checkout_stock(db, order)
                db.commit()
                break
            except HTTPException:
                db.rollback()
                raise
            except IntegrityError as exc:
                db.rollback()
                detail = f"{getattr(exc, 'orig', '')} {exc}".lower()
                if "voucher" not in detail:
                    raise
                order.voucher_date = None
                order.voucher_seq = None
                if attempt == MAX_VOUCHER_ATTEMPTS:
                    logger.error("Voucher number clash on order %s after %s attempts", order_id, attempt)
                    raise HTTPException(
                        status_code=503,
                        detail="Could not issue a voucher number, please try the payment again",
                    ) from exc
        db.refresh(order)
    except BaseException:
        if db.in_transaction():
            db.rollback()
        raise
    if table and previous_status != table.status:
        await _broadcast_table_status_changed(request, table)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        payload = {
            "order_id": order.id,
            "order_type": (order.order_type or "dine_in"),
            "status": order.status,
            "table_id": order.table_id,
        }
        await manager.broadcast(
            "order_updated",
            {"id": order.id, "status": order.status, "table_id": order.table_id},
        )
        await manager.broadcast("order_completed", payload)
        if (order.order_type or "").strip().lower() == "takeaway":
            await manager.broadcast("takeaways_updated", payload)
        for item in stock_flipped:
            await manager.broadcast(
                "menu_item_availability_toggled",
                MenuItemResponse.model_validate(item).model_dump(mode="json"),
            )

    # Re-load relationships for receipt + response after commit.
    order = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.table),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(Order.id == order_id)
        .first()
    )
    detail = OrderResponseDetail.model_validate(order)
    warning: str | None = None
    if body.issue_receipt:
        try:
            receipt_items = [_receipt_item_dict(oi) for oi in _active_order_items(order)]
            order_type = (getattr(order, "order_type", None) or "dine_in").strip().lower()
            if order_type == "takeaway":
                customer = (getattr(order, "customer_name", None) or "").strip()
                location_label = customer or f"Takeaway #{order.id}"
            else:
                table_name = getattr(getattr(order, "table", None), "name_or_number", None)
                location_label = str(table_name) if table_name is not None else f"Table #{getattr(order, 'table_id', '')}"

            from services.slip_time import format_slip_datetime

            # Invoice Time = checkout/pay moment (not order check-in / created_at).
            created_at_str = format_slip_datetime(datetime.utcnow())
            # Receipt footer: Subtotal = base+modifiers, Discount = item+order,
            # Tax separate, Grand = payable (line totals − order discount).
            # Payment math above stays on tax-inclusive line subtotals.
            money = _order_price_breakdown(order)
            receipt_subtotal = money["breakdown_subtotal"]
            receipt_discount = _round_money(
                money["breakdown_discount_total"] + discount_amount
            )
            receipt_tax = money["breakdown_tax_total"]
            # Record + queue the receipt. Briefly wait so a fast LAN/Windows
            # failure can populate warning; payment is already committed.
            receipt_job = create_receipt_job(
                db,
                order_id=order.id,
                printer_id=body.printer_id,
                receipt={
                    "order_id": order.id,
                    "served_by": detail.waiter_name,
                    "cashier_name": getattr(order, "cashier_name", None),
                    "location_label": location_label,
                    "items": receipt_items,
                    "subtotal": receipt_subtotal,
                    "discount_amount": receipt_discount,
                    "tax_amount": receipt_tax,
                    "grand_total": _round_money(final_total),
                    "payment_method": payment["payment_method"],
                    "amount_tendered": _round_money(tendered),
                    "change_amount": _round_money(change),
                    "cash_amount": payment["cash_amount"],
                    "kpay_amount": payment["kpay_amount"],
                    "mmqr_amount": payment["mmqr_amount"],
                    "mobile_money_amount": payment["mobile_money_amount"],
                    "voucher_no": order.voucher_no,
                    "created_at": created_at_str,
                },
            )
            db.commit()
            await enqueue_print_jobs(db, [receipt_job.id])
            finished = await wait_for_job_terminal(db, receipt_job.id)
            warning = receipt_warning_for_job(finished)
        except Exception as exc:
            db.rollback()
            reason = str(exc).strip() or exc.__class__.__name__
            logger.exception("Cashier receipt could not be queued for order %s", order_id)
            get_print_logger().error(
                "Cashier receipt could not be queued order_id=%s printer_id=%s: %s",
                order_id,
                body.printer_id,
                reason,
            )
            warning = f"Receipt was not printed: {reason}"

    return OrderCheckoutResponse(**detail.model_dump(), warning=warning)


@router.post(
    "/orders/checkout-by-table/{table_id}",
    response_model=TableCheckoutResponse,
)
@router.put(
    "/orders/checkout-by-table/{table_id}",
    response_model=TableCheckoutResponse,
)
async def checkout_orders_by_table(
    request: Request,
    table_id: int,
    body: OrderCheckoutRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(CHECKOUT_ROLES)),
):
    """Pay every unpaid order on a table under one voucher and one receipt."""
    from services.sqlite_lock import begin_immediate_async

    await begin_immediate_async(db)
    try:
        table = db.query(Table).filter(Table.id == table_id).first()
        if not table:
            raise HTTPException(status_code=404, detail="Table not found")

        orders = _load_open_orders_for_table(db, table_id)
        if not orders:
            raise HTTPException(status_code=404, detail=f"No unpaid orders for table {table_id}")

        for order in orders:
            status = str(getattr(order, "status", "") or "").strip().lower()
            if status == "paid":
                raise HTTPException(status_code=400, detail=f"Order {order.id} is already paid")
            if status == "cancelled":
                raise HTTPException(
                    status_code=400, detail=f"Cannot checkout cancelled order {order.id}"
                )

        if body.issue_receipt and body.printer_id is not None:
            from models import Printer
            from services.printing.settings import seed_default_printers

            seed_default_printers(db)
            selected = (
                db.query(Printer)
                .filter(
                    Printer.id == body.printer_id,
                    Printer.role == "cashier",
                    Printer.is_active.is_(True),
                )
                .first()
            )
            if selected is None:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or inactive cashier printer",
                )

        own_subtotals = {int(o.id): _active_lines_subtotal(o) for o in orders}
        combined_subtotal = _round_money(sum(own_subtotals.values()))
        normalized_discount_type = (body.discount_type or "").strip().lower() or None
        discount_value = float(body.discount_value or 0.0)
        if discount_value < 0:
            raise HTTPException(status_code=400, detail="discount_value cannot be negative")
        if normalized_discount_type not in (None, "percentage", "amount"):
            raise HTTPException(status_code=400, detail="discount_type must be 'percentage' or 'amount'")

        discount_amount = 0.0
        if normalized_discount_type == "percentage" and discount_value > 0:
            discount_amount = percent_of_kyat(combined_subtotal, discount_value)
        elif normalized_discount_type == "amount" and discount_value > 0:
            discount_amount = min(_round_money(discount_value), combined_subtotal)

        tax_amount = add_kyat(*(_order_lines_tax_total(o) for o in orders))
        final_total = subtract_kyat(combined_subtotal, discount_amount, floor_zero=True)
        payment = _resolve_checkout_payment(body, final_total)
        tendered = payment["amount_tendered"]
        change = payment["change_amount"]
        cashier_label = (body.cashier_name or "").strip() or current_user.username

        # Allocate discount proportionally so sum(order.total_amount) == final_total.
        allocated: dict[int, float] = {}
        remaining_discount = discount_amount
        for idx, order in enumerate(orders):
            oid = int(order.id)
            own = own_subtotals[oid]
            if idx == len(orders) - 1:
                share = min(remaining_discount, own)
            elif combined_subtotal > 0:
                raw_share = round_kyat(
                    (to_decimal(discount_amount) * to_decimal(own))
                    / to_decimal(combined_subtotal)
                )
                share = min(raw_share, remaining_discount, own)
                remaining_discount = subtract_kyat(remaining_discount, share, floor_zero=True)
            else:
                share = 0.0
            allocated[oid] = share

        stock_flipped: list = []
        previous_status = table.status
        paid_at = datetime.utcnow()
        for attempt in range(1, MAX_VOUCHER_ATTEMPTS + 1):
            stock_flipped = []
            for idx, order in enumerate(orders):
                oid = int(order.id)
                own = own_subtotals[oid]
                share = allocated[oid]
                order.total_amount = subtract_kyat(own, share, floor_zero=True)
                if share > 0:
                    order.discount_type = "amount"
                    order.discount_value = share
                else:
                    order.discount_type = None
                    order.discount_value = 0.0
                order.payment_method = payment["payment_method"]
                # Payment cash/mobile totals live on the first order only.
                if idx == 0:
                    order.cash_amount = payment["cash_amount"]
                    order.kpay_amount = payment["kpay_amount"]
                    order.mmqr_amount = payment["mmqr_amount"]
                    order.mobile_money_amount = payment["mobile_money_amount"]
                    order.amount_tendered = _round_money(tendered)
                    order.change_amount = _round_money(change)
                else:
                    order.cash_amount = 0.0
                    order.kpay_amount = 0.0
                    order.mmqr_amount = 0.0
                    order.mobile_money_amount = 0.0
                    order.amount_tendered = 0.0
                    order.change_amount = 0.0
                order.tax_amount = _round_money(_order_lines_tax_total(order))
                order.status = "paid"
                order.paid_at = paid_at
                order.checked_out_by_id = current_user.id
                order.cashier_name = cashier_label

            for order in orders:
                order.voucher_date = None
                order.voucher_seq = None
            assign_shared_voucher(db, orders)
            table.status = "available"
            try:
                from services.menu_stock import apply_checkout_stock

                for order in orders:
                    stock_flipped.extend(apply_checkout_stock(db, order))
                db.commit()
                break
            except HTTPException:
                db.rollback()
                raise
            except IntegrityError as exc:
                db.rollback()
                detail = f"{getattr(exc, 'orig', '')} {exc}".lower()
                if "voucher" not in detail:
                    raise
                for order in orders:
                    order.voucher_date = None
                    order.voucher_seq = None
                if attempt == MAX_VOUCHER_ATTEMPTS:
                    logger.error(
                        "Voucher number clash on table %s after %s attempts", table_id, attempt
                    )
                    raise HTTPException(
                        status_code=503,
                        detail="Could not issue a voucher number, please try the payment again",
                    ) from exc
    except BaseException:
        if db.in_transaction():
            db.rollback()
        raise

    order_ids = [int(o.id) for o in orders]
    refreshed = (
        db.query(Order)
        .options(
            joinedload(Order.created_by),
            joinedload(Order.table),
            joinedload(Order.order_items).joinedload(OrderItem.menu_item),
            joinedload(Order.order_items).joinedload(OrderItem.created_by),
        )
        .filter(Order.id.in_(order_ids))
        .order_by(Order.id.asc())
        .all()
    )
    if previous_status != table.status:
        await _broadcast_table_status_changed(request, table)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        for order in refreshed:
            payload = {
                "order_id": order.id,
                "order_type": (order.order_type or "dine_in"),
                "status": order.status,
                "table_id": order.table_id,
            }
            await manager.broadcast(
                "order_updated",
                {"id": order.id, "status": order.status, "table_id": order.table_id},
            )
            await manager.broadcast("order_completed", payload)
        for item in stock_flipped:
            await manager.broadcast(
                "menu_item_availability_toggled",
                MenuItemResponse.model_validate(item).model_dump(mode="json"),
            )

    details = [OrderResponseDetail.model_validate(o) for o in refreshed]
    voucher_no = refreshed[0].voucher_no if refreshed else None
    warning: str | None = None
    if body.issue_receipt and refreshed:
        try:
            receipt_items: list[dict[str, Any]] = []
            receipt_subtotal = 0.0
            receipt_item_discount = 0.0
            receipt_tax = 0.0
            waiters: list[str] = []
            for order, detail in zip(refreshed, details):
                for oi in _active_order_items(order):
                    receipt_items.append(_receipt_item_dict(oi))
                money = _order_price_breakdown(order)
                receipt_subtotal = _round_money(
                    receipt_subtotal + money["breakdown_subtotal"]
                )
                receipt_item_discount = _round_money(
                    receipt_item_discount + money["breakdown_discount_total"]
                )
                receipt_tax = _round_money(receipt_tax + money["breakdown_tax_total"])
                if detail.waiter_name and detail.waiter_name not in waiters:
                    waiters.append(detail.waiter_name)
            table_name = getattr(table, "name_or_number", None)
            location_label = (
                str(table_name) if table_name is not None else f"Table #{table_id}"
            )

            from services.slip_time import format_slip_datetime

            # Invoice Time = checkout/pay moment (not earliest order created_at).
            created_at_str = format_slip_datetime(datetime.utcnow())
            receipt_job = create_receipt_job(
                db,
                order_id=refreshed[0].id,
                printer_id=body.printer_id,
                receipt={
                    "order_id": refreshed[0].id,
                    "served_by": ", ".join(waiters) if waiters else None,
                    "cashier_name": cashier_label,
                    "location_label": location_label,
                    "items": receipt_items,
                    "subtotal": receipt_subtotal,
                    "discount_amount": _round_money(
                        receipt_item_discount + discount_amount
                    ),
                    "tax_amount": receipt_tax,
                    "grand_total": _round_money(final_total),
                    "payment_method": payment["payment_method"],
                    "amount_tendered": _round_money(tendered),
                    "change_amount": _round_money(change),
                    "cash_amount": payment["cash_amount"],
                    "kpay_amount": payment["kpay_amount"],
                    "mmqr_amount": payment["mmqr_amount"],
                    "mobile_money_amount": payment["mobile_money_amount"],
                    "voucher_no": voucher_no,
                    "created_at": created_at_str,
                },
            )
            db.commit()
            await enqueue_print_jobs(db, [receipt_job.id])
            finished = await wait_for_job_terminal(db, receipt_job.id)
            warning = receipt_warning_for_job(finished)
        except Exception as exc:
            db.rollback()
            reason = str(exc).strip() or exc.__class__.__name__
            logger.exception(
                "Cashier receipt could not be queued for table %s", table_id
            )
            get_print_logger().error(
                "Cashier receipt could not be queued table_id=%s printer_id=%s: %s",
                table_id,
                body.printer_id,
                reason,
            )
            warning = f"Receipt was not printed: {reason}"

    return TableCheckoutResponse(
        table_id=table_id,
        voucher_no=voucher_no,
        order_ids=order_ids,
        orders=details,
        total_amount=_round_money(final_total),
        change_amount=_round_money(change),
        amount_tendered=_round_money(tendered),
        tax_amount=_round_money(tax_amount),
        warning=warning,
    )


def _can_print_receipts(user: User) -> bool:
    """Receipts belong to checkout roles; a waiter only handles kitchen slips."""
    return str(getattr(user, "role", "") or "").strip().lower() in CHECKOUT_ROLES


@router.get("/print-jobs/failed", response_model=list[PrintJobResponse])
def get_failed_print_jobs(
    hours: int = Query(12, ge=1, le=168),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """Recent slips that failed to print and can still be retried."""
    jobs = list_failed_jobs(
        db, hours=hours, include_receipts=_can_print_receipts(current_user)
    )
    return [PrintJobResponse(**job_to_dict(job)) for job in jobs]


@router.get("/orders/{order_id}/print-jobs", response_model=list[PrintJobResponse])
def get_order_print_jobs(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """Every slip recorded for this order, oldest first."""
    if db.query(Order.id).filter(Order.id == order_id).first() is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return [PrintJobResponse(**job_to_dict(job)) for job in list_order_jobs(db, order_id)]


@router.post("/orders/{order_id}/retry-print", response_model=PrintRetryResponse)
async def retry_order_print(
    order_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(POS_ORDER_ROLES)),
):
    """Re-queue this order's failed slips. Returns without waiting for the printer."""
    if db.query(Order.id).filter(Order.id == order_id).first() is None:
        raise HTTPException(status_code=404, detail="Order not found")

    requeued_ids, skipped = requeue_failed_jobs(
        db, order_id, include_receipts=_can_print_receipts(current_user)
    )
    if requeued_ids:
        await enqueue_print_jobs(db, requeued_ids)

    requeued_set = set(requeued_ids)
    jobs = [job for job in list_order_jobs(db, order_id) if job.id in requeued_set]
    if requeued_ids:
        message = f"{len(requeued_ids)} slip(s) sent to the print queue"
    elif skipped:
        message = "Nothing to retry: the failed slips cannot be reprinted"
    else:
        message = "Nothing to retry: this order has no failed slips"
    return PrintRetryResponse(
        order_id=order_id,
        requeued=len(requeued_ids),
        skipped=skipped,
        message=message,
        jobs=[PrintJobResponse(**job_to_dict(job)) for job in jobs],
    )
