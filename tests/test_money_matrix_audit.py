"""Detailed money matrix: menus, modifiers, discounts, tax, takeaway, payments, reports.

Server math (routers/orders.py):
  base → discount → tax on discounted base → + modifiers → × qty
"""

from __future__ import annotations

import uuid
from datetime import datetime

from models import Category, MenuItem, Order, OrderItem, Table, Zone


def _uid() -> str:
    return uuid.uuid4().hex[:6]


def _round2(x: float) -> float:
    return round(float(x) + 1e-12, 2)


def _shop(db_session):
    s = _uid()
    zone = Zone(name=f"MX-Z-{s}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"MX-T-{s}", zone_id=zone.id, status="available")
    cat = Category(name=f"MX-C-{s}", printer_route="food")
    db_session.add_all([table, cat])
    db_session.flush()
    return table, cat


def _item(db_session, cat, **kwargs) -> MenuItem:
    defaults = dict(
        name=f"MX-{_uid()}",
        price=1000.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
        discount_type="none",
        discount_value=0.0,
        tax_type="none",
        tax_value=0.0,
    )
    defaults.update(kwargs)
    item = MenuItem(**defaults)
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)
    return item


def _expected_line(
    *,
    base: float,
    qty: int = 1,
    discount_type: str = "none",
    discount_value: float = 0.0,
    tax_type: str = "none",
    tax_value: float = 0.0,
    modifiers_total: float = 0.0,
) -> tuple[float, float, float, float]:
    """Return (unit_discount, unit_tax, line_subtotal, expected_base)."""
    unit_discount = 0.0
    if discount_type == "percentage" and discount_value > 0:
        unit_discount = _round2(min(base * (discount_value / 100.0), base))
    elif discount_type == "fixed" and discount_value > 0:
        unit_discount = _round2(min(discount_value, base))
    discounted = _round2(base - unit_discount)
    unit_tax = 0.0
    if tax_type == "percentage" and tax_value > 0:
        unit_tax = _round2(discounted * (tax_value / 100.0))
    elif tax_type == "fixed" and tax_value > 0:
        unit_tax = _round2(tax_value)
    line = _round2((discounted + unit_tax + modifiers_total) * qty)
    return unit_discount, unit_tax, line, base


def _submit(client, headers, *, table_id=None, order_type="dine_in", items, customer_name=None):
    body = {"order_type": order_type, "items": items, "table_id": table_id}
    if customer_name is not None:
        body["customer_name"] = customer_name
    return client.post("/api/orders/submit", headers=headers, json=body)


def _details(client, headers, order_id):
    res = client.get(f"/api/orders/{order_id}/details", headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def _checkout(client, headers, order_id, **payload):
    return client.put(f"/api/orders/{order_id}/checkout", headers=headers, json=payload)


def test_matrix_item_discount_and_tax_combinations(client, db_session, auth_headers):
    table, cat = _shop(db_session)
    waiter = auth_headers("waiter")
    cases = [
        ("plain", dict(price=2000.0), 2000.0),
        ("pct_disc", dict(price=2000.0, discount_type="percentage", discount_value=10), 1800.0),
        ("fixed_disc", dict(price=2000.0, discount_type="fixed", discount_value=250), 1750.0),
        ("pct_tax", dict(price=2000.0, tax_type="percentage", tax_value=5), 2100.0),
        ("fixed_tax", dict(price=2000.0, tax_type="fixed", tax_value=100), 2100.0),
        (
            "disc_then_tax",
            dict(
                price=2000.0,
                discount_type="percentage",
                discount_value=10,
                tax_type="percentage",
                tax_value=5,
            ),
            1890.0,  # 1800 + 90
        ),
        (
            "fixed_disc_fixed_tax",
            dict(price=1500.0, discount_type="fixed", discount_value=200, tax_type="fixed", tax_value=50),
            1350.0,  # 1300 + 50
        ),
    ]
    for label, kwargs, expected in cases:
        item = _item(db_session, cat, name=f"{label}-{_uid()}", **kwargs)
        res = _submit(
            client,
            waiter,
            table_id=table.id,
            items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
        )
        assert res.status_code == 200, f"{label}: {res.text}"
        assert float(res.json()["total_amount"]) == expected, label
        d = _details(client, waiter, res.json()["id"])
        assert float(d["breakdown_grand_total"]) == expected, label
        assert _round2(
            float(d["breakdown_subtotal"])
            - float(d["breakdown_discount_total"])
            + float(d["breakdown_tax_total"])
        ) == expected, label


def test_matrix_qty_modifiers_takeaway_and_mixed_cart(client, db_session, auth_headers):
    table, cat = _shop(db_session)
    waiter = auth_headers("waiter")

    # Main with % discount + tax + add-on submenu options
    main = _item(
        db_session,
        cat,
        name=f"MainMod-{_uid()}",
        price=3000.0,
        discount_type="percentage",
        discount_value=10.0,  # → 2700
        tax_type="percentage",
        tax_value=5.0,  # → 135 tax on 2700
        takeaway_price=2800.0,
        modifiers_config=[
            {
                "name": "Add-ons",
                "options": [
                    {"name": "Egg", "price": 500.0},
                    {"name": "Extra rice", "price": 300.0},
                ],
            }
        ],
    )
    # No-tax side
    side = _item(db_session, cat, name=f"Side-{_uid()}", price=800.0)

    mods = [
        {"name": "Egg", "price": 500.0, "quantity": 1, "group": "Add-ons"},
        {"name": "Extra rice", "price": 300.0, "quantity": 2, "group": "Add-ons"},
    ]
    # mods total = 500 + 600 = 1100
    # dine-in unit = 2700 + 135 + 1100 = 3935 × qty 2 = 7870
    ud, ut, line_main, _ = _expected_line(
        base=3000.0,
        qty=2,
        discount_type="percentage",
        discount_value=10,
        tax_type="percentage",
        tax_value=5,
        modifiers_total=1100.0,
    )
    assert (ud, ut, line_main) == (300.0, 135.0, 7870.0)

    res = _submit(
        client,
        waiter,
        table_id=table.id,
        items=[
            {
                "menu_item_id": main.id,
                "quantity": 2,
                "is_takeaway": False,
                "selected_modifiers": mods,
            },
            {
                "menu_item_id": side.id,
                "quantity": 3,
                "is_takeaway": False,
                "selected_modifiers": [],
            },  # 2400
        ],
    )
    assert res.status_code == 200, res.text
    expected_total = 7870.0 + 2400.0
    assert float(res.json()["total_amount"]) == expected_total
    oid = res.json()["id"]
    d = _details(client, waiter, oid)
    assert float(d["breakdown_grand_total"]) == expected_total
    assert len(d["items"]) == 2

    # Takeaway uses takeaway_price 2800 → disc 10% = 280 → 2520; tax 5% = 126; +mods 1100; ×1
    _, _, tw_line, _ = _expected_line(
        base=2800.0,
        qty=1,
        discount_type="percentage",
        discount_value=10,
        tax_type="percentage",
        tax_value=5,
        modifiers_total=1100.0,
    )
    tw = _submit(
        client,
        waiter,
        table_id=None,
        order_type="takeaway",
        customer_name="Money Guest",
        items=[
            {
                "menu_item_id": main.id,
                "quantity": 1,
                "is_takeaway": True,
                "selected_modifiers": mods,
            }
        ],
    )
    assert tw.status_code == 200, tw.text
    assert float(tw.json()["total_amount"]) == tw_line == 3746.0


def test_matrix_payments_cash_kpay_mmqr_split_and_reports(client, db_session, auth_headers, seed_users):
    table, cat = _shop(db_session)
    waiter = auth_headers("waiter")
    cashier = auth_headers("cashier")
    day = datetime(2036, 3, 15, 12, 0, 0)

    # Four priced bills with known totals
    specs = [
        ("cash", 1000.0, {"payment_method": "cash", "amount_tendered": 2000.0}, 1000.0),
        ("kpay", 1500.0, {"payment_method": "kpay", "amount_tendered": 1500.0}, 1500.0),
        ("mmqr", 2000.0, {"payment_method": "mmqr", "amount_tendered": 2000.0}, 2000.0),
        (
            "split",
            3000.0,
            {
                "payment_method": "split",
                "cash_amount": 1000.0,
                "kpay_amount": 1200.0,
                "mmqr_amount": 800.0,
            },
            3000.0,
        ),
    ]
    paid_ids = []
    expected_cash = expected_kpay = expected_mmqr = 0.0

    for label, price, pay, total in specs:
        item = _item(
            db_session,
            cat,
            name=f"Pay-{label}-{_uid()}",
            price=price,
            tax_type="none",
        )
        sub = _submit(
            client,
            waiter,
            table_id=table.id,
            items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
        )
        assert sub.status_code == 200, sub.text
        assert float(sub.json()["total_amount"]) == total
        oid = sub.json()["id"]
        chk = _checkout(client, cashier, oid, issue_receipt=False, **pay)
        assert chk.status_code == 200, f"{label}: {chk.text}"
        body = chk.json()
        assert float(body["total_amount"]) == total
        if label == "cash":
            assert float(body["cash_amount"]) == 1000.0
            assert float(body["change_amount"]) == 1000.0
            expected_cash += 1000.0
        elif label == "kpay":
            assert float(body["kpay_amount"]) == 1500.0
            expected_kpay += 1500.0
        elif label == "mmqr":
            assert float(body["mmqr_amount"]) == 2000.0
            expected_mmqr += 2000.0
        else:
            assert float(body["cash_amount"]) == 1000.0
            assert float(body["kpay_amount"]) == 1200.0
            assert float(body["mmqr_amount"]) == 800.0
            assert _round2(
                float(body["cash_amount"]) + float(body["kpay_amount"]) + float(body["mmqr_amount"])
            ) == total
            expected_cash += 1000.0
            expected_kpay += 1200.0
            expected_mmqr += 800.0
        paid_ids.append(oid)
        db_session.query(Order).filter(Order.id == oid).update(
            {Order.created_at: day, Order.voucher_date: "20360315"}
        )
        db_session.commit()

    # Order history for that day
    hist = client.get(
        "/api/orders/daily-history?date=2036-03-15",
        headers=auth_headers("admin"),
    )
    assert hist.status_code == 200, hist.text
    rows = [o for o in hist.json()["orders"] if o["id"] in paid_ids]
    assert len(rows) == 4
    hist_total = _round2(sum(float(o["total_amount"]) for o in rows))
    assert hist_total == 1000 + 1500 + 2000 + 3000

    # DB payment fields must sum to history total
    db_orders = db_session.query(Order).filter(Order.id.in_(paid_ids)).all()
    db_cash = _round2(sum(float(o.cash_amount or 0) for o in db_orders))
    db_kpay = _round2(sum(float(o.kpay_amount or 0) for o in db_orders))
    db_mmqr = _round2(sum(float(o.mmqr_amount or 0) for o in db_orders))
    assert db_cash == expected_cash
    assert db_kpay == expected_kpay
    assert db_mmqr == expected_mmqr
    assert _round2(db_cash + db_kpay + db_mmqr) == hist_total

    # Per-cashier payment breakdown report
    report = client.get(
        "/api/reports/sales/by-cashier?start_date=2036-03-15&end_date=2036-03-15",
        headers=auth_headers("admin"),
    )
    assert report.status_code == 200, report.text
    rows_r = report.json()
    assert isinstance(rows_r, list)
    cash_sum = _round2(sum(float(r.get("cash") or 0) for r in rows_r))
    kpay_sum = _round2(sum(float(r.get("kpay") or 0) for r in rows_r))
    mmqr_sum = _round2(sum(float(r.get("mmqr") or 0) for r in rows_r))
    assert cash_sum == expected_cash
    assert kpay_sum == expected_kpay
    assert mmqr_sum == expected_mmqr


def test_matrix_table_settle_shares_voucher_across_taxed_orders(
    client, db_session, auth_headers, seed_users
):
    table, cat = _shop(db_session)
    waiter = auth_headers("waiter")
    cashier = auth_headers("cashier")

    a = _item(
        db_session,
        cat,
        price=1000.0,
        discount_type="percentage",
        discount_value=10,
        tax_type="percentage",
        tax_value=5,
    )  # 945
    b = _item(db_session, cat, price=2000.0, tax_type="none")  # 2000

    oa = _submit(
        client,
        waiter,
        table_id=table.id,
        items=[{"menu_item_id": a.id, "quantity": 1, "selected_modifiers": []}],
    )
    ob = _submit(
        client,
        waiter,
        table_id=table.id,
        items=[{"menu_item_id": b.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert oa.status_code == 200 and ob.status_code == 200
    assert float(oa.json()["total_amount"]) == 945.0
    assert float(ob.json()["total_amount"]) == 2000.0
    assert oa.json()["id"] != ob.json()["id"]

    pay = client.put(
        f"/api/orders/checkout-by-table/{table.id}",
        headers=cashier,
        json={
            "payment_method": "split",
            "cash_amount": 945.0,
            "kpay_amount": 2000.0,
            "mmqr_amount": 0.0,
            "issue_receipt": False,
            "cashier_name": "Audit Cashier",
        },
    )
    assert pay.status_code == 200, pay.text
    body = pay.json()
    assert float(body["total_amount"]) == 2945.0
    assert body.get("voucher_no")
    # Both orders share voucher
    for oid in (oa.json()["id"], ob.json()["id"]):
        stored = db_session.get(Order, oid)
        assert stored.status == "paid"
        assert stored.voucher_no == body["voucher_no"]


def test_matrix_cancel_line_recomputes_money_from_snapshots(client, db_session, auth_headers):
    table, cat = _shop(db_session)
    waiter = auth_headers("waiter")
    cashier = auth_headers("cashier")
    cheap = _item(db_session, cat, price=1000.0, tax_type="percentage", tax_value=5)  # 1050
    dear = _item(
        db_session,
        cat,
        price=2000.0,
        discount_type="fixed",
        discount_value=200,
        tax_type="none",
    )  # 1800

    sub = _submit(
        client,
        waiter,
        table_id=table.id,
        items=[
            {"menu_item_id": cheap.id, "quantity": 1, "selected_modifiers": []},
            {"menu_item_id": dear.id, "quantity": 1, "selected_modifiers": []},
        ],
    )
    assert sub.status_code == 200
    assert float(sub.json()["total_amount"]) == 2850.0
    oid = sub.json()["id"]
    lines = _details(client, waiter, oid)["items"]
    cheap_line = next(i for i in lines if float(i["subtotal"]) == 1050.0)

    cancel = client.put(
        f"/api/orders/{oid}/items/{cheap_line['id']}/status",
        headers=cashier,
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text
    assert float(cancel.json()["total_amount"]) == 1800.0
    d = _details(client, waiter, oid)
    assert float(d["breakdown_grand_total"]) == 1800.0
