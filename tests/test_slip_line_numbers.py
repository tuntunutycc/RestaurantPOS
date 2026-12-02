"""Wave 5 D4: line numbers + item count on combined kitchen slip and receipt."""

from __future__ import annotations

from services.printing.receipt import build_receipt_text
from services.printing.ticket import build_batch_ticket_text


def test_batch_kitchen_slip_has_line_numbers_and_item_count():
    text = build_batch_ticket_text(
        route="food",
        items=[
            {"item_name": "Rice", "quantity": 2},
            {"item_name": "Soup", "quantity": 1, "is_takeaway": True},
        ],
        table_number=3,
        order_id=42,
        created_at="2026-12-01 12:00:00",
        batch_number=1,
    )
    assert "Items: 3  (lines: 2)" in text
    assert "#1 2x Rice" in text
    assert "#2 1x Soup (ပါဆယ်)" in text


def test_receipt_has_line_numbers_and_item_count():
    text = build_receipt_text(
        order_id=7,
        served_by="w",
        location_label="T1",
        items=[
            {"name": "Mohinga", "quantity": 2, "subtotal": 4000.0},
            {"name": "Tea", "quantity": 1, "subtotal": 500.0, "is_takeaway": True},
        ],
        subtotal=4500.0,
        discount_amount=0.0,
        tax_amount=0.0,
        grand_total=4500.0,
        payment_method="cash",
        created_at="2026-12-01 12:00:00",
    )
    assert "Items: 3  (lines: 2)" in text
    assert "#1 2x Mohinga" in text
    assert "#2 1x Tea (ပါဆယ်)" in text
