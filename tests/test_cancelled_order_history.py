"""Admin can browse cancelled orders; cancel stamps cancelled_by."""

from datetime import datetime

from models import Category, MenuItem, Order, OrderItem, Table, Zone


def test_cancel_stamps_actor_and_admin_can_list(
    client, db_session, auth_headers, seed_users
):
    zone = Zone(name="CH-Z")
    db_session.add(zone)
    db_session.flush()
    table = Table(name="CH-T", zone_id=zone.id, status="available")
    db_session.add(table)
    db_session.flush()
    cat = Category(name="CH-C", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name="CH Tea",
        price=1000.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(table)
    db_session.refresh(item)

    submit = client.post(
        "/api/orders/submit",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
        },
    )
    assert submit.status_code == 200, submit.text
    order_id = submit.json()["id"]
    # Pin created_at so daily history day filter matches.
    order = db_session.query(Order).filter(Order.id == order_id).one()
    order.created_at = datetime(2026, 11, 26, 10, 0, 0)
    db_session.commit()

    details = client.get(
        f"/api/orders/{order_id}/details", headers=auth_headers("waiter")
    )
    item_id = details.json()["items"][0]["id"]

    cancel = client.put(
        f"/api/orders/{order_id}/items/{item_id}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text

    line = db_session.query(OrderItem).filter(OrderItem.id == item_id).one()
    db_session.refresh(line)
    assert line.item_status == "cancelled"
    assert line.cancelled_by_id == seed_users["cashier"].id
    assert line.cancelled_at is not None

    admin_list = client.get(
        "/api/orders/daily-history?date=2026-11-26&status=cancelled",
        headers=auth_headers("admin"),
    )
    assert admin_list.status_code == 200, admin_list.text
    body = admin_list.json()
    # Shared in-memory DB may hold other cancelled rows; assert this order is present.
    rows = [o for o in body["orders"] if o["id"] == order_id]
    assert len(rows) == 1, body
    row = rows[0]
    assert row["status"] == "cancelled"
    assert row["items"][0]["cancelled_by_name"] == seed_users["cashier"].username

    # specs/feature-history-access D1: cashier may look back at cancelled history too.
    cashier_view = client.get(
        "/api/orders/daily-history?date=2026-11-26&status=cancelled",
        headers=auth_headers("cashier"),
    )
    assert cashier_view.status_code == 200, cashier_view.text
    assert order_id in {o["id"] for o in cashier_view.json()["orders"]}
    waiter_blocked = client.get(
        "/api/orders/daily-history?date=2026-11-26&status=cancelled",
        headers=auth_headers("waiter"),
    )
    assert waiter_blocked.status_code == 403, waiter_blocked.text


def test_partial_cancel_paid_voucher_appears_in_cancelled_history(
    client, db_session, auth_headers, seed_users
):
    """5-line bill: cancel 1, pay 4 → both filters list all lines (void marked)."""
    zone = Zone(name="PC-Z")
    db_session.add(zone)
    db_session.flush()
    table = Table(name="PC-T", zone_id=zone.id, status="available")
    cat = Category(name="PC-C", printer_route="food")
    db_session.add_all([table, cat])
    db_session.flush()
    items = []
    for i in range(5):
        mi = MenuItem(
            name=f"PC Item {i}",
            price=1000.0,
            category_id=cat.id,
            is_available=True,
            modifiers_config=[],
        )
        db_session.add(mi)
        items.append(mi)
    db_session.commit()
    for mi in items:
        db_session.refresh(mi)

    submit = client.post(
        "/api/orders/submit",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [
                {"menu_item_id": mi.id, "quantity": 1, "selected_modifiers": []}
                for mi in items
            ],
        },
    )
    assert submit.status_code == 200, submit.text
    order_id = submit.json()["id"]
    order = db_session.query(Order).filter(Order.id == order_id).one()
    order.created_at = datetime(2026, 11, 27, 9, 0, 0)
    db_session.commit()

    details = client.get(
        f"/api/orders/{order_id}/details", headers=auth_headers("cashier")
    ).json()
    first_line_id = details["items"][0]["id"]
    cancel = client.put(
        f"/api/orders/{order_id}/items/{first_line_id}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text

    pay = client.put(
        f"/api/orders/{order_id}/checkout",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": 10000,
            "issue_receipt": False,
        },
    )
    assert pay.status_code == 200, pay.text
    assert pay.json()["status"] == "paid"
    assert pay.json().get("voucher_no")
    # History day follows voucher_date after checkout — pin to the test day.
    db_session.query(Order).filter(Order.id == order_id).update(
        {
            Order.created_at: datetime(2026, 11, 27, 9, 0, 0),
            Order.voucher_date: "20261127",
        }
    )
    db_session.commit()

    cancelled_list = client.get(
        "/api/orders/daily-history?date=2026-11-27&status=cancelled",
        headers=auth_headers("admin"),
    )
    assert cancelled_list.status_code == 200, cancelled_list.text
    rows = [o for o in cancelled_list.json()["orders"] if o["id"] == order_id]
    assert len(rows) == 1, cancelled_list.json()
    row = rows[0]
    assert row["status"] == "paid"
    assert row["cancel_scope"] == "partial"
    assert row["cancelled_amount"] == 1000.0
    assert len(row["items"]) == 5  # kept + voided so Admin sees which line was cancelled
    voided = [i for i in row["items"] if i["item_status"] == "cancelled"]
    kept = [i for i in row["items"] if i["item_status"] != "cancelled"]
    assert len(voided) == 1
    assert len(kept) == 4
    assert voided[0]["cancelled_by_name"] == seed_users["cashier"].username
    assert voided[0]["menu_item_name"] == "PC Item 0"

    paid_list = client.get(
        "/api/orders/daily-history?date=2026-11-27&status=paid",
        headers=auth_headers("cashier"),
    )
    assert paid_list.status_code == 200, paid_list.text
    paid_rows = [o for o in paid_list.json()["orders"] if o["id"] == order_id]
    assert len(paid_rows) == 1
    assert paid_rows[0]["cancel_scope"] == "partial"
    assert len(paid_rows[0]["items"]) == 5  # charged + voided lines
    paid_voided = [i for i in paid_rows[0]["items"] if i["item_status"] == "cancelled"]
    assert len(paid_voided) == 1
    assert paid_voided[0]["cancelled_by_name"] == seed_users["cashier"].username

    # Cancelled-filter grand total still counts void money only (not kept lines).
    assert cancelled_list.json()["grand_total"] >= 1000.0


def test_paid_history_default_unchanged(client, db_session, auth_headers):
    cat = Category(name="PH-C", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name="PH Noodle",
        price=2000.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.flush()
    order = Order(
        status="paid",
        total_amount=2000.0,
        order_type="takeaway",
        payment_method="cash",
        created_at=datetime(2026, 11, 26, 12, 0, 0),
        voucher_date="20261126",
        voucher_seq=1,
    )
    db_session.add(order)
    db_session.flush()
    db_session.add(
        OrderItem(
            order_id=order.id,
            menu_item_id=item.id,
            quantity=1,
            subtotal=2000.0,
            menu_item_name_at_sale="PH Noodle",
            item_status="served",
            selected_modifiers=[],
        )
    )
    db_session.commit()

    res = client.get(
        "/api/orders/daily-history?date=2026-11-26",
        headers=auth_headers("cashier"),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    rows = [o for o in body["orders"] if o["id"] == order.id]
    assert len(rows) == 1, body
    assert rows[0]["status"] == "paid"
    # Default status=paid must not surface cancelled-only orders from other tests.
    assert all(str(o.get("status") or "").lower() in ("paid", "completed") for o in body["orders"])
