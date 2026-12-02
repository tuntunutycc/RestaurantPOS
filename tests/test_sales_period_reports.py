"""Sales period reports: daily/monthly aggregation and tax-aware totals."""

from __future__ import annotations

from datetime import datetime, timedelta

from models import Order


def _add_paid_order(
    db_session,
    *,
    created_at: datetime,
    total: float,
    tax: float,
    cash: float | None,
    mobile: float | None,
    payment_method: str,
    status: str = "paid",
    voucher_date: str | None = None,
):
    from services.voucher import voucher_date_for

    vd = voucher_date
    if vd is None and status in ("paid", "completed"):
        # Default ledger day from created_at (Myanmar), matching production checkout.
        vd = voucher_date_for(created_at)
    order = Order(
        table_id=None,
        table_number=None,
        order_type="takeaway",
        status=status,
        total_amount=total,
        tax_amount=tax,
        payment_method=payment_method,
        cash_amount=cash,
        mobile_money_amount=mobile,
        created_at=created_at,
        voucher_date=vd if status in ("paid", "completed") else None,
        voucher_seq=1 if status in ("paid", "completed") else None,
    )
    db_session.add(order)
    db_session.flush()
    return order


def test_daily_sales_period_aggregation(client, db_session, auth_headers):
    day = datetime(2026, 7, 10, 12, 0, 0)
    other_day = datetime(2026, 7, 11, 12, 0, 0)
    # In-range: split 1100 grand / 100 tax → net 1000; cash 700 + mobile 400
    _add_paid_order(
        db_session,
        created_at=day,
        total=1100.0,
        tax=100.0,
        cash=700.0,
        mobile=400.0,
        payment_method="split",
    )
    # In-range: legacy cash only (no cash_amount) → cash = total
    _add_paid_order(
        db_session,
        created_at=day.replace(hour=15),
        total=220.0,
        tax=20.0,
        cash=None,
        mobile=None,
        payment_method="cash",
    )
    # Out of range
    _add_paid_order(
        db_session,
        created_at=other_day,
        total=999.0,
        tax=99.0,
        cash=999.0,
        mobile=0.0,
        payment_method="cash",
    )
    # Unpaid ignored
    _add_paid_order(
        db_session,
        created_at=day,
        total=50.0,
        tax=0.0,
        cash=None,
        mobile=None,
        payment_method="cash",
        status="open",
    )
    db_session.commit()

    res = client.get(
        "/api/reports/sales?period=daily&date=2026-07-10",
        headers=auth_headers("admin"),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["period"] == "daily"
    assert body["date"] == "2026-07-10"
    assert body["total_orders"] == 2
    assert body["grand_total_revenue"] == 1320.0
    assert body["total_tax"] == 120.0
    assert body["subtotal_revenue"] == 1200.0
    assert round(body["subtotal_revenue"] + body["total_tax"], 2) == body["grand_total_revenue"]
    assert body["total_cash"] == 920.0  # 700 + 220
    assert body["total_mobile"] == 400.0


def test_monthly_sales_period_aggregation(client, db_session, auth_headers):
    mid = datetime(2026, 6, 15, 10, 0, 0)
    # 18:00 UTC on Jun 30 is already Jul 1 Myanmar — keep inside Jun MM day.
    end = datetime(2026, 6, 30, 10, 0, 0)
    next_month = datetime(2026, 7, 1, 1, 0, 0)
    _add_paid_order(
        db_session,
        created_at=mid,
        total=550.0,
        tax=50.0,
        cash=300.0,
        mobile=250.0,
        payment_method="split",
        status="completed",
    )
    _add_paid_order(
        db_session,
        created_at=end,
        total=110.0,
        tax=10.0,
        cash=None,
        mobile=None,
        payment_method="mobile_money",
    )
    _add_paid_order(
        db_session,
        created_at=next_month,
        total=1000.0,
        tax=0.0,
        cash=1000.0,
        mobile=0.0,
        payment_method="cash",
    )
    db_session.commit()

    res = client.get(
        "/api/reports/sales?period=monthly&date=2026-06",
        headers=auth_headers("admin"),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["period"] == "monthly"
    assert body["date"] == "2026-06"
    assert body["total_orders"] == 2
    assert body["grand_total_revenue"] == 660.0
    assert body["total_tax"] == 60.0
    assert body["subtotal_revenue"] == 600.0
    assert round(body["subtotal_revenue"] + body["total_tax"], 2) == body["grand_total_revenue"]
    assert body["total_cash"] == 300.0
    assert body["total_mobile"] == 360.0  # 250 + 110 legacy


def test_sales_period_rejects_bad_params(client, auth_headers):
    bad_period = client.get(
        "/api/reports/sales?period=weekly&date=2026-07-10",
        headers=auth_headers("admin"),
    )
    assert bad_period.status_code == 400

    bad_daily = client.get(
        "/api/reports/sales?period=daily&date=2026-07",
        headers=auth_headers("admin"),
    )
    assert bad_daily.status_code == 400

    bad_monthly = client.get(
        "/api/reports/sales?period=monthly&date=2026-07-10",
        headers=auth_headers("admin"),
    )
    assert bad_monthly.status_code == 400


def test_sales_period_attributes_by_voucher_date_across_myanmar_midnight(
    client, db_session, auth_headers
):
    """Paid money follows checkout ledger day, not order-open created_at."""
    # Opened Aug 20 23:00 Myanmar (UTC 16:30); paid after MM midnight → voucher Aug 21.
    opened_before_midnight = datetime(2026, 8, 20, 16, 30, 0)
    _add_paid_order(
        db_session,
        created_at=opened_before_midnight,
        total=500.0,
        tax=0.0,
        cash=500.0,
        mobile=0.0,
        payment_method="cash",
        voucher_date="20260821",
    )
    db_session.commit()

    open_day = client.get(
        "/api/reports/sales?period=daily&date=2026-08-20",
        headers=auth_headers("admin"),
    )
    assert open_day.status_code == 200, open_day.text
    assert open_day.json()["total_orders"] == 0
    assert open_day.json()["grand_total_revenue"] == 0.0

    pay_day = client.get(
        "/api/reports/sales?period=daily&date=2026-08-21",
        headers=auth_headers("admin"),
    )
    assert pay_day.status_code == 200, pay_day.text
    body = pay_day.json()
    assert body["total_orders"] == 1
    assert body["grand_total_revenue"] == 500.0
    assert body["total_cash"] == 500.0

    chart = client.get(
        "/api/reports/daily-sales?start_date=2026-08-20&end_date=2026-08-21",
        headers=auth_headers("admin"),
    )
    assert chart.status_code == 200, chart.text
    by_date = {row["date"]: row["total"] for row in chart.json()}
    assert by_date.get("2026-08-20", 0.0) == 0.0
    assert by_date.get("2026-08-21", 0.0) == 500.0


def test_sales_period_legacy_null_voucher_uses_myanmar_created_at_window(
    client, db_session, auth_headers
):
    """Null voucher_date paid rows still land on the Myanmar day of created_at."""
    # UTC Sep 4 18:00 = Myanmar Sep 5 00:30 — belongs to ledger day 2026-09-05.
    db_session.add(
        Order(
            table_id=None,
            table_number=None,
            order_type="takeaway",
            status="paid",
            total_amount=250.0,
            tax_amount=0.0,
            payment_method="cash",
            cash_amount=250.0,
            mobile_money_amount=0.0,
            created_at=datetime(2026, 9, 4, 18, 0, 0),
            voucher_date=None,
            voucher_seq=None,
        )
    )
    db_session.commit()

    day = client.get(
        "/api/reports/sales?period=daily&date=2026-09-05",
        headers=auth_headers("admin"),
    )
    assert day.status_code == 200, day.text
    assert day.json()["total_orders"] == 1
    assert day.json()["grand_total_revenue"] == 250.0

    prev = client.get(
        "/api/reports/sales?period=daily&date=2026-09-04",
        headers=auth_headers("admin"),
    )
    assert prev.status_code == 200, prev.text
    assert prev.json()["total_orders"] == 0


def test_sales_period_role_gate(client, auth_headers):
    from services.myanmar_time import myanmar_calendar_date

    res = client.get(
        "/api/reports/sales?period=daily&date=2026-07-10",
        headers=auth_headers("cashier"),
    )
    assert res.status_code == 403

    today = myanmar_calendar_date()
    account_ok = client.get(
        f"/api/reports/sales?period=daily&date={today.isoformat()}",
        headers=auth_headers("account"),
    )
    assert account_ok.status_code == 200

    too_old = (today - timedelta(days=100)).isoformat()
    account_blocked = client.get(
        f"/api/reports/sales?period=daily&date={too_old}",
        headers=auth_headers("account"),
    )
    assert account_blocked.status_code == 400


def test_overview_summary_and_breakdown_expose_tax_fields(client, db_session, auth_headers):
    from services.voucher import voucher_date_for

    now = datetime.utcnow()
    _add_paid_order(
        db_session,
        created_at=now,
        total=1100.0,
        tax=100.0,
        cash=700.0,
        mobile=400.0,
        payment_method="split",
        voucher_date=voucher_date_for(now),
    )
    db_session.commit()

    summary = client.get("/api/reports/summary/today", headers=auth_headers("admin"))
    assert summary.status_code == 200, summary.text
    s = summary.json()
    assert s["grand_total_revenue"] >= 1100.0
    assert s["total_tax"] >= 100.0
    assert s["subtotal_revenue"] == round(s["grand_total_revenue"] - s["total_tax"], 2)

    breakdown = client.get("/api/analytics/sales-breakdown", headers=auth_headers("admin"))
    assert breakdown.status_code == 200, breakdown.text
    today = breakdown.json()["today"]
    assert today["grand_total_revenue"] >= 1100.0
    assert today["total_tax"] >= 100.0
    assert today["subtotal_revenue"] == round(today["grand_total_revenue"] - today["total_tax"], 2)
    assert today["cash"] >= 700.0
    assert today["mobile_money"] >= 400.0
