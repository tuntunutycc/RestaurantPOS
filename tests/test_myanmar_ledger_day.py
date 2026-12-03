"""Myanmar ledger day: today overview uses voucher_date, not UTC created_at."""

from __future__ import annotations

from datetime import datetime, timedelta

from models import Category, MenuItem, Order, OrderItem, Table, Zone
from services.myanmar_time import myanmar_calendar_date, myanmar_day_bounds_utc
from services.slip_time import format_slip_datetime
from services.voucher import VOUCHER_UTC_OFFSET, voucher_date_for


def test_myanmar_day_bounds_span_utc_offset():
    day = datetime(2026, 12, 1).date()
    start, end = myanmar_day_bounds_utc(day)
    assert end - start == timedelta(days=1)
    assert start == datetime(2026, 11, 30, 17, 30, 0)
    assert voucher_date_for(start) == "20261201"
    assert voucher_date_for(start - timedelta(seconds=1)) == "20261130"


def test_format_slip_datetime_defaults_to_myanmar():
    # 03:30 UTC → 10:00 Myanmar
    assert format_slip_datetime(datetime(2026, 11, 25, 3, 30, 0)) == "2026-11-25 10:00:00"


def test_today_summary_uses_voucher_date_not_utc_created_at(
    client, db_session, auth_headers, seed_users
):
    zone = Zone(name="MM-Z")
    db_session.add(zone)
    db_session.flush()
    table = Table(name="MM-T", zone_id=zone.id, status="available")
    cat = Category(name="MM-C", printer_route="food")
    db_session.add_all([table, cat])
    db_session.flush()
    item = MenuItem(
        name="MM-Item", price=1000.0, category_id=cat.id, is_available=True, modifiers_config=[]
    )
    db_session.add(item)
    db_session.flush()

    # Isolate ledger-day assertions from other paid rows left in the shared test DB.
    db_session.query(OrderItem).delete()
    db_session.query(Order).delete()
    db_session.commit()

    today_vd = voucher_date_for()
    # Order opened deep in previous UTC day, but paid on Myanmar today (voucher today).
    created = datetime.utcnow() - timedelta(hours=20)
    order = Order(
        table_id=table.id,
        table_number=table.id,
        order_type="dine_in",
        status="paid",
        total_amount=1000.0,
        payment_method="cash",
        cash_amount=1000.0,
        created_at=created,
        voucher_date=today_vd,
        voucher_seq=99,
    )
    db_session.add(order)
    db_session.flush()
    db_session.add(
        OrderItem(
            order_id=order.id,
            menu_item_id=item.id,
            quantity=1,
            subtotal=1000.0,
            batch_number=1,
            item_status="pending",
            selected_modifiers=[],
        )
    )
    # Noise: paid yesterday Myanmar (should not appear in today summary)
    yday = (myanmar_calendar_date() - timedelta(days=1)).strftime("%Y%m%d")
    old = Order(
        order_type="takeaway",
        status="paid",
        total_amount=500.0,
        payment_method="cash",
        cash_amount=500.0,
        created_at=datetime.utcnow(),
        voucher_date=yday,
        voucher_seq=1,
        customer_name="old",
    )
    db_session.add(old)
    db_session.commit()

    res = client.get("/api/reports/summary/today", headers=auth_headers("admin"))
    assert res.status_code == 200, res.text
    body = res.json()
    assert float(body["total_sales"]) == 1000.0
    assert int(body["total_orders"]) == 1


def test_hourly_trend_uses_myanmar_payment_hour(client, db_session, auth_headers):
    """The bar is the Myanmar hour money was taken, not when the order was opened.

    12:20 and 12:40 Myanmar are both the 12:00 bucket; 13:10 is 13:00.
    Opening those orders at 08:30 Myanmar must not move the money to 08:00.
    """
    zone = Zone(name="HH-Z")
    db_session.add(zone)
    db_session.flush()
    table = Table(name="HH-T", zone_id=zone.id, status="available")
    db_session.add(table)
    db_session.commit()

    db_session.query(OrderItem).delete()
    db_session.query(Order).delete()
    db_session.commit()

    today_vd = voucher_date_for()
    opened = datetime(2026, 12, 3, 2, 0, 0)  # 08:30 MMT — must not receive the sales
    samples = [
        (datetime(2026, 12, 3, 5, 50, 0), 1000.0),  # paid 12:20 MMT
        (datetime(2026, 12, 3, 6, 10, 0), 500.4),  # paid 12:40 MMT — same local hour
        (datetime(2026, 12, 3, 6, 40, 0), 2000.0),  # paid 13:10 MMT
    ]
    for idx, (paid_at, total) in enumerate(samples, start=1):
        db_session.add(
            Order(
                table_id=table.id,
                table_number=table.id,
                order_type="dine_in",
                status="paid",
                total_amount=total,
                payment_method="cash",
                cash_amount=total,
                created_at=opened,
                paid_at=paid_at,
                voucher_date=today_vd,
                voucher_seq=idx,
            )
        )
    db_session.add(
        Order(
            order_type="takeaway",
            status="paid",
            total_amount=9000.0,
            payment_method="cash",
            cash_amount=9000.0,
            created_at=datetime(2026, 12, 3, 6, 10, 0),
            voucher_date="20200101",
            voucher_seq=1,
            customer_name="not-today",
        )
    )
    db_session.commit()

    res = client.get("/api/reports/hourly-trend", headers=auth_headers("admin"))
    assert res.status_code == 200, res.text
    rows = res.json()
    assert [row["hour"] for row in rows] == [f"{hour:02d}:00" for hour in range(24)]
    by_hour = {row["hour"]: row["total"] for row in rows}
    assert by_hour["08:00"] == 0.0
    assert by_hour["12:00"] == 1500.0  # 1000 + 500.4 → 1500 Kyat
    assert by_hour["13:00"] == 2000.0
    assert by_hour["05:00"] == 0.0
    assert by_hour["06:00"] == 0.0
    assert sum(row["total"] for row in rows) == 3500.0


def test_printer_test_slip_time_is_myanmar_not_utc_label(db_session):
    from services.printing.service import build_printer_test_ticket_text

    text = build_printer_test_ticket_text(printer_name="P1", role="cashier", db=db_session)
    assert "UTC" not in text
    assert "Time: " in text
    # Myanmar offset present as wall clock (no timezone suffix)
    line = [ln for ln in text.splitlines() if ln.startswith("Time: ")][0]
    assert " UTC" not in line
