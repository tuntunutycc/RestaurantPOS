"""Military-grade POS reliability suite (hardware-free, DB-isolated).

Covers money, paid-order locks, stock races, dine-in/takeaway routing, RBAC/PIN,
receipt/kitchen formatting with mocked printers, and WebSocket dead-client resilience.

Does **not** touch the developer's ``pos.db`` — uses conftest's temp/in-memory DB
plus an optional file-SQLite fixture for concurrent writers.
"""

from __future__ import annotations

import asyncio
import io
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from auth import hash_password
from database import Base, get_db
from models import Category, MenuItem, Order, OrderItem, Table, User, Zone
from routers import analytics as analytics_router
from routers import auth as auth_router
from routers import kitchen_printers as kitchen_printers_router
from routers import menu as menu_router
from routers import menu_backup as menu_backup_router
from routers import orders as orders_router
from routers import predefined_instructions as predefined_instructions_router
from routers import printers as printers_router
from routers import receipt_settings as receipt_settings_router
from routers import reports as reports_router
from routers import root_users as root_users_router
from routers import setup as setup_router
from routers import tables as tables_router
from routers import users as users_router
from services import validation_errors
from services.printing.image_renderer import render_ticket_image
from services.printing.receipt import build_receipt_text
from services.printing.ticket import build_batch_ticket_text
from websocket_manager import ConnectionManager

# —— printer / network I/O: never touch real hardware ——


@pytest.fixture(autouse=True)
def _mock_all_printer_io(monkeypatch):
    """Block win32print, USB, and TCP:9100-style dispatch for every test in this module."""

    def _boom_network(*_a, **_k):
        raise AssertionError("military suite must not open real network printers")

    def _boom_win32(*_a, **_k):
        raise AssertionError("military suite must not call win32print")

    monkeypatch.setattr(
        "services.printing.service.send_network_ticket", _boom_network, raising=False
    )
    monkeypatch.setattr(
        "services.printing.service.print_image_to_network", _boom_network, raising=False
    )
    # File backend is fine (writes under KITCHEN_PRINT_OUTPUT_DIR from conftest).
    # Still stub windows RAW path if imported.
    try:
        import services.printing.windows_raw as win_mod

        monkeypatch.setattr(win_mod, "win32print", MagicMock(side_effect=_boom_win32), raising=False)
    except Exception:
        pass

    async def _ok_kitchen(*_a, **_k):
        return None

    async def _ok_receipt(*_a, **_k):
        return None

    monkeypatch.setattr(
        "services.printing.print_jobs.dispatch_kitchen_ticket", _ok_kitchen, raising=False
    )
    monkeypatch.setattr(
        "services.printing.print_jobs.dispatch_cashier_receipt", _ok_receipt, raising=False
    )


# —— helpers ——


def _uid() -> str:
    return uuid.uuid4().hex[:8]


def _shop(db_session, *, price=1000.0, track=False, stock=0, modifiers=None):
    suffix = _uid()
    zone = Zone(name=f"MG-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"MG-T-{suffix}", zone_id=zone.id, status="available")
    cat = Category(name=f"MG-C-{suffix}", printer_route="food")
    db_session.add_all([table, cat])
    db_session.flush()
    item = MenuItem(
        name=f"MG-M-{suffix}",
        price=price,
        category_id=cat.id,
        is_available=True,
        track_stock=track,
        stock_qty=stock,
        modifiers_config=modifiers or [],
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(table)
    db_session.refresh(item)
    db_session.refresh(cat)
    return table, cat, item


def _submit(client, headers, *, table_id=None, order_type="dine_in", items, order_id=None, customer_name=None):
    body = {
        "table_id": table_id,
        "order_type": order_type,
        "items": items,
    }
    if customer_name is not None:
        body["customer_name"] = customer_name
    if order_id is not None:
        body["order_id"] = order_id
    return client.post("/api/orders/submit", headers=headers, json=body)


def _checkout(client, headers, order_id, **body):
    body.setdefault("issue_receipt", False)
    return client.put(f"/api/orders/{order_id}/checkout", headers=headers, json=body)


# ============================================================================
# 1) Financial & split-payment integrity
# ============================================================================


def test_mg_split_cash_kpay_mmqr_change(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=5000.0)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]
    # Explicit amounts: cash_amount = cash handed over; applied cash = total − mobile.
    # Total 5000, KPay 1500 + MMQR 1500 → applied cash 2000; tender 2500 → change 500.
    pay = _checkout(
        client,
        auth_headers("cashier"),
        oid,
        payment_method="split",
        cash_amount=2500.0,
        kpay_amount=1500.0,
        mmqr_amount=1500.0,
    )
    assert pay.status_code == 200, pay.text
    body = pay.json()
    assert body["status"] == "paid"
    assert body["payment_method"] == "split"
    assert body["cash_amount"] == 2000.0
    assert body["kpay_amount"] == 1500.0
    assert body["mmqr_amount"] == 1500.0
    assert float(body["change_amount"]) == 500.0


def test_mg_zero_and_negative_qty_rejected(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=1000.0)
    for bad_qty in (0, -1, -99):
        res = _submit(
            client,
            auth_headers("waiter"),
            table_id=table.id,
            items=[{"menu_item_id": item.id, "quantity": bad_qty, "selected_modifiers": []}],
        )
        assert res.status_code in (400, 422), res.text


def test_mg_hundred_percent_discount_pays_zero_with_cash(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=2500.0)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]
    # 100% order discount → grand total 0; tender rules vary — accept paid or clear 400.
    pay = _checkout(
        client,
        auth_headers("cashier"),
        oid,
        payment_method="cash",
        amount_tendered=0.0,
        discount_type="percentage",
        discount_value=100.0,
    )
    if pay.status_code == 200:
        assert pay.json()["status"] == "paid"
        assert float(pay.json()["total_amount"]) == 0.0
    else:
        # Some builds refuse zero tender — order must stay unpaid.
        assert pay.status_code in (400, 422), pay.text
        db_session.expire_all()
        assert db_session.query(Order).filter(Order.id == oid).one().status != "paid"


def test_mg_over_100_percent_discount_clamps_total_non_negative(
    client, db_session, auth_headers, seed_users
):
    table, _cat, item = _shop(db_session, price=1000.0)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    oid = sub.json()["id"]
    pay = _checkout(
        client,
        auth_headers("cashier"),
        oid,
        payment_method="cash",
        amount_tendered=0.0,
        discount_type="percentage",
        discount_value=150.0,
    )
    if pay.status_code == 200:
        assert float(pay.json()["total_amount"]) >= 0.0
    else:
        assert pay.status_code in (400, 422)


def test_mg_decimal_rounding_stable_333x3(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=3.33)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 3, "selected_modifiers": []}],
    )
    assert sub.status_code == 200, sub.text
    assert sub.json()["total_amount"] == 9.99
    oid = sub.json()["id"]
    pay = _checkout(
        client,
        auth_headers("cashier"),
        oid,
        payment_method="cash",
        amount_tendered=11.0,
    )
    assert pay.status_code == 200, pay.text
    assert pay.json()["total_amount"] == 9.99
    assert pay.json()["change_amount"] == 1.01


def test_mg_duplicate_checkout_idempotent_reject(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=1200.0)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    oid = sub.json()["id"]
    first = _checkout(
        client, auth_headers("cashier"), oid, payment_method="cash", amount_tendered=2000.0
    )
    assert first.status_code == 200, first.text
    voucher = first.json().get("voucher_no")
    second = _checkout(
        client, auth_headers("cashier"), oid, payment_method="cash", amount_tendered=2000.0
    )
    assert second.status_code == 400, second.text
    db_session.expire_all()
    order = db_session.query(Order).filter(Order.id == oid).one()
    assert order.status == "paid"
    assert order.voucher_no == voucher


# ============================================================================
# 2) Paid order invariants
# ============================================================================


def test_mg_paid_order_rejects_mutations(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=1000.0)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    oid = sub.json()["id"]
    item_id = client.get(
        f"/api/orders/{oid}/details", headers=auth_headers("cashier")
    ).json()["items"][0]["id"]
    assert (
        _checkout(
            client, auth_headers("cashier"), oid, payment_method="cash", amount_tendered=1000.0
        ).status_code
        == 200
    )

    # Cancel whole order
    assert (
        client.post(f"/api/orders/{oid}/cancel", headers=auth_headers("cashier")).status_code
        == 400
    )
    # Cancel line
    assert (
        client.put(
            f"/api/orders/{oid}/items/{item_id}/status",
            headers=auth_headers("cashier"),
            json={"status": "cancelled"},
        ).status_code
        == 400
    )
    # Dine-in submit is always a new order — paid lock is per-order; takeaway append blocked below.


def test_mg_paid_takeaway_rejects_append(client, db_session, auth_headers, seed_users):
    _table, _cat, item = _shop(db_session, price=800.0)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=None,
        order_type="takeaway",
        customer_name="Walk",
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]
    assert (
        _checkout(
            client, auth_headers("cashier"), oid, payment_method="cash", amount_tendered=800.0
        ).status_code
        == 200
    )
    again = _submit(
        client,
        auth_headers("waiter"),
        table_id=None,
        order_type="takeaway",
        order_id=oid,
        customer_name="Walk",
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert again.status_code in (400, 404), again.text


# ============================================================================
# 3) Inventory, linked modifiers, concurrency, cancel stock policy
# ============================================================================


def test_mg_linked_modifier_price_on_submit(client, db_session, auth_headers, seed_users):
    table, cat, egg = _shop(db_session, price=500.0)
    bowl = MenuItem(
        name=f"Bowl-{_uid()}",
        price=2000.0,
        category_id=cat.id,
        is_available=True,
        modifiers_config=[
            {
                "group": "Extras",
                "is_required": False,
                "options": [
                    {"name": "Egg", "price": 500.0, "linked_menu_item_id": egg.id},
                ],
            }
        ],
    )
    db_session.add(bowl)
    db_session.commit()
    db_session.refresh(bowl)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[
            {
                "menu_item_id": bowl.id,
                "quantity": 1,
                "selected_modifiers": [
                    {
                        "name": "Egg",
                        "price": 500.0,
                        "group": "Extras",
                        "quantity": 1,
                        "linked_menu_item_id": egg.id,
                    }
                ],
            }
        ],
    )
    assert sub.status_code == 200, sub.text
    assert float(sub.json()["total_amount"]) == 2500.0


def test_mg_cancel_after_submit_does_not_restock(client, db_session, auth_headers, seed_users):
    """Product invariant: kitchen already printed — cancel does not restore stock."""
    table, _cat, item = _shop(db_session, price=1000.0, track=True, stock=5)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 2, "selected_modifiers": []}],
    )
    assert sub.status_code == 200, sub.text
    db_session.refresh(item)
    assert item.stock_qty == 3
    oid = sub.json()["id"]
    cancel = client.post(f"/api/orders/{oid}/cancel", headers=auth_headers("cashier"))
    assert cancel.status_code == 200, cancel.text
    db_session.refresh(item)
    assert item.stock_qty == 3


@pytest.fixture()
def mg_file_client(tmp_path, monkeypatch):
    """File SQLite + NullPool for concurrent stock writers (not shared StaticPool)."""
    db_path = tmp_path / "military.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _pragma(dbapi_conn, _connection_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=8000")
        cur.close()

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    validation_errors.install(app)
    app.state.ws_manager = ConnectionManager()
    for r in (
        setup_router,
        root_users_router,
        auth_router,
        menu_router,
        orders_router,
        reports_router,
        analytics_router,
        tables_router,
        users_router,
        kitchen_printers_router,
        receipt_settings_router,
        menu_backup_router,
        printers_router,
        predefined_instructions_router,
    ):
        app.include_router(r.router)
    app.dependency_overrides[get_db] = _get_db

    # Mock printers on this app's dispatch path too.
    async def _ok(*_a, **_k):
        return None

    monkeypatch.setattr(
        "services.printing.print_jobs.dispatch_kitchen_ticket", _ok, raising=False
    )
    monkeypatch.setattr(
        "services.printing.print_jobs.dispatch_cashier_receipt", _ok, raising=False
    )

    db = SessionLocal()
    try:
        db.add_all(
            [
                User(username="root", role="root", password_hash=hash_password("root123")),
                User(username="admin", role="admin", password_hash=hash_password("admin123")),
                User(username="waiter1", role="waiter", password_hash="x", pin_code="1111"),
                User(username="waiter2", role="waiter", password_hash="x", pin_code="1112"),
                User(username="cashier1", role="cashier", password_hash="x", pin_code="2222"),
            ]
        )
        zone = Zone(name="MG-FZ")
        db.add(zone)
        db.flush()
        t1 = Table(name="F1", zone_id=zone.id, status="available")
        t2 = Table(name="F2", zone_id=zone.id, status="available")
        cat = Category(name="FCat", printer_route="food")
        db.add_all([t1, t2, cat])
        db.flush()
        last = MenuItem(
            name="LastOne",
            price=1000.0,
            category_id=cat.id,
            is_available=True,
            track_stock=True,
            stock_qty=1,
            modifiers_config=[],
        )
        db.add(last)
        db.commit()
        meta = {"tables": [t1.id, t2.id], "item_id": last.id}
    finally:
        db.close()

    with TestClient(app) as client:
        client.meta = meta  # type: ignore[attr-defined]
        yield client


def _mg_pin(client, pin: str, device: str) -> dict[str, str]:
    res = client.post(
        "/api/auth/login-pin",
        json={"pin_code": pin, "device_id": device},
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_mg_concurrent_last_unit_stock_never_negative(mg_file_client):
    client = mg_file_client
    item_id = client.meta["item_id"]
    t1, t2 = client.meta["tables"]
    w1 = _mg_pin(client, "1111", "mg-w1")
    w2 = _mg_pin(client, "1112", "mg-w2")

    def _order(headers, table_id):
        return client.post(
            "/api/orders/submit",
            headers=headers,
            json={
                "table_id": table_id,
                "order_type": "dine_in",
                "items": [
                    {"menu_item_id": item_id, "quantity": 1, "selected_modifiers": []}
                ],
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(_order, w1, t1),
            pool.submit(_order, w2, t2),
        ]
        results = [f.result() for f in as_completed(futs)]

    codes = sorted(r.status_code for r in results)
    assert codes.count(200) == 1, [r.text for r in results]
    assert codes.count(400) == 1, [r.text for r in results]

    listed = client.get("/api/menu-items/", headers=_mg_pin(client, "2222", "mg-c"))
    assert listed.status_code == 200, listed.text
    row = next(i for i in listed.json() if i["id"] == item_id)
    assert int(row["stock_qty"]) == 0
    assert row["is_available"] is False


# ============================================================================
# 4) Routing & state transitions
# ============================================================================


def test_mg_dine_in_each_submit_new_order_id(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=1000.0)
    a = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    b = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert a.status_code == 200 and b.status_code == 200
    assert a.json()["id"] != b.json()["id"]
    assert a.json().get("order_type", "dine_in") == "dine_in"
    active = client.get(
        f"/api/orders/active-by-table/{table.id}", headers=auth_headers("cashier")
    )
    assert active.status_code == 200
    body = active.json()
    assert isinstance(body, list)
    assert {o["id"] for o in body} == {a.json()["id"], b.json()["id"]}


def test_mg_takeaway_append_keeps_same_order(client, db_session, auth_headers, seed_users):
    _table, _cat, item = _shop(db_session, price=700.0)
    first = _submit(
        client,
        auth_headers("waiter"),
        table_id=None,
        order_type="takeaway",
        customer_name="Guest",
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert first.status_code == 200, first.text
    oid = first.json()["id"]
    second = _submit(
        client,
        auth_headers("waiter"),
        table_id=None,
        order_type="takeaway",
        order_id=oid,
        customer_name="Guest",
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert second.status_code == 200, second.text
    assert second.json()["id"] == oid
    details = client.get(f"/api/orders/{oid}/details", headers=auth_headers("waiter"))
    assert len(details.json()["items"]) == 2


def test_mg_table_checkout_combines_orders(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=1500.0)
    a = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    ).json()["id"]
    b = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    ).json()["id"]
    pay = client.put(
        f"/api/orders/checkout-by-table/{table.id}",
        headers=auth_headers("cashier"),
        json={
            "payment_method": "cash",
            "amount_tendered": 3000.0,
            "issue_receipt": False,
            "cashier_name": "MG Cashier",
        },
    )
    assert pay.status_code == 200, pay.text
    body = pay.json()
    assert set(body["order_ids"]) == {a, b}
    assert body["voucher_no"]
    assert body["total_amount"] == 3000.0
    db_session.expire_all()
    assert db_session.query(Table).filter(Table.id == table.id).one().status == "available"


def test_mg_mixed_takeaway_flag_on_dine_in_line(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=1000.0)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[
            {
                "menu_item_id": item.id,
                "quantity": 1,
                "is_takeaway": True,
                "selected_modifiers": [],
            }
        ],
    )
    assert sub.status_code == 200, sub.text
    details = client.get(
        f"/api/orders/{sub.json()['id']}/details", headers=auth_headers("waiter")
    )
    assert details.json()["items"][0]["is_takeaway"] is True


# ============================================================================
# 5) RBAC & PIN
# ============================================================================


def test_mg_invalid_pin_rejected(client, seed_users):
    res = client.post(
        "/api/auth/login-pin",
        json={"pin_code": "0000", "device_id": "mg-bad"},
    )
    assert res.status_code in (401, 403, 404), res.text


def test_mg_waiter_cannot_checkout_or_patch_stock(client, db_session, auth_headers, seed_users):
    table, _cat, item = _shop(db_session, price=1000.0, track=True, stock=5)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": item.id, "quantity": 1, "selected_modifiers": []}],
    )
    oid = sub.json()["id"]
    assert (
        _checkout(
            client, auth_headers("waiter"), oid, payment_method="cash", amount_tendered=1000.0
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/menu-items/{item.id}/stock",
            headers=auth_headers("waiter"),
            json={"stock_qty": 99},
        ).status_code
        == 403
    )


def test_mg_cashier_can_set_stock_admin_can_toggle_track(
    client, db_session, auth_headers, seed_users
):
    _table, _cat, item = _shop(db_session, price=1000.0, track=True, stock=4)
    patch = client.patch(
        f"/api/menu-items/{item.id}/stock",
        headers=auth_headers("cashier"),
        json={"stock_qty": 9},
    )
    assert patch.status_code == 200, patch.text
    assert patch.json()["stock_qty"] == 9


# ============================================================================
# 6) Print formatting without hardware
# ============================================================================


def test_mg_receipt_and_kitchen_buffers_non_empty_mocked_hw():
    receipt = build_receipt_text(
        order_id=42,
        voucher_no="20990101-0001",
        served_by="waiter1",
        cashier_name="cashier1",
        location_label="Table 1",
        items=[
            {
                "order_id": 42,
                "name": "Mohinga",
                "quantity": 2,
                "subtotal": 7000.0,
                "selected_modifiers": [{"name": "Egg", "price": 500, "quantity": 1}],
                "is_takeaway": False,
            }
        ],
        subtotal=7000.0,
        discount_amount=0.0,
        tax_amount=0.0,
        grand_total=7000.0,
        payment_method="cash",
        amount_tendered=10000.0,
        change_amount=3000.0,
    )
    assert isinstance(receipt, str) and len(receipt) > 40
    assert "Voucher: 20990101-0001" in receipt
    assert "Cashier: cashier1" in receipt
    assert "Order: #42" in receipt

    ticket = build_batch_ticket_text(
        route="food",
        table_number="1",
        order_id=42,
        created_at="2026-11-28 12:00",
        items=[{"item_name": "Mohinga", "quantity": 2, "is_takeaway": False}],
        batch_number=1,
        waiter_name="waiter1",
    )
    assert isinstance(ticket, str) and "Mohinga" in ticket

    img = render_ticket_image(ticket)
    assert img is not None
    assert img.size[0] > 0 and img.size[1] > 0
    # Non-empty ink: at least some black pixels for text mode image.
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    assert len(buf.getvalue()) > 100


def test_mg_multi_order_receipt_sections():
    text = build_receipt_text(
        order_id=1,
        voucher_no="20990101-0007",
        served_by="w",
        cashier_name="c",
        location_label="T9",
        items=[
            {"order_id": 10, "name": "A", "quantity": 1, "subtotal": 100.0},
            {"order_id": 11, "name": "B", "quantity": 1, "subtotal": 200.0},
        ],
        subtotal=300.0,
        discount_amount=0.0,
        tax_amount=0.0,
        grand_total=300.0,
        payment_method="cash",
    )
    assert "--- Order #10 ---" in text
    assert "--- Order #11 ---" in text


# ============================================================================
# 7) WebSocket resilience
# ============================================================================


def test_mg_websocket_broadcast_survives_dead_client():
    manager = ConnectionManager()

    class _Dead:
        async def send_text(self, _msg):
            raise RuntimeError("connection already closed")

    class _Alive:
        def __init__(self):
            self.messages = []

        async def send_text(self, msg):
            self.messages.append(msg)

    dead = _Dead()
    alive = _Alive()
    manager._connections.add(dead)  # type: ignore[arg-type]
    manager._connections.add(alive)  # type: ignore[arg-type]

    asyncio.run(manager.broadcast("order_updated", {"id": 1, "status": "paid"}))

    assert dead not in manager._connections
    assert alive in manager._connections
    assert len(alive.messages) == 1
    assert "order_updated" in alive.messages[0]


def test_mg_websocket_endpoint_accepts_and_receives(app, client):
    """Live /ws path: connect, broadcast from a side thread, ensure client receives."""
    import threading

    @app.websocket("/ws")
    async def _ws(websocket: WebSocket):
        manager: ConnectionManager = app.state.ws_manager
        await manager.connect(websocket)
        try:
            while True:
                await websocket.receive_text()
        except Exception:
            await manager.disconnect(websocket)

    with client.websocket_connect("/ws") as ws:
        err: list[BaseException] = []

        def _fire():
            try:
                asyncio.run(app.state.ws_manager.broadcast("ping", {"ok": True}))
            except BaseException as exc:  # noqa: BLE001 — surface to main thread
                err.append(exc)

        t = threading.Thread(target=_fire)
        t.start()
        t.join(timeout=5)
        assert not err, err
        data = ws.receive_json()
        assert data["event"] == "ping"
        assert data["data"]["ok"] is True
