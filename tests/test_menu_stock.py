"""Menu stock: decrement at submit; cancel does not restore (specs/feature-menu-stock)."""

from __future__ import annotations

import pytest

from models import Category, MenuItem, Order, OrderItem, PrintJob, Table, Zone


@pytest.fixture()
def wipe(db_session):
    def _wipe():
        # Bulk Order deletes skip ORM cascade; orphan PrintJobs + SQLite id reuse
        # would poison later print/snapshot assertions.
        db_session.query(PrintJob).delete()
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


def _seed_table(db_session, name: str) -> Table:
    zone = Zone(name=f"Z-{name}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=name, zone_id=zone.id, status="available")
    db_session.add(table)
    db_session.commit()
    db_session.refresh(table)
    return table


def test_submit_decrements_stock_and_zero_disables(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, stock=2)
    table = _seed_table(db_session, "T9")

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
    db_session.refresh(item)
    assert item.stock_qty == 0
    assert item.is_available is False

    # Checkout must not decrement again.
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


def test_submit_blocked_when_stock_short(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, stock=1)
    table = _seed_table(db_session, "T8")

    create = client.post(
        "/api/orders/",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": item.id, "quantity": 2}],
        },
    )
    assert create.status_code == 400, create.text
    assert "stock" in (create.json().get("detail") or "").lower()
    db_session.refresh(item)
    assert item.stock_qty == 1
    assert db_session.query(Order).count() == 0


def test_patch_stock_zero_disables_item(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, stock=5)
    res = client.patch(
        f"/api/menu-items/{item.id}/stock",
        headers=auth_headers("admin"),
        json={"stock_qty": 0},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["stock_qty"] == 0
    assert body["is_available"] is False


def test_untracked_item_stock_unchanged(
    client, db_session, auth_headers, wipe, seed_users
):
    item = _seed_item(db_session, track=False, stock=9)
    table = _seed_table(db_session, "T7")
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
    pay = client.put(
        f"/api/orders/{order_id}/checkout",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": 3000.0,
            "discount_type": None,
            "discount_value": 0,
        },
    )
    assert pay.status_code == 200, pay.text
    db_session.refresh(item)
    assert item.stock_qty == 9


def test_cashier_cancel_after_submit_does_not_restock(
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
    db_session.refresh(item)
    assert item.stock_qty == 5  # decremented at submit

    order_id = create.json()["id"]
    cancel = client.post(
        f"/api/orders/{order_id}/cancel",
        headers=auth_headers("cashier"),
    )
    assert cancel.status_code == 200, cancel.text
    db_session.refresh(item)
    assert item.stock_qty == 5  # no restore


def test_cancelled_line_still_keeps_submit_decrement(
    client, db_session, auth_headers, wipe, seed_users
):
    """Both lines decremented at submit; cancelling one line does not restore that qty."""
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
    db_session.refresh(item)
    assert item.stock_qty == 5  # 10 - 5

    details = client.get(
        f"/api/orders/{order_id}/details",
        headers=auth_headers("waiter"),
    )
    lines = details.json()["items"]
    cancel_id = lines[0]["id"]
    keep_qty = int(lines[1]["quantity"])
    cancel = client.put(
        f"/api/orders/{order_id}/items/{cancel_id}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text
    db_session.refresh(item)
    assert item.stock_qty == 5  # still no restore for cancelled line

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
    assert item.stock_qty == 5  # checkout does not touch stock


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
