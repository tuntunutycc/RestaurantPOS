"""Wave 6 B2: daily voucher history (grouped by voucher_no)."""

from __future__ import annotations

from datetime import datetime

from models import Category, MenuItem, Order, OrderItem, PrintJob


def _wipe(db_session):
    db_session.query(PrintJob).delete()
    db_session.query(OrderItem).delete()
    db_session.query(Order).delete()
    db_session.query(MenuItem).delete()
    db_session.query(Category).delete()
    db_session.commit()


def test_daily_vouchers_groups_shared_voucher(client, db_session, auth_headers):
    _wipe(db_session)
    cat = Category(name="VH-Cat", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name="VH-Item",
        price=1000.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.flush()

    def add_paid(*, total: float, voucher_date: str, voucher_seq: int, oid_hint: int | None = None):
        order = Order(
            status="paid",
            total_amount=total,
            order_type="takeaway",
            payment_method="cash",
            created_at=datetime(2026, 12, 1, 4, 0, 0),
            voucher_date=voucher_date,
            voucher_seq=voucher_seq,
            cashier_name="c1",
        )
        db_session.add(order)
        db_session.flush()
        db_session.add(
            OrderItem(
                order_id=order.id,
                menu_item_id=item.id,
                quantity=1,
                subtotal=total,
                item_status="served",
                selected_modifiers=[],
            )
        )
        return order

    # Two orders share the same voucher (table settle style).
    a = add_paid(total=1000.0, voucher_date="20261201", voucher_seq=1)
    b = add_paid(total=2500.0, voucher_date="20261201", voucher_seq=1)
    add_paid(total=500.0, voucher_date="20261201", voucher_seq=2)
    db_session.commit()

    res = client.get(
        "/api/orders/daily-vouchers?date=2026-12-01",
        headers=auth_headers("cashier"),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["date"] == "2026-12-01"
    assert body["voucher_count"] == 2
    by_no = {v["voucher_no"]: v for v in body["vouchers"]}
    shared = by_no["20261201-0001"]
    assert sorted(shared["order_ids"]) == sorted([a.id, b.id])
    assert shared["order_count"] == 2
    assert shared["total_amount"] == 3500.0
    assert by_no["20261201-0002"]["total_amount"] == 500.0
    assert body["grand_total"] == 4000.0

    assert client.get(
        "/api/orders/daily-vouchers?date=2026-12-01",
        headers=auth_headers("waiter"),
    ).status_code == 403


def test_order_history_page_has_voucher_view(client):
    from fastapi.testclient import TestClient

    from database import engine
    from main import app as real_app

    assert "pos-tests-" in str(engine.url), engine.url
    with TestClient(real_app) as tc:
        res = tc.get("/order-history")
        assert res.status_code == 200
        assert 'id="history-view-mode"' in res.text
        assert 'id="history-vouchers-body"' in res.text
