"""Submitted-order cancel: admin/cashier only; waiter blocked."""

import uuid

from models import Category, MenuItem, Table, Zone


def _submit_one_line(client, db_session, auth_headers):
    suffix = uuid.uuid4().hex[:8]
    zone = Zone(name=f"CR-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"CR-T-{suffix}", zone_id=zone.id, status="available")
    db_session.add(table)
    db_session.flush()
    cat = Category(name=f"CR-C-{suffix}", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name=f"CR-I-{suffix}",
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
    details = client.get(
        f"/api/orders/{order_id}/details", headers=auth_headers("waiter")
    )
    item_id = details.json()["items"][0]["id"]
    return order_id, item_id


def test_waiter_cannot_cancel_item_but_can_mark_served(client, db_session, auth_headers):
    order_id, item_id = _submit_one_line(client, db_session, auth_headers)
    blocked = client.put(
        f"/api/orders/{order_id}/items/{item_id}/status",
        headers=auth_headers("waiter"),
        json={"status": "cancelled"},
    )
    assert blocked.status_code == 403, blocked.text

    served = client.put(
        f"/api/orders/{order_id}/items/{item_id}/status",
        headers=auth_headers("waiter"),
        json={"status": "served"},
    )
    assert served.status_code == 200, served.text
    assert served.json()["items"][0]["item_status"] == "served"


def test_cashier_can_cancel_item(client, db_session, auth_headers):
    order_id, item_id = _submit_one_line(client, db_session, auth_headers)
    res = client.put(
        f"/api/orders/{order_id}/items/{item_id}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "cancelled"


def test_admin_can_cancel_item(client, db_session, auth_headers):
    order_id, item_id = _submit_one_line(client, db_session, auth_headers)
    res = client.put(
        f"/api/orders/{order_id}/items/{item_id}/status",
        headers=auth_headers("admin"),
        json={"status": "cancelled"},
    )
    assert res.status_code == 200, res.text


def test_waiter_cannot_bulk_cancel_order(client, db_session, auth_headers):
    order_id, _ = _submit_one_line(client, db_session, auth_headers)
    res = client.post(
        f"/api/orders/{order_id}/cancel",
        headers=auth_headers("waiter"),
    )
    assert res.status_code == 403, res.text
