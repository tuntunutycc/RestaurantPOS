"""Dine-in: new Order ID per submit; table settle + Order # receipt (feature-order-id-bills)."""

from __future__ import annotations

import uuid

from models import Category, MenuItem, Order, PrintJob, Table, Zone
from services.printing.receipt import build_receipt_text


def _seed(db_session, *, price=1000.0):
    suffix = uuid.uuid4().hex[:6]
    zone = Zone(name=f"OID-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"OID-T-{suffix}", zone_id=zone.id, status="available")
    cat = Category(name=f"OID-C-{suffix}", printer_route="food")
    db_session.add_all([table, cat])
    db_session.flush()
    item = MenuItem(
        name=f"OID-M-{suffix}",
        price=price,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(table)
    db_session.refresh(item)
    return table, item


def _submit(client, headers, table_id, item_id, qty=1):
    return client.post(
        "/api/orders/submit",
        headers=headers,
        json={
            "table_id": table_id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": item_id, "quantity": qty, "selected_modifiers": []}],
        },
    )


def test_dine_in_second_submit_gets_new_order_id(client, db_session, auth_headers, seed_users):
    table, item = _seed(db_session)
    waiter = auth_headers("waiter")
    first = _submit(client, waiter, table.id, item.id)
    second = _submit(client, waiter, table.id, item.id)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["id"] != second.json()["id"]

    active = client.get(
        f"/api/orders/active-by-table/{table.id}",
        headers=auth_headers("cashier"),
    )
    assert active.status_code == 200, active.text
    body = active.json()
    assert isinstance(body, list)
    assert {o["id"] for o in body} == {first.json()["id"], second.json()["id"]}


def test_table_checkout_shares_voucher_and_receipt_sections(
    client, db_session, auth_headers, seed_users
):
    table, item = _seed(db_session, price=1500.0)
    waiter = auth_headers("waiter")
    a = _submit(client, waiter, table.id, item.id).json()
    b = _submit(client, waiter, table.id, item.id).json()
    assert a["id"] != b["id"]

    pay = client.put(
        f"/api/orders/checkout-by-table/{table.id}",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": 3000.0,
            "issue_receipt": True,
            "cashier_name": "Daw Su",
        },
    )
    assert pay.status_code == 200, pay.text
    body = pay.json()
    assert body["voucher_no"]
    assert set(body["order_ids"]) == {a["id"], b["id"]}
    assert body["total_amount"] == 3000.0
    assert {o["voucher_no"] for o in body["orders"]} == {body["voucher_no"]}
    assert all(o["status"] == "paid" for o in body["orders"])
    assert all(o["cashier_name"] == "Daw Su" for o in body["orders"])

    db_session.expire_all()
    table_row = db_session.query(Table).filter(Table.id == table.id).one()
    assert table_row.status == "available"

    job = (
        db_session.query(PrintJob)
        .filter(PrintJob.kind == "receipt", PrintJob.order_id.in_([a["id"], b["id"]]))
        .first()
    )
    assert job is not None
    receipt = job.payload if isinstance(job.payload, dict) else {}
    text = build_receipt_text(
        order_id=receipt.get("order_id") or a["id"],
        served_by=receipt.get("served_by"),
        location_label=receipt.get("location_label") or "Table",
        items=receipt.get("items") or [],
        subtotal=float(receipt.get("subtotal") or 0),
        discount_amount=float(receipt.get("discount_amount") or 0),
        tax_amount=float(receipt.get("tax_amount") or 0),
        grand_total=float(receipt.get("grand_total") or 0),
        payment_method=receipt.get("payment_method"),
        amount_tendered=receipt.get("amount_tendered"),
        change_amount=receipt.get("change_amount"),
        cash_amount=receipt.get("cash_amount"),
        mobile_money_amount=receipt.get("mobile_money_amount"),
        created_at=receipt.get("created_at"),
        cashier_name=receipt.get("cashier_name"),
        kpay_amount=receipt.get("kpay_amount"),
        mmqr_amount=receipt.get("mmqr_amount"),
        voucher_no=receipt.get("voucher_no"),
    )
    assert f"--- Order #{a['id']} ---" in text
    assert f"--- Order #{b['id']} ---" in text
    assert "Cashier: Daw Su" in text
    assert f"Voucher: {body['voucher_no']}" in text


def test_cashier_name_falls_back_to_username(client, db_session, auth_headers, seed_users):
    table, item = _seed(db_session)
    order = _submit(client, auth_headers("waiter"), table.id, item.id).json()
    pay = client.put(
        f"/api/orders/{order['id']}/checkout",
        headers=auth_headers("cashier"),
        json={"payment_method": "cash", "amount_tendered": 1000.0, "issue_receipt": False},
    )
    assert pay.status_code == 200, pay.text
    assert pay.json()["cashier_name"]  # username fallback


def test_tables_list_returns_all_open_orders_for_same_table(
    client, db_session, auth_headers, seed_users
):
    table, item = _seed(db_session)
    waiter = auth_headers("waiter")
    first = _submit(client, waiter, table.id, item.id).json()["id"]
    second = _submit(client, waiter, table.id, item.id).json()["id"]
    rows = client.get("/api/orders/tables", headers=auth_headers("cashier"))
    assert rows.status_code == 200, rows.text
    ids = {o["id"] for o in rows.json() if o["table_id"] == table.id}
    assert ids == {first, second}


def test_legacy_one_active_index_is_healed_on_second_submit(
    client, db_session, auth_headers, seed_users
):
    """Old UNIQUE indexes must not block a second Order ID on the same table."""
    from sqlalchemy import text

    table, item = _seed(db_session)
    waiter = auth_headers("waiter")
    # Install legacy index while this table has no open orders (CREATE would fail
    # if other tests already left duplicate open rows on some table_id).
    bind = db_session.get_bind()
    with bind.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS idx_one_active_order_per_table_id"))
        # Only one open row per table_id exists yet — unique index can be built.
        conn.execute(
            text(
                "CREATE UNIQUE INDEX idx_one_active_order_per_table_id "
                "ON orders(table_id) WHERE status IN ('open','dining') "
                f"AND table_id = {int(table.id)}"
            )
        )

    first = _submit(client, waiter, table.id, item.id)
    assert first.status_code == 200, first.text

    # submit_order drops the legacy index before insert — second Order ID succeeds.
    second = _submit(client, waiter, table.id, item.id)
    assert second.status_code == 200, second.text
    assert second.json()["id"] != first.json()["id"]


def test_cancel_one_of_three_order_ids_keeps_siblings_and_table_occupied(
    client, db_session, auth_headers, seed_users
):
    """Cancel last line of one Order ID must not void sibling Order IDs or free the table."""
    table, item = _seed(db_session)
    waiter = auth_headers("waiter")
    cashier = auth_headers("cashier")
    a = _submit(client, waiter, table.id, item.id).json()
    b = _submit(client, waiter, table.id, item.id).json()
    c = _submit(client, waiter, table.id, item.id).json()
    assert len({a["id"], b["id"], c["id"]}) == 3

    details_a = client.get(f"/api/orders/{a['id']}/details", headers=cashier)
    assert details_a.status_code == 200, details_a.text
    line_id = details_a.json()["items"][0]["id"]

    cancel = client.put(
        f"/api/orders/{a['id']}/items/{line_id}/status",
        headers=cashier,
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()["status"] == "cancelled"

    db_session.expire_all()
    assert db_session.query(Order).filter(Order.id == a["id"]).one().status == "cancelled"
    assert db_session.query(Order).filter(Order.id == b["id"]).one().status == "open"
    assert db_session.query(Order).filter(Order.id == c["id"]).one().status == "open"
    assert db_session.query(Table).filter(Table.id == table.id).one().status == "occupied"

    active = client.get(f"/api/orders/active-by-table/{table.id}", headers=cashier)
    assert active.status_code == 200, active.text
    assert {o["id"] for o in active.json()} == {b["id"], c["id"]}


def test_cancel_one_line_of_three_on_same_order_leaves_others_active(
    client, db_session, auth_headers, seed_users
):
    """Three lines on one Order ID: cancel one → only that line cancelled."""
    table, item = _seed(db_session)
    waiter = auth_headers("waiter")
    cashier = auth_headers("cashier")
    created = client.post(
        "/api/orders/submit",
        headers=waiter,
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [
                {"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []},
                {"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []},
                {"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []},
            ],
        },
    )
    assert created.status_code == 200, created.text
    order_id = created.json()["id"]
    details = client.get(f"/api/orders/{order_id}/details", headers=cashier).json()
    assert len(details["items"]) == 3
    cancel_id = details["items"][0]["id"]
    keep_ids = {details["items"][1]["id"], details["items"][2]["id"]}

    cancel = client.put(
        f"/api/orders/{order_id}/items/{cancel_id}/status",
        headers=cashier,
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text
    body = cancel.json()
    assert body["status"] == "open"
    by_id = {i["id"]: i for i in body["items"]}
    assert by_id[cancel_id]["item_status"] == "cancelled"
    assert {by_id[i]["item_status"] for i in keep_ids} == {"pending"}
    db_session.expire_all()
    assert db_session.query(Table).filter(Table.id == table.id).one().status == "occupied"

