"""Cross-feature smoke: recent POS changes must not fight each other.

Covers interactions among:
- linked add-on sold-out block
- cashier cancel RBAC + cancel actor stamp
- stock qty / availability
- voucher + Order # on receipt
- submit validates before creating order
- cancelled history (admin) vs paid history (cashier)
"""

from __future__ import annotations

import uuid
from datetime import datetime

from models import Category, MenuItem, Order, OrderItem, Table, Zone
from services.printing.receipt import build_receipt_text


def _uid() -> str:
    return uuid.uuid4().hex[:6]


def _shop(db_session):
    suffix = _uid()
    zone = Zone(name=f"XR-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"XR-T-{suffix}", zone_id=zone.id, status="available")
    cat = Category(name=f"XR-C-{suffix}", printer_route="food")
    db_session.add_all([table, cat])
    db_session.commit()
    return table, cat


def _item(db_session, cat, *, name=None, price=1000.0, modifiers=None, available=True, track=False, qty=0):
    item = MenuItem(
        name=name or f"XR-M-{_uid()}",
        price=price,
        category_id=cat.id,
        is_available=available,
        modifiers_config=modifiers or [],
        track_stock=track,
        stock_qty=qty,
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)
    return item


def test_sold_out_main_blocks_linked_addon_but_cancel_and_voucher_still_work(
    client, db_session, auth_headers, seed_users
):
    table, cat = _shop(db_session)
    egg = _item(db_session, cat, name=f"Egg-{_uid()}", price=500.0)
    soup = _item(
        db_session,
        cat,
        name=f"Soup-{_uid()}",
        price=2000.0,
        modifiers=[
            {
                "group": "Extras",
                "is_required": False,
                "options": [
                    {"name": "Extra Egg", "price": 500.0, "linked_menu_item_id": egg.id},
                    {"name": "No chilli", "price": 0.0},
                ],
            }
        ],
    )

    # 1) Sold-out main → linked add-on refused; no orphan order on submit.
    assert (
        client.patch(
            f"/api/menu-items/{egg.id}/availability",
            headers=auth_headers("cashier"),
            json={"is_available": False},
        ).status_code
        == 200
    )
    before_orders = db_session.query(Order).count()
    blocked = client.post(
        "/api/orders/submit",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [
                {
                    "menu_item_id": soup.id,
                    "quantity": 1,
                    "selected_modifiers": [
                        {"name": "Extra Egg", "price": 500, "group": "Extras", "quantity": 1}
                    ],
                }
            ],
        },
    )
    assert blocked.status_code == 400, blocked.text
    assert "sold out" in blocked.text.lower()
    assert db_session.query(Order).count() == before_orders
    db_session.refresh(table)
    assert table.status == "available"

    # Unlinked option still OK while egg is sold out.
    ok = client.post(
        "/api/orders/submit",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [
                {
                    "menu_item_id": soup.id,
                    "quantity": 1,
                    "selected_modifiers": [
                        {"name": "No chilli", "price": 0, "group": "Extras", "quantity": 1}
                    ],
                }
            ],
        },
    )
    assert ok.status_code == 200, ok.text
    order_id = ok.json()["id"]

    # 2) Waiter cannot cancel; cashier can (RBAC) and stamp is set.
    details = client.get(f"/api/orders/{order_id}/details", headers=auth_headers("waiter"))
    assert details.status_code == 200, details.text
    item_id = details.json()["items"][0]["id"]
    assert (
        client.put(
            f"/api/orders/{order_id}/items/{item_id}/status",
            headers=auth_headers("waiter"),
            json={"status": "cancelled"},
        ).status_code
        == 403
    )

    # Restock egg, add a second line, then cashier cancels one line and checks out.
    assert (
        client.patch(
            f"/api/menu-items/{egg.id}/availability",
            headers=auth_headers("cashier"),
            json={"is_available": True},
        ).status_code
        == 200
    )
    noodle = _item(db_session, cat, name=f"Noodle-{_uid()}", price=1500.0, track=True, qty=5)
    add = client.post(
        "/api/orders/submit",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [
                {
                    "menu_item_id": noodle.id,
                    "quantity": 2,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    assert add.status_code == 200, add.text
    # Dine-in second submit is a new Order ID (no batch append).
    noodle_order_id = add.json()["id"]
    assert noodle_order_id != order_id

    soup_details = client.get(f"/api/orders/{order_id}/details", headers=auth_headers("cashier"))
    soup_line = next(i for i in soup_details.json()["items"] if i["menu_item_name"] == soup.name)
    noodle_details = client.get(
        f"/api/orders/{noodle_order_id}/details", headers=auth_headers("cashier")
    )
    noodle_line = next(
        i for i in noodle_details.json()["items"] if i["menu_item_name"] == noodle.name
    )
    assert noodle_line["id"]

    cancel = client.put(
        f"/api/orders/{order_id}/items/{soup_line['id']}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text
    line = db_session.query(OrderItem).filter(OrderItem.id == soup_line["id"]).one()
    db_session.refresh(line)
    assert line.item_status == "cancelled"
    assert line.cancelled_by_id == seed_users["cashier"].id

    # 3) Noodle stock already decremented at submit; checkout pays + receipt text
    pay = client.put(
        f"/api/orders/{noodle_order_id}/checkout",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": 10000,
            "issue_receipt": True,
            "cashier_name": "XR Cashier",
        },
    )
    assert pay.status_code == 200, pay.text
    body = pay.json()
    assert body["status"] == "paid"
    assert body.get("voucher_no")
    receipt = build_receipt_text(
        order_id=noodle_order_id,
        voucher_no=body["voucher_no"],
        served_by="waiter1",
        location_label="T1",
        items=[{"name": noodle.name, "quantity": 2, "subtotal": 3000.0}],
        subtotal=3000.0,
        discount_amount=0.0,
        tax_amount=0.0,
        grand_total=float(body["total_amount"]),
        payment_method="cash",
    )
    assert f"Voucher: {body['voucher_no']}" in receipt
    assert f"Order: #{noodle_order_id}" in receipt

    db_session.refresh(noodle)
    assert noodle.stock_qty == 3  # 5 - 2; cancelled soup did not affect stock

    # 4) History roles: cashier sees paid noodle order; admin sees all.
    day = datetime.utcnow().strftime("%Y-%m-%d")
    paid = client.get(
        f"/api/orders/daily-history?date={day}",
        headers=auth_headers("cashier"),
    )
    assert paid.status_code == 200, paid.text
    assert any(o["id"] == noodle_order_id for o in paid.json()["orders"])

    # specs/feature-history-access D1: cashier may browse cancelled history too;
    # the waiter still may not.
    cancelled_view = client.get(
        f"/api/orders/daily-history?date={day}&status=cancelled",
        headers=auth_headers("cashier"),
    )
    assert cancelled_view.status_code == 200, cancelled_view.text
    assert client.get(
        f"/api/orders/daily-history?date={day}&status=cancelled",
        headers=auth_headers("waiter"),
    ).status_code == 403

    admin_all = client.get(
        f"/api/orders/daily-history?date={day}&status=all",
        headers=auth_headers("admin"),
    )
    assert admin_all.status_code == 200, admin_all.text
    assert any(o["id"] == noodle_order_id for o in admin_all.json()["orders"])


def test_stock_zero_auto_sold_out_also_blocks_linked_addon(client, db_session, auth_headers):
    table, cat = _shop(db_session)
    egg = _item(db_session, cat, name=f"EggS-{_uid()}", price=400.0, track=True, qty=1)
    bowl = _item(
        db_session,
        cat,
        name=f"Bowl-{_uid()}",
        price=1800.0,
        modifiers=[
            {
                "group": "Extras",
                "is_required": False,
                "options": [{"name": "Egg", "price": 400.0, "linked_menu_item_id": egg.id}],
            }
        ],
    )
    # Buy the last egg as a main item → stock 0 → auto sold out.
    t2 = Table(name=f"XR-T2-{_uid()}", zone_id=table.zone_id, status="available")
    db_session.add(t2)
    db_session.commit()
    submit = client.post(
        "/api/orders/submit",
        headers=auth_headers("waiter"),
        json={
            "table_id": t2.id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": egg.id, "quantity": 1, "selected_modifiers": []}],
        },
    )
    assert submit.status_code == 200, submit.text
    oid = submit.json()["id"]
    pay = client.put(
        f"/api/orders/{oid}/checkout",
        headers=auth_headers("cashier"),
        json={"payment_method": "cash", "amount_tendered": 5000, "issue_receipt": False},
    )
    assert pay.status_code == 200, pay.text
    db_session.refresh(egg)
    assert egg.stock_qty == 0
    assert egg.is_available is False

    blocked = client.post(
        "/api/orders/submit",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [
                {
                    "menu_item_id": bowl.id,
                    "quantity": 1,
                    "selected_modifiers": [
                        {"name": "Egg", "price": 400, "group": "Extras", "quantity": 1}
                    ],
                }
            ],
        },
    )
    assert blocked.status_code == 400, blocked.text
    assert "sold out" in blocked.text.lower()
