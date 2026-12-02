"""Every paid-money view must file a checkout under the SAME Myanmar day.

Regression for "cashier settled, but it was added to yesterday's ledger": checkouts are
made with a frozen clock just before / after Myanmar midnight (UTC 17:30) and in the
06:30 Myanmar window that the old UTC-day reports got wrong. For each moment the voucher,
Order History, Daily Vouchers, Sales Reports, the daily chart, by-cashier and
"today" summary must all agree on one day.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from models import Category, MenuItem, Order, OrderItem

# Far-future calendar so rows from other tests in the shared DB never collide.
# (frozen UTC instant, expected Myanmar voucher day, label)
CASES = [
    (datetime(2037, 6, 10, 17, 0, 0), "2037-06-10", "23:30 Myanmar, before midnight"),
    (datetime(2037, 6, 10, 17, 31, 0), "2037-06-11", "00:01 Myanmar, just after midnight"),
    (datetime(2037, 6, 10, 23, 59, 0), "2037-06-11", "06:29 Myanmar (UTC still 'yesterday')"),
    (datetime(2037, 6, 11, 17, 29, 0), "2037-06-11", "23:59 Myanmar, end of day"),
]


def _freeze_utc(monkeypatch, instant: datetime) -> None:
    import services.voucher as voucher_mod

    class _Frozen(datetime):
        @classmethod
        def utcnow(cls):  # noqa: D401
            return instant

    monkeypatch.setattr(voucher_mod, "datetime", _Frozen)


def _open_takeaway(db_session, *, amount: float, opened_at: datetime) -> int:
    cat = db_session.query(Category).filter(Category.name == "MB-C").first()
    if cat is None:
        cat = Category(name="MB-C", printer_route="food")
        db_session.add(cat)
        db_session.flush()
    item = db_session.query(MenuItem).filter(MenuItem.name == "MB-Item").first()
    if item is None:
        item = MenuItem(
            name="MB-Item", price=amount, category_id=cat.id, is_available=True, modifiers_config=[]
        )
        db_session.add(item)
        db_session.flush()
    order = Order(
        order_type="takeaway",
        status="open",
        total_amount=amount,
        created_at=opened_at,
        customer_name="MB",
    )
    db_session.add(order)
    db_session.flush()
    db_session.add(
        OrderItem(
            order_id=order.id,
            menu_item_id=item.id,
            quantity=1,
            subtotal=amount,
            batch_number=1,
            item_status="pending",
            selected_modifiers=[],
        )
    )
    db_session.commit()
    return int(order.id)


def _get(client, headers, url: str):
    res = client.get(url, headers=headers)
    assert res.status_code == 200, f"{url}: {res.status_code} {res.text}"
    return res.json()


@pytest.mark.parametrize("instant,expected_day,label", CASES, ids=[c[2] for c in CASES])
def test_checkout_is_filed_under_one_myanmar_day_everywhere(
    instant, expected_day, label, monkeypatch, client, db_session, auth_headers, seed_users
):
    admin = auth_headers("admin")
    cashier = auth_headers("cashier")
    other_day = (
        datetime.strptime(expected_day, "%Y-%m-%d") + timedelta(days=1 if expected_day.endswith("10") else -1)
    ).strftime("%Y-%m-%d")
    amount = 1234.0

    # Bill opened hours earlier (previous Myanmar/UTC day is fine); paid at the frozen moment.
    order_id = _open_takeaway(db_session, amount=amount, opened_at=instant - timedelta(hours=8))

    _freeze_utc(monkeypatch, instant)

    before_sales = _get(client, admin, f"/api/reports/sales?period=daily&date={expected_day}")
    before_other = _get(client, admin, f"/api/reports/sales?period=daily&date={other_day}")
    before_summary = _get(client, admin, "/api/reports/summary/today")

    pay = client.put(
        f"/api/orders/{order_id}/checkout",
        headers=cashier,
        json={"payment_method": "cash", "amount_tendered": amount, "issue_receipt": False},
    )
    assert pay.status_code == 200, pay.text
    voucher_no = pay.json()["voucher_no"]
    assert voucher_no, "checkout must issue a voucher"

    # 1) The voucher number carries the Myanmar checkout day.
    assert voucher_no.startswith(expected_day.replace("-", "")), (label, voucher_no)

    # 2) Order History + Daily Vouchers list it on that day only.
    history = _get(client, cashier, f"/api/orders/daily-history?date={expected_day}")
    assert order_id in [o["id"] for o in history["orders"]], label
    other_history = _get(client, cashier, f"/api/orders/daily-history?date={other_day}")
    assert order_id not in [o["id"] for o in other_history["orders"]], label

    vouchers = _get(client, cashier, f"/api/orders/daily-vouchers?date={expected_day}")
    assert voucher_no in [v["voucher_no"] for v in vouchers["vouchers"]], label

    # 3) Sales Reports (daily) count it on that day, not the neighbouring one.
    after_sales = _get(client, admin, f"/api/reports/sales?period=daily&date={expected_day}")
    after_other = _get(client, admin, f"/api/reports/sales?period=daily&date={other_day}")
    assert after_sales["total_orders"] == before_sales["total_orders"] + 1, label
    assert round(after_sales["grand_total_revenue"] - before_sales["grand_total_revenue"], 2) == amount, label
    assert after_other["total_orders"] == before_other["total_orders"], label

    # 4) Daily chart + by-cashier agree.
    chart = _get(
        client, admin, f"/api/reports/daily-sales?start_date={expected_day}&end_date={expected_day}"
    )
    assert any(r["date"] == expected_day and r["total"] >= amount for r in chart), (label, chart)
    by_cashier = _get(
        client, admin, f"/api/reports/sales/by-cashier?start_date={expected_day}&end_date={expected_day}"
    )
    assert sum(r["total_sales"] for r in by_cashier) >= amount, label

    # 5) "Today's overview" (server clock frozen at checkout) counts it.
    after_summary = _get(client, admin, "/api/reports/summary/today")
    assert after_summary["total_orders"] == before_summary["total_orders"] + 1, label
    assert round(after_summary["total_sales"] - before_summary["total_sales"], 2) == amount, label
    breakdown = _get(client, admin, "/api/analytics/sales-breakdown")
    assert breakdown["today"]["grand_total_revenue"] >= amount, label
