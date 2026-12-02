"""specs/feature-history-access: cashier + account history access, per-cashier filter."""

from __future__ import annotations

import itertools
import uuid
from datetime import datetime, timedelta

import pytest

from models import Category, MenuItem, Order, OrderItem, PrintJob, User
from services.report_access import (
    ACCOUNT_ACCESS_DENIED_DETAIL,
    account_oldest_allowed_start,
)

DAY = "2026-10-05"
VOUCHER_DAY = "20261005"
WHEN = datetime(2026, 10, 5, 4, 0, 0)  # 10:30 Myanmar, same ledger day
_SEQ = itertools.count(1000)  # shared test DB: keep voucher numbers unique


@pytest.fixture()
def world(db_session):
    """Two extra cashiers + one dish; every test gets fresh, uniquely named rows."""
    # User ids are recycled between tests, so stale orders would be attributed to the
    # new users: start from an empty order book.
    db_session.query(PrintJob).delete()
    db_session.query(OrderItem).delete()
    db_session.query(Order).delete()
    db_session.commit()
    tag = uuid.uuid4().hex[:6]
    cat = Category(name=f"HA-C-{tag}", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    dish = MenuItem(
        name=f"HA Dish {tag}",
        price=1000.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[],
    )
    users = {}
    for key in ("a", "b"):
        u = User(
            username=f"ha-cashier-{key}-{tag}",
            role="cashier",
            password_hash="x",
            pin_code=None,
        )
        db_session.add(u)
        users[key] = u
    db_session.add(dish)
    db_session.commit()
    for u in users.values():
        db_session.refresh(u)
    db_session.refresh(dish)

    def paid(by: User, total: float = 1000.0, disc=False) -> Order:
        o = Order(
            status="paid",
            total_amount=total,
            order_type="takeaway",
            payment_method="cash",
            checked_out_by_id=by.id,
            cashier_name=by.username,
            voucher_date=VOUCHER_DAY,
            voucher_seq=next(_SEQ),
            discount_type="amount" if disc else None,
            discount_value=100.0 if disc else 0.0,
            created_at=WHEN,
        )
        db_session.add(o)
        db_session.flush()
        db_session.add(
            OrderItem(
                order_id=o.id,
                menu_item_id=dish.id,
                quantity=1,
                subtotal=total,
                menu_item_name_at_sale=dish.name,
                item_status="served",
                selected_modifiers=[],
            )
        )
        db_session.commit()
        return o

    def voided(by: User, *, paid_bill_by: User | None = None) -> Order:
        """Full void (paid_bill_by None) or a paid bill with one voided line."""
        o = Order(
            status="paid" if paid_bill_by else "cancelled",
            total_amount=1000.0 if paid_bill_by else 0.0,
            order_type="takeaway",
            payment_method="cash" if paid_bill_by else None,
            checked_out_by_id=paid_bill_by.id if paid_bill_by else None,
            voucher_date=VOUCHER_DAY,
            created_at=WHEN,
        )
        db_session.add(o)
        db_session.flush()
        db_session.add(
            OrderItem(
                order_id=o.id,
                menu_item_id=dish.id,
                quantity=1,
                subtotal=1000.0,
                menu_item_name_at_sale=dish.name,
                item_status="cancelled",
                cancelled_by_id=by.id,
                cancelled_at=WHEN,
                selected_modifiers=[],
            )
        )
        if paid_bill_by:
            db_session.add(
                OrderItem(
                    order_id=o.id,
                    menu_item_id=dish.id,
                    quantity=1,
                    subtotal=1000.0,
                    menu_item_name_at_sale=dish.name,
                    item_status="served",
                    selected_modifiers=[],
                )
            )
        db_session.commit()
        return o

    return {"a": users["a"], "b": users["b"], "paid": paid, "voided": voided}


def _ids(res) -> set[int]:
    assert res.status_code == 200, res.text
    return {o["id"] for o in res.json()["orders"]}


# --------------------------------------------------------------------------- roles


def test_cashier_can_see_cancelled_and_all(client, auth_headers, world):
    full = world["voided"](world["b"])
    partial = world["voided"](world["a"], paid_bill_by=world["b"])
    for status in ("cancelled", "all"):
        res = client.get(
            f"/api/orders/daily-history?date={DAY}&status={status}",
            headers=auth_headers("cashier"),
        )
        assert {full.id, partial.id} <= _ids(res), status
    exp = client.get(
        f"/api/orders/daily-history/export?date={DAY}&status=cancelled",
        headers=auth_headers("cashier"),
    )
    assert exp.status_code == 200, exp.text
    assert client.get(
        f"/api/orders/daily-vouchers?date={DAY}", headers=auth_headers("cashier")
    ).status_code == 200


def test_account_can_read_all_three_views_within_lookback(client, auth_headers, world):
    # Account may only look back 90 days, so make the data recent: use the oldest
    # allowed day itself (inclusive boundary).
    day = account_oldest_allowed_start().isoformat()
    h = auth_headers("account")
    for path in (
        f"/api/orders/daily-history?date={day}",
        f"/api/orders/daily-history?date={day}&status=cancelled",
        f"/api/orders/daily-history?date={day}&status=all",
        f"/api/orders/daily-vouchers?date={day}",
        f"/api/orders/daily-history/export?date={day}&status=all",
    ):
        res = client.get(path, headers=h)
        assert res.status_code == 200, (path, res.text)


def test_account_blocked_beyond_90_days_on_every_endpoint(client, auth_headers):
    too_old = (account_oldest_allowed_start() - timedelta(days=1)).isoformat()
    h = auth_headers("account")
    for path in (
        f"/api/orders/daily-history?date={too_old}",
        f"/api/orders/daily-history?date={too_old}&status=cancelled",
        f"/api/orders/daily-vouchers?date={too_old}",
        f"/api/orders/daily-history/export?date={too_old}",
    ):
        res = client.get(path, headers=h)
        assert res.status_code == 400, (path, res.text)
        assert res.json()["detail"] == ACCOUNT_ACCESS_DENIED_DETAIL
    # Admin has no cap.
    assert client.get(
        f"/api/orders/daily-history?date={too_old}", headers=auth_headers("admin")
    ).status_code == 200


def test_waiter_still_forbidden_everywhere(client, auth_headers):
    h = auth_headers("waiter")
    for path in (
        f"/api/orders/daily-history?date={DAY}",
        f"/api/orders/daily-history?date={DAY}&status=cancelled",
        f"/api/orders/daily-vouchers?date={DAY}",
        f"/api/orders/daily-history/export?date={DAY}",
        "/api/orders/history-cashiers",
    ):
        assert client.get(path, headers=h).status_code == 403, path


def test_history_routes_are_read_only_for_account(client, auth_headers):
    h = auth_headers("account")
    assert client.post("/api/orders/1/cancel", headers=h).status_code == 403


# ---------------------------------------------------------------- cashier filter


def test_cashier_filter_paid_orders_and_totals(client, auth_headers, world):
    a, b = world["a"], world["b"]
    a1, a2 = world["paid"](a, 1000.0), world["paid"](a, 2500.0)
    b1 = world["paid"](b, 4000.0)
    res = client.get(
        f"/api/orders/daily-history?date={DAY}&cashier_id={a.id}",
        headers=auth_headers("cashier"),
    )
    assert _ids(res) == {a1.id, a2.id}
    body = res.json()
    assert body["order_count"] == 2
    assert body["grand_total"] == 3500.0
    assert {o["cashier_name"] for o in body["orders"]} == {a.username}
    res_b = client.get(
        f"/api/orders/daily-history?date={DAY}&cashier_id={b.id}",
        headers=auth_headers("admin"),
    )
    assert _ids(res_b) == {b1.id}
    assert res_b.json()["grand_total"] == 4000.0


def test_cashier_filter_vouchers(client, auth_headers, world):
    a, b = world["a"], world["b"]
    va = world["paid"](a, 1500.0).voucher_no
    world["paid"](b, 700.0)
    res = client.get(
        f"/api/orders/daily-vouchers?date={DAY}&cashier_id={a.id}",
        headers=auth_headers("cashier"),
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert [r["voucher_no"] for r in body["vouchers"]] == [va]
    assert body["grand_total"] == 1500.0
    assert body["voucher_count"] == 1


def test_cashier_filter_cancelled_is_who_voided(client, auth_headers, world):
    a, b = world["a"], world["b"]
    full_by_a = world["voided"](a)
    partial_by_a = world["voided"](a, paid_bill_by=b)
    full_by_b = world["voided"](b)
    res = client.get(
        f"/api/orders/daily-history?date={DAY}&status=cancelled&cashier_id={a.id}",
        headers=auth_headers("cashier"),
    )
    ids = _ids(res)
    assert {full_by_a.id, partial_by_a.id} <= ids
    assert full_by_b.id not in ids


def test_cashier_filter_all_is_union_of_checkout_and_void(client, auth_headers, world):
    a, b = world["a"], world["b"]
    checked_by_a = world["paid"](a)
    voided_by_a = world["voided"](a)
    other_paid = world["paid"](b)
    other_void = world["voided"](b)
    ids = _ids(
        client.get(
            f"/api/orders/daily-history?date={DAY}&status=all&cashier_id={a.id}",
            headers=auth_headers("cashier"),
        )
    )
    assert {checked_by_a.id, voided_by_a.id} <= ids
    assert not ({other_paid.id, other_void.id} & ids)


def test_cashier_filter_unknown_id_is_empty(client, auth_headers, world):
    world["paid"](world["a"])
    for status in ("paid", "cancelled", "all"):
        res = client.get(
            f"/api/orders/daily-history?date={DAY}&status={status}&cashier_id=99999999",
            headers=auth_headers("admin"),
        )
        assert res.status_code == 200
        assert res.json()["order_count"] == 0
        assert res.json()["grand_total"] == 0.0
    assert (
        client.get(
            f"/api/orders/daily-history?date={DAY}&cashier_id=abc",
            headers=auth_headers("admin"),
        ).status_code
        == 422
    )


def test_cashier_filter_combines_with_discount_filter(client, auth_headers, world):
    a = world["a"]
    plain = world["paid"](a)
    discounted = world["paid"](a, 900.0, disc=True)
    ids = _ids(
        client.get(
            f"/api/orders/daily-history?date={DAY}&cashier_id={a.id}&discount=order",
            headers=auth_headers("cashier"),
        )
    )
    assert discounted.id in ids and plain.id not in ids


def test_export_respects_cashier_filter(client, auth_headers, world):
    from io import BytesIO

    from openpyxl import load_workbook

    a, b = world["a"], world["b"]
    mine, theirs = world["paid"](a), world["paid"](b)
    res = client.get(
        f"/api/orders/daily-history/export?date={DAY}&cashier_id={a.id}",
        headers=auth_headers("cashier"),
    )
    assert res.status_code == 200
    ws = load_workbook(BytesIO(res.content)).active
    order_ids = {int(r[0]) for r in ws.iter_rows(min_row=2, values_only=True) if isinstance(r[0], int)}
    assert mine.id in order_ids and theirs.id not in order_ids


def test_account_cashier_filter_works_within_lookback(client, auth_headers, world):
    day = account_oldest_allowed_start().isoformat()
    res = client.get(
        f"/api/orders/daily-history?date={day}&status=all&cashier_id={world['a'].id}",
        headers=auth_headers("account"),
    )
    assert res.status_code == 200, res.text


# ------------------------------------------------------------- dropdown endpoint


def test_history_cashiers_lists_cashiers_and_actors(client, db_session, auth_headers, world):
    # An admin who checked out a bill must be filterable too.
    admin = db_session.query(User).filter(User.role == "admin").first()
    world["paid"](admin)
    for role in ("cashier", "account", "admin", "root"):
        res = client.get("/api/orders/history-cashiers", headers=auth_headers(role))
        assert res.status_code == 200, (role, res.text)
        rows = res.json()
        assert rows and set(rows[0]) == {"id", "username", "role"}
        ids = {r["id"] for r in rows}
        assert world["a"].id in ids and world["b"].id in ids
        assert admin.id in ids
        names = [r["username"] for r in rows]
        assert names == sorted(names)
    # A waiter with no checkout/void activity is not offered.
    waiters = [r for r in rows if r["role"] == "waiter"]
    assert waiters == []
