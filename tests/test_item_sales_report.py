"""Item-wise sales report (specs/feature-item-sales-report)."""

from datetime import datetime

from models import Category, MenuItem, Order, OrderItem, PrintJob


def _wipe_sales(db_session):
    # Bulk Order deletes skip ORM cascade; orphan PrintJobs keep old order_ids and
    # SQLite reuses those ids — later tests then inherit the wrong kitchen slips.
    db_session.query(PrintJob).delete()
    db_session.query(OrderItem).delete()
    db_session.query(Order).delete()
    db_session.query(MenuItem).delete()
    db_session.query(Category).delete()
    db_session.commit()


def test_item_sales_day_and_trend(client, db_session, auth_headers):
    _wipe_sales(db_session)

    cat = Category(name="Drinks", printer_route="drinks")
    db_session.add(cat)
    db_session.flush()
    tea = MenuItem(
        name="Tea",
        price=1000.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    noodle = MenuItem(
        name="Noodle",
        price=2500.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add_all([tea, noodle])
    db_session.flush()

    def add_paid(item, qty, subtotal, day):
        order = Order(
            status="paid",
            total_amount=subtotal,
            order_type="takeaway",
            payment_method="cash",
            created_at=datetime.fromisoformat(f"{day}T10:00:00"),
            voucher_date=day.replace("-", ""),
            voucher_seq=1,
        )
        db_session.add(order)
        db_session.flush()
        db_session.add(
            OrderItem(
                order_id=order.id,
                menu_item_id=item.id,
                quantity=qty,
                subtotal=subtotal,
                menu_item_name_at_sale=item.name,
                item_status="served",
                selected_modifiers=[],
            )
        )

    add_paid(tea, 3, 3000.0, "2026-11-20")
    add_paid(noodle, 1, 2500.0, "2026-11-20")
    add_paid(tea, 2, 2000.0, "2026-11-21")
    db_session.commit()

    day = client.get(
        "/api/reports/item-sales?period=daily&date=2026-11-20",
        headers=auth_headers("admin"),
    )
    assert day.status_code == 200, day.text
    body = day.json()
    assert body["period"] == "daily"
    assert body["date"] == "2026-11-20"
    by_name = {r["item_name"]: r for r in body["items"]}
    assert by_name["Tea"]["quantity_sold"] == 3
    assert by_name["Tea"]["revenue"] == 3000.0
    assert by_name["Noodle"]["quantity_sold"] == 1

    month = client.get(
        "/api/reports/item-sales?period=monthly&date=2026-11",
        headers=auth_headers("admin"),
    )
    assert month.status_code == 200, month.text
    month_body = month.json()
    assert month_body["period"] == "monthly"
    assert month_body["date"] == "2026-11"
    month_by_name = {r["item_name"]: r for r in month_body["items"]}
    assert month_by_name["Tea"]["quantity_sold"] == 5
    assert month_by_name["Tea"]["revenue"] == 5000.0
    assert month_by_name["Noodle"]["quantity_sold"] == 1

    trend = client.get(
        f"/api/reports/item-sales/trend?menu_item_id={tea.id}&from_date=2026-11-20&to_date=2026-11-21",
        headers=auth_headers("admin"),
    )
    assert trend.status_code == 200, trend.text
    days = {d["date"]: d for d in trend.json()["days"]}
    assert days["2026-11-20"]["quantity_sold"] == 3
    assert days["2026-11-21"]["quantity_sold"] == 2

    assert client.get(
        "/api/reports/item-sales?date=2026-11-20",
        headers=auth_headers("waiter"),
    ).status_code == 403


def test_item_sales_excludes_cancelled_and_unpaid(client, db_session, auth_headers):
    _wipe_sales(db_session)

    cat = Category(name="Soup", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name="Laksa",
        price=2000.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.flush()

    paid = Order(
        status="paid",
        total_amount=2000.0,
        order_type="takeaway",
        payment_method="cash",
        created_at=datetime.fromisoformat("2026-11-22T09:00:00"),
        voucher_date="20261122",
        voucher_seq=1,
    )
    open_order = Order(
        status="open",
        total_amount=2000.0,
        order_type="takeaway",
        created_at=datetime.fromisoformat("2026-11-22T10:00:00"),
    )
    db_session.add_all([paid, open_order])
    db_session.flush()
    db_session.add_all(
        [
            OrderItem(
                order_id=paid.id,
                menu_item_id=item.id,
                quantity=1,
                subtotal=2000.0,
                menu_item_name_at_sale="Laksa",
                item_status="served",
                selected_modifiers=[],
            ),
            OrderItem(
                order_id=paid.id,
                menu_item_id=item.id,
                quantity=5,
                subtotal=10000.0,
                menu_item_name_at_sale="Laksa",
                item_status="cancelled",
                selected_modifiers=[],
            ),
            OrderItem(
                order_id=open_order.id,
                menu_item_id=item.id,
                quantity=9,
                subtotal=18000.0,
                menu_item_name_at_sale="Laksa",
                item_status="pending",
                selected_modifiers=[],
            ),
        ]
    )
    db_session.commit()

    res = client.get(
        "/api/reports/item-sales?date=2026-11-22",
        headers=auth_headers("admin"),
    )
    assert res.status_code == 200, res.text
    items = res.json()["items"]
    assert len(items) == 1
    assert items[0]["quantity_sold"] == 1
    assert items[0]["revenue"] == 2000.0
