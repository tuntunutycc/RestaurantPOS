"""Kitchen slip header includes the submitting waiter (Phase 1B)."""

from services.printing.ticket import build_batch_ticket_text, build_ticket_text


def test_per_item_kitchen_ticket_includes_waiter():
    text = build_ticket_text(
        route="food",
        item_name="Tea",
        quantity=1,
        note=None,
        table_number="A1",
        order_id=42,
        created_at="2026-11-22 12:00",
        order_type="dine_in",
        waiter_name="su_waiter",
    )
    assert "Waiter: su_waiter" in text
    assert text.index("Waiter: su_waiter") < text.index("Time: 2026-11-22 12:00")


def test_combined_kitchen_ticket_includes_waiter():
    text = build_batch_ticket_text(
        route="food",
        items=[{"item_name": "Tea", "quantity": 1}],
        table_number="B2",
        order_id=7,
        created_at="2026-11-22 13:00",
        order_type="dine_in",
        waiter_name="mg_waiter",
        batch_number=1,
    )
    assert "Waiter: mg_waiter" in text
    assert "Batch: #1" in text
