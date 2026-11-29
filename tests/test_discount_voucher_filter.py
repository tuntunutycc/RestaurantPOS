"""Discounted voucher filters on daily order history."""

from datetime import datetime

from models import Category, MenuItem, Order, OrderItem, PrintJob, User


def test_discount_filters_and_cashier(client, db_session, auth_headers, seed_users):
    db_session.query(PrintJob).delete()
    db_session.query(OrderItem).delete()
    db_session.query(Order).delete()
    db_session.query(MenuItem).delete()
    db_session.query(Category).delete()
    db_session.commit()

    cat = Category(name="Food", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name="Mohinga",
        price=3500.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.flush()
    cashier: User = seed_users["cashier"]

    def add_order(*, order_disc=False, item_disc=False, total=3500.0):
        order = Order(
            status="paid",
            total_amount=total,
            order_type="takeaway",
            payment_method="cash",
            checked_out_by_id=cashier.id,
            cashier_name=cashier.username,
            discount_type="amount" if order_disc else None,
            discount_value=500.0 if order_disc else 0.0,
            created_at=datetime.fromisoformat("2026-11-22T12:00:00"),
        )
        db_session.add(order)
        db_session.flush()
        db_session.add(
            OrderItem(
                order_id=order.id,
                menu_item_id=item.id,
                quantity=1,
                subtotal=total,
                menu_item_name_at_sale="Mohinga",
                unit_discount_at_sale=200.0 if item_disc else 0.0,
                item_status="served",
                selected_modifiers=[],
            )
        )
        return order

    plain = add_order()
    with_order = add_order(order_disc=True, total=3000.0)
    with_item = add_order(item_disc=True)
    db_session.commit()

    all_res = client.get(
        "/api/orders/daily-history?date=2026-11-22",
        headers=auth_headers("admin"),
    )
    assert all_res.status_code == 200
    assert all_res.json()["order_count"] == 3
    assert all(o.get("cashier_name") == cashier.username for o in all_res.json()["orders"])

    order_only = client.get(
        "/api/orders/daily-history?date=2026-11-22&discount=order",
        headers=auth_headers("admin"),
    ).json()
    assert {o["id"] for o in order_only["orders"]} == {with_order.id}

    item_only = client.get(
        "/api/orders/daily-history?date=2026-11-22&discount=item",
        headers=auth_headers("admin"),
    ).json()
    assert {o["id"] for o in item_only["orders"]} == {with_item.id}

    any_disc = client.get(
        "/api/orders/daily-history?date=2026-11-22&discount=any",
        headers=auth_headers("admin"),
    ).json()
    assert {o["id"] for o in any_disc["orders"]} == {with_order.id, with_item.id}
    assert plain.id not in {o["id"] for o in any_disc["orders"]}

    export = client.get(
        "/api/orders/daily-history/export?date=2026-11-22&discount=any",
        headers=auth_headers("admin"),
    )
    assert export.status_code == 200, export.text
    from io import BytesIO

    from openpyxl import load_workbook

    wb = load_workbook(BytesIO(export.content))
    rows = list(wb.active.iter_rows(values_only=True))
    assert rows[0][5] == "Cashier"
    assert rows[0][6] == "Order Discount"
    assert rows[0][7] == "Item Discount Total"
    data = [r for r in rows[1:] if r and r[0] in (with_order.id, with_item.id)]
    assert data
    assert all(r[5] == cashier.username for r in data)
