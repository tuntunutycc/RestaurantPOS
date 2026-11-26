"""Menu stock decrements only at checkout (specs/feature-menu-stock)."""

from __future__ import annotations

import pytest

from models import Category, MenuItem, Order, OrderItem, Table, Zone


@pytest.fixture()
def wipe(db_session):
    def _wipe():
        db_session.query(OrderItem).delete()
        db_session.query(Order).delete()
        db_session.query(MenuItem).delete()
        db_session.query(Category).delete()
        db_session.query(Table).delete()
        db_session.query(Zone).delete()
        db_session.commit()

    _wipe()
    yield
    _wipe()


def _seed_item(db_session, *, track=True, stock=5, price=1000.0):
    cat = Category(name="StockCat", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name="Stock Tea",
        price=price,
        category_id=cat.id,
        is_available=True,
        track_stock=track,
        stock_qty=stock,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)
    return item


def test_checkout_decrements_stock_and_zero_disables(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, stock=2)
    zone = Zone(name="SZ")
    db_session.add(zone)
    db_session.flush()
    table = Table(name="T9", zone_id=zone.id, status="available")
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    create = client.post(
        "/api/orders/",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": item.id, "quantity": 2}],
        },
    )
    assert create.status_code in (200, 201), create.text
    order_id = create.json()["id"]

    pay = client.put(
        f"/api/orders/{order_id}/checkout",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": 2000.0,
            "discount_type": None,
            "discount_value": 0,
        },
    )
    assert pay.status_code == 200, pay.text
    db_session.refresh(item)
    assert item.stock_qty == 0
    assert item.is_available is False


def test_checkout_blocked_when_stock_short(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, stock=1)
    zone = Zone(name="SZ2")
    db_session.add(zone)
    db_session.flush()
    table = Table(name="T8", zone_id=zone.id, status="available")
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)

    create = client.post(
        "/api/orders/",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": item.id, "quantity": 2}],
        },
    )
    assert create.status_code in (200, 201), create.text
    order_id = create.json()["id"]

    pay = client.put(
        f"/api/orders/{order_id}/checkout",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": 2000.0,
            "discount_type": None,
            "discount_value": 0,
        },
    )
    assert pay.status_code == 400, pay.text
    db_session.refresh(item)
    assert item.stock_qty == 1
    assert item.is_available is True
    order = db_session.query(Order).filter(Order.id == order_id).one()
    assert order.status != "paid"


def _seed_table(db_session, name: str) -> Table:
    zone = Zone(name=f"Z-{name}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=name, zone_id=zone.id, status="available")
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)
    return table


def _open_and_pay(client, auth_headers, *, table_id, item_id, qty, tendered):
    create = client.post(
        "/api/orders/",
        headers=auth_headers("waiter"),
        json={
            "table_id": table_id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": item_id, "quantity": qty}],
        },
    )
    assert create.status_code in (200, 201), create.text
    order_id = create.json()["id"]
    pay = client.put(
        f"/api/orders/{order_id}/checkout",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": tendered,
            "discount_type": None,
            "discount_value": 0,
        },
    )
    return order_id, pay


def test_untracked_item_stock_unchanged(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, track=False, stock=9)
    table = _seed_table(db_session, "T7")
    order_id, pay = _open_and_pay(
        client, auth_headers, table_id=table.id, item_id=item.id, qty=3, tendered=3000.0
    )
    assert pay.status_code == 200, pay.text
    db_session.refresh(item)
    assert item.stock_qty == 9
    assert db_session.query(Order).filter(Order.id == order_id).one().status == "paid"


def test_unpaid_cancel_leaves_stock_unchanged(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, stock=8)
    table = _seed_table(db_session, "T6")
    create = client.post(
        "/api/orders/",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": item.id, "quantity": 3}],
        },
    )
    assert create.status_code in (200, 201), create.text
    order_id = create.json()["id"]
    cancel = client.post(
        f"/api/orders/{order_id}/cancel",
        headers=auth_headers("cashier"),
    )
    assert cancel.status_code == 200, cancel.text
    db_session.refresh(item)
    assert item.stock_qty == 8
    assert item.is_available is True


def test_cancelled_line_not_decremented_at_checkout(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, stock=10)
    table = _seed_table(db_session, "T5")
    create = client.post(
        "/api/orders/",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [
                {"menu_item_id": item.id, "quantity": 2},
                {"menu_item_id": item.id, "quantity": 3},
            ],
        },
    )
    assert create.status_code in (200, 201), create.text
    order_id = create.json()["id"]
    details = client.get(
        f"/api/orders/{order_id}/details",
        headers=auth_headers("waiter"),
    )
    assert details.status_code == 200, details.text
    lines = details.json()["items"]
    assert len(lines) >= 2
    cancel_id = lines[0]["id"]
    keep_qty = int(lines[1]["quantity"])
    cancel = client.put(
        f"/api/orders/{order_id}/items/{cancel_id}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text

    pay = client.put(
        f"/api/orders/{order_id}/checkout",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": keep_qty * 1000.0,
            "discount_type": None,
            "discount_value": 0,
        },
    )
    assert pay.status_code == 200, pay.text
    db_session.refresh(item)
    assert item.stock_qty == 10 - keep_qty


def test_menu_create_update_exposes_stock_fields(
    client, db_session, auth_headers, wipe, seed_users
):
    cat = Category(name="StockAPI", printer_route="food")
    db_session.add(cat)
    db_session.commit()
    db_session.refresh(cat)

    created = client.post(
        "/api/menu-items/",
        headers=auth_headers("admin"),
        json={
            "name": "Tracked Soup",
            "price": 1500.0,
            "category_id": cat.id,
            "track_stock": True,
            "stock_qty": 12,
        },
    )
    assert created.status_code in (200, 201), created.text
    data = created.json()
    assert data["track_stock"] is True
    assert data["stock_qty"] == 12

    updated = client.put(
        f"/api/menu-items/{data['id']}",
        headers=auth_headers("admin"),
        json={"track_stock": True, "stock_qty": 4},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["stock_qty"] == 4

    listed = client.get("/api/menu-items/", headers=auth_headers("waiter"))
    assert listed.status_code == 200
    row = next(i for i in listed.json() if i["id"] == data["id"])
    assert row["track_stock"] is True
    assert row["stock_qty"] == 4
