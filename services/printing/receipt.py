"""Cashier checkout receipt text builder (thermal / image print)."""

from __future__ import annotations

import os
from typing import Any, Sequence

from services.printing.ticket import emphasis_line
from services.receipt_text import ReceiptTexts


def shop_name() -> str:
    return (os.getenv("SHOP_NAME", "") or "").strip() or "My Restaurant"


def _money(value: float | int | None) -> str:
    return f"{float(value or 0.0):.2f}"


_METHOD_LABELS = {
    "cash": "Cash",
    "kpay": "KPay",
    "mmqr": "MMQR",
    # Receipts recorded before KPay / MMQR were told apart.
    "mobile_money": "Mobile Money",
}


def _payment_label(method: str | None, split_parts: Sequence[str] = ()) -> str:
    raw = (method or "").strip().lower().replace(" ", "_")
    if raw == "split":
        return f"Split ({' + '.join(split_parts or ('Cash', 'Mobile'))})"
    return _METHOD_LABELS.get(raw) or (method or "").strip() or "—"


def build_receipt_text(
    *,
    order_id: int,
    served_by: str | None,
    location_label: str,
    items: Sequence[dict[str, Any]],
    subtotal: float,
    discount_amount: float,
    tax_amount: float,
    grand_total: float,
    payment_method: str | None,
    amount_tendered: float | None = None,
    change_amount: float | None = None,
    cash_amount: float | None = None,
    mobile_money_amount: float | None = None,
    created_at: str | None = None,
    cashier_name: str | None = None,
    kpay_amount: float | None = None,
    mmqr_amount: float | None = None,
    voucher_no: str | None = None,
    texts: ReceiptTexts | None = None,
) -> str:
    """Build a plain-text cashier receipt for Pillow/ESC/POS rendering.

    ``texts`` = the admin-editable header / footer (specs/feature-receipt-text).
    ``None`` or blank fields -> the built-in text, so the output is unchanged.
    """
    texts = texts or ReceiptTexts()
    lines = [
        "=================================",
        f"  {texts.shop_name or shop_name()}",
        *texts.address_lines,
        *([texts.phone] if texts.phone else []),
        "=================================",
        # Voucher (daily) + Order # (same id as kitchen slips) for reconciliation.
        # Orders without a voucher (queued before the feature) print Order # only.
        *(
            [f"Voucher: {(voucher_no or '').strip()}"]
            if (voucher_no or "").strip()
            else []
        ),
    ]
    # Multi-order table bills print Order # sections below; single-order keeps header line.
    section_ids = []
    for item in items:
        try:
            oid = int(item.get("order_id")) if item.get("order_id") is not None else None
        except (TypeError, ValueError):
            oid = None
        if oid is not None and oid not in section_ids:
            section_ids.append(oid)
    if len(section_ids) <= 1:
        lines.append(f"Order: #{section_ids[0] if section_ids else order_id}")
    lines.extend(
        [
            f"Table: {location_label}",
            f"Served by: {(served_by or '').strip() or 'Unknown'}",
        ]
    )
    cashier_label = (cashier_name or "").strip()
    if cashier_label:
        lines.append(f"Cashier: {cashier_label}")
    if created_at:
        lines.append(f"Time: {created_at}")

    def _line_qty(item: dict[str, Any]) -> int:
        try:
            qty = int(item.get("quantity") or 1)
        except (TypeError, ValueError):
            qty = 1
        return qty if qty >= 1 else 1

    printable_items = list(items or [])
    total_qty = sum(_line_qty(it) for it in printable_items)
    lines.append(f"Items: {total_qty}  (lines: {len(printable_items)})")
    lines.append("---------------------------------")

    line_no = 0

    def _emit_item(item: dict[str, Any]) -> None:
        nonlocal line_no
        name = str(item.get("name") or item.get("menu_item_name") or "Item")
        qty = _line_qty(item)
        line_total = float(item.get("subtotal") or 0.0)
        try:
            unit_tax = float(item.get("unit_tax_at_sale") or 0.0)
        except (TypeError, ValueError):
            unit_tax = 0.0
        pre_tax_raw = item.get("line_amount_pre_tax")
        if pre_tax_raw is not None:
            try:
                line_display = float(pre_tax_raw)
            except (TypeError, ValueError):
                line_display = max(line_total - (unit_tax * qty), 0.0)
        else:
            line_display = max(line_total - (unit_tax * qty), 0.0)
        display_name = f"{name} (ပါဆယ်)" if bool(item.get("is_takeaway")) else name
        line_no += 1
        # Same density idea as kitchen image slips: one row per sold line so the
        # cashier receipt raster stays shorter (faster thermal draw).
        lines.append(f"#{line_no} {qty}x {display_name}  {_money(line_display)}")
        for raw in item.get("selected_modifiers") or []:
            if not isinstance(raw, dict):
                continue
            mod_name = str(raw.get("name") or "").strip()
            if not mod_name:
                continue
            try:
                mod_qty = int(raw.get("quantity") or 1)
            except (TypeError, ValueError):
                mod_qty = 1
            if mod_qty < 1:
                mod_qty = 1
            try:
                unit = float(raw.get("price") or 0.0)
            except (TypeError, ValueError):
                unit = 0.0
            mod_total = unit * mod_qty
            if mod_qty == 1:
                lines.append(f"    + {mod_name}  {_money(mod_total)}")
            else:
                lines.append(f"    + {mod_name} x{mod_qty}  {_money(mod_total)}")
        note = str(item.get("note") or item.get("special_instructions") or "").strip()
        if note:
            lines.append(f"    *** Note: {note} ***")

    if len(section_ids) > 1:
        by_order: dict[int, list] = {oid: [] for oid in section_ids}
        for item in printable_items:
            try:
                oid = int(item.get("order_id"))
            except (TypeError, ValueError):
                continue
            if oid in by_order:
                by_order[oid].append(item)
        for oid in section_ids:
            lines.append(f"--- Order #{oid} ---")
            for item in by_order.get(oid) or []:
                _emit_item(item)
    else:
        for item in printable_items:
            _emit_item(item)
    lines.extend(
        [
            "---------------------------------",
            f"Subtotal:     {_money(subtotal)}",
            f"Discount:    -{_money(discount_amount)}",
            f"Tax:          {_money(tax_amount)}",
            emphasis_line(f"Grand Total:  {_money(grand_total)}"),
        ]
    )
    method = (payment_method or "").strip().lower().replace(" ", "_")
    tendered_cash = amount_tendered if amount_tendered is not None else cash_amount
    if method == "split" and (kpay_amount is not None or mmqr_amount is not None):
        cash_paid = float(cash_amount or 0.0)
        kpay_paid = float(kpay_amount or 0.0)
        mmqr_paid = float(mmqr_amount or 0.0)
        parts = [
            name
            for name, amount in (("Cash", cash_paid), ("KPay", kpay_paid), ("MMQR", mmqr_paid))
            if amount > 0
        ]
        lines.append(f"Payment:      {_payment_label(method, parts)}")
        if kpay_paid > 0:
            lines.append(f"Paid via KPay:   {_money(kpay_paid)}")
        if mmqr_paid > 0:
            lines.append(f"Paid via MMQR:   {_money(mmqr_paid)}")
        # Cash lines only when cash was part of the payment.
        if cash_paid > 0 or float(tendered_cash or 0.0) > 0:
            lines.append(f"Tendered Cash:   {_money(tendered_cash)}")
            if change_amount is not None:
                lines.append(f"Change Due:      {_money(change_amount)}")
    elif method == "split":
        # Receipt recorded before KPay / MMQR were told apart.
        lines.append(f"Payment:      {_payment_label(method)}")
        lines.append(f"Paid via Mobile: {_money(mobile_money_amount)}")
        if tendered_cash is not None:
            lines.append(f"Tendered Cash:   {_money(tendered_cash)}")
        if change_amount is not None:
            lines.append(f"Change Due:      {_money(change_amount)}")
    else:
        lines.append(f"Payment:      {_payment_label(payment_method)}")
        if amount_tendered is not None:
            lines.append(f"Tendered:     {_money(amount_tendered)}")
        if change_amount is not None:
            lines.append(f"Change Due:   {_money(change_amount)}")
    lines.extend(
        [
            "---------------------------------",
            texts.thank_you or "Thank you!",
            *texts.footer_lines,
            "",
            "",
            "[ --- CUT RECEIPT --- ]",
            "",
        ]
    )
    return "\n".join(lines)
