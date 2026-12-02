"""Stress + reconciliation: every settled bill must land in the books, exactly once.

Many bills are settled concurrently by two cashiers with every payment method, and some
bills are deliberately double-settled (two cashiers racing). Afterwards every view of the
ledger must agree with the list of 200 OK responses the cashiers actually received:

* each paid bill has a voucher; vouchers are unique and gap-free (1..N)
* Order History, Daily Vouchers, Sales Reports, today summary, payment breakdown
  and Sales-by-Cashier all equal what the cashiers collected
* a bill settled twice is recorded once (the loser gets a 400, money is not doubled)
* nothing is left 'open'
"""

from __future__ import annotations

import random
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from models import Order
from services.voucher import voucher_date_for
from test_concurrency_file_sqlite import _password, _pin, file_client  # noqa: F401

N_BILLS = 36
N_DOUBLE_TAPS = 6


def _submit_takeaway(client, headers, dish_id: int, qty: int, tag: str) -> dict:
    res = client.post(
        "/api/orders/submit",
        headers=headers,
        json={
            "order_type": "takeaway",
            "customer_name": f"Stress {tag}",
            "items": [
                {"menu_item_id": dish_id, "quantity": qty, "is_takeaway": True, "selected_modifiers": []}
            ],
        },
    )
    assert res.status_code == 200, res.text
    return res.json()


def _payment_body(method: str, total: float) -> dict:
    if method == "cash":
        return {"payment_method": "cash", "amount_tendered": total + 500, "issue_receipt": False}
    if method in ("kpay", "mmqr"):
        return {"payment_method": method, "amount_tendered": total, "issue_receipt": False}
    # split: KPay 300 + MMQR 200 exact, cash covers the rest
    return {
        "payment_method": "split",
        "kpay_amount": 300.0,
        "mmqr_amount": 200.0,
        "cash_amount": total - 500.0,
        "amount_tendered": total - 500.0,
        "issue_receipt": False,
    }


def test_concurrent_checkouts_all_land_in_every_report(file_client):  # noqa: F811
    client = file_client
    meta = client.meta
    rng = random.Random(1202)

    w1 = _pin(client, "1111", "stress-w1")
    w2 = _pin(client, "1112", "stress-w2")
    cashiers = [
        ("cashier1", _pin(client, "2222", "stress-c1")),
        ("cashier2", _pin(client, "2223", "stress-c2")),
    ]
    admin = _password(client, "admin", "admin123", "stress-admin")

    # --- open N bills (1-3 dishes each, 1000 Ks apiece) -----------------------------
    bills = []
    for i in range(N_BILLS):
        qty = rng.randint(1, 3)
        order = _submit_takeaway(client, w1 if i % 2 == 0 else w2, meta["dish_id"], qty, str(i))
        bills.append({"id": order["id"], "total": 1000.0 * qty})
    methods = ["cash", "kpay", "mmqr", "split"]
    for i, bill in enumerate(bills):
        bill["method"] = methods[i % 4]
        if bill["method"] == "split" and bill["total"] < 1500.0:
            bill["method"] = "cash"  # split needs cash >= 500 left over

    # --- settle concurrently; some bills are raced by BOTH cashiers ----------------
    attempts = [(b, cashiers[i % 2]) for i, b in enumerate(bills)]
    for b in bills[:N_DOUBLE_TAPS]:
        attempts.append((b, cashiers[1]))  # second cashier hits the same bill
    rng.shuffle(attempts)

    def _settle(arg):
        bill, (name, headers) = arg
        res = client.put(
            f"/api/orders/{bill['id']}/checkout",
            headers=headers,
            json=_payment_body(bill["method"], bill["total"]),
        )
        return bill, name, res

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_settle, attempts))

    oks = [(b, n, r) for b, n, r in results if r.status_code == 200]
    fails = [(b, n, r) for b, n, r in results if r.status_code != 200]

    # Exactly one success per bill; every loser got a clean, explicit 400 (never a 500).
    assert Counter(b["id"] for b, _, _ in oks) == {b["id"]: 1 for b in bills}
    assert len(fails) == N_DOUBLE_TAPS
    assert all(r.status_code == 400 for _, _, r in fails), [r.text for _, _, r in fails]

    collected: dict[str, float] = {"cash": 0.0, "kpay": 0.0, "mmqr": 0.0}
    per_cashier: dict[str, float] = {"cashier1": 0.0, "cashier2": 0.0}
    vouchers: list[str] = []
    grand = 0.0
    for bill, name, res in oks:
        body = res.json()
        assert body["status"] == "paid"
        assert body["voucher_no"], "paid bill without a voucher"
        vouchers.append(body["voucher_no"])
        total = bill["total"]
        assert float(body["total_amount"]) == total
        grand += total
        per_cashier[name] += total
        if bill["method"] == "split":
            collected["kpay"] += 300.0
            collected["mmqr"] += 200.0
            collected["cash"] += total - 500.0
        else:
            collected[bill["method"]] += total

    # --- vouchers: unique and gap-free for the day ---------------------------------
    assert len(set(vouchers)) == N_BILLS
    today = voucher_date_for()
    assert all(v.startswith(today) for v in vouchers)
    assert sorted(int(v.split("-")[1]) for v in vouchers) == list(range(1, N_BILLS + 1))

    # --- DB: nothing left open, paid rows == bills ---------------------------------
    db = client.SessionLocal()
    try:
        statuses = Counter(o.status for o in db.query(Order).all())
    finally:
        db.close()
    assert statuses.get("open", 0) == 0, statuses
    assert statuses["paid"] == N_BILLS, statuses

    iso = f"{today[:4]}-{today[4:6]}-{today[6:]}"

    # --- every report agrees with what cashiers collected --------------------------
    def get(url):
        res = client.get(url, headers=admin)
        assert res.status_code == 200, f"{url}: {res.text}"
        return res.json()

    summary = get("/api/reports/summary/today")
    assert summary["total_orders"] == N_BILLS
    assert round(summary["total_sales"], 2) == round(grand, 2)

    period = get(f"/api/reports/sales?period=daily&date={iso}")
    assert period["total_orders"] == N_BILLS
    assert round(period["grand_total_revenue"], 2) == round(grand, 2)
    assert round(period["total_cash"], 2) == round(collected["cash"], 2)
    assert round(period["total_kpay"], 2) == round(collected["kpay"], 2)
    assert round(period["total_mmqr"], 2) == round(collected["mmqr"], 2)

    month = get(f"/api/reports/sales?period=monthly&date={iso[:7]}")
    assert month["total_orders"] == N_BILLS
    assert round(month["grand_total_revenue"], 2) == round(grand, 2)

    breakdown = get("/api/analytics/sales-breakdown")
    for scope in ("today", "month"):
        assert round(breakdown[scope]["grand_total_revenue"], 2) == round(grand, 2), scope
        assert round(breakdown[scope]["cash"], 2) == round(collected["cash"], 2), scope
        assert round(breakdown[scope]["kpay"], 2) == round(collected["kpay"], 2), scope
        assert round(breakdown[scope]["mmqr"], 2) == round(collected["mmqr"], 2), scope

    chart = get(f"/api/reports/daily-sales?start_date={iso}&end_date={iso}")
    assert round(sum(r["total"] for r in chart), 2) == round(grand, 2)
    monthly_chart = get(f"/api/reports/monthly-sales?year={iso[:4]}")
    assert round(sum(r["total"] for r in monthly_chart), 2) == round(grand, 2)

    history = get(f"/api/orders/daily-history?date={iso}")
    assert history["order_count"] == N_BILLS
    assert round(history["grand_total"], 2) == round(grand, 2)
    assert {o["id"] for o in history["orders"]} == {b["id"] for b in bills}

    vouchers_view = get(f"/api/orders/daily-vouchers?date={iso}")
    assert {v["voucher_no"] for v in vouchers_view["vouchers"]} == set(vouchers)

    by_cashier = {r["username"]: r for r in get(f"/api/reports/sales/by-cashier?start_date={iso}&end_date={iso}")}
    for name, amount in per_cashier.items():
        assert round(by_cashier[name]["total_sales"], 2) == round(amount, 2), name
    assert round(sum(r["total_sales"] for r in by_cashier.values()), 2) == round(grand, 2)
