"""Wave 7 E1: per-user can_cancel_orders ACL."""

from __future__ import annotations

import uuid

from models import Category, MenuItem, Order, OrderItem, Table, User, Zone


def _seed_open_order(db_session):
    suffix = uuid.uuid4().hex[:8]
    zone = Zone(name=f"CC-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"CC-T-{suffix}", zone_id=zone.id, status="occupied")
    db_session.add(table)
    db_session.flush()
    cat = Category(name=f"CC-C-{suffix}", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name=f"CC-I-{suffix}",
        price=10.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.flush()
    order = Order(
        table_id=table.id,
        table_number=table.id,
        order_type="dine_in",
        status="open",
        total_amount=10.0,
    )
    db_session.add(order)
    db_session.flush()
    db_session.add(
        OrderItem(
            order_id=order.id,
            menu_item_id=item.id,
            quantity=1,
            subtotal=10.0,
            batch_number=1,
            batch_status="pending",
            item_status="pending",
            selected_modifiers=[],
        )
    )
    db_session.commit()
    db_session.refresh(order)
    return order


def test_cashier_without_cancel_flag_is_forbidden(client, db_session, auth_headers, seed_users):
    cashier: User = seed_users["cashier"]
    cashier.can_cancel_orders = False
    db_session.commit()

    order = _seed_open_order(db_session)
    res = client.post(
        f"/api/orders/{order.id}/cancel",
        headers=auth_headers("cashier"),
    )
    assert res.status_code == 403, res.text
    assert "disabled" in str(res.json().get("detail", "")).lower()


def test_admin_can_toggle_cashier_cancel_flag(client, db_session, auth_headers, seed_users):
    cashier = seed_users["cashier"]
    assert cashier.can_cancel_orders is not False

    updated = client.put(
        f"/api/admin/users/{cashier.id}",
        headers=auth_headers("admin"),
        json={
            "username": cashier.username,
            "role": "cashier",
            "pin_code": cashier.pin_code,
            "can_cancel_orders": False,
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["can_cancel_orders"] is False

    db_session.refresh(cashier)
    assert cashier.can_cancel_orders is False

    listed = client.get("/api/admin/users", headers=auth_headers("admin"))
    assert listed.status_code == 200
    row = next(u for u in listed.json() if u["id"] == cashier.id)
    assert row["can_cancel_orders"] is False


def test_admin_still_cancels_when_cashier_flag_off(client, db_session, auth_headers, seed_users):
    order = _seed_open_order(db_session)
    res = client.post(
        f"/api/orders/{order.id}/cancel",
        headers=auth_headers("admin"),
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "cancelled"
