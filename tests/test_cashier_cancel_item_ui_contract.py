"""Cashier checkout Cancel Item needs order line ids on the bill payload."""

from __future__ import annotations

import uuid

from models import Category, MenuItem, Table, Zone


def test_active_order_payloads_include_line_ids_for_cashier_cancel(client, db_session, auth_headers):
    suffix = uuid.uuid4().hex[:6]
    zone = Zone(name=f"CCI-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"CCI-T-{suffix}", zone_id=zone.id, status="available")
    cat = Category(name=f"CCI-C-{suffix}", printer_route="food")
    db_session.add_all([table, cat])
    db_session.flush()
    item = MenuItem(
        name=f"CCI-M-{suffix}",
        price=1200.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.commit()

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

    by_table = client.get(
        f"/api/orders/active-by-table/{table.id}",
        headers=auth_headers("cashier"),
    )
    assert by_table.status_code == 200, by_table.text
    payload = by_table.json()
    order_row = payload[0] if isinstance(payload, list) else payload
    lines = order_row["items"]
    assert lines and lines[0].get("id") is not None

    details = client.get(
        f"/api/orders/{order_id}/details",
        headers=auth_headers("cashier"),
    )
    assert details.status_code == 200, details.text
    detail_id = details.json()["items"][0]["id"]
    assert detail_id == lines[0]["id"]

    cancel = client.put(
        f"/api/orders/{order_id}/items/{detail_id}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["status"] == "cancelled"
