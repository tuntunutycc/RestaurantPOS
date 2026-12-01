"""Comprehensive backend / reliability suite (hardware-free, DB-isolated).

Uses conftest temp/in-memory DB — never touches developer ``pos.db``.
All USB/LAN/Windows spooler I/O is mocked; print *builders* still run fully.
"""

from __future__ import annotations

import asyncio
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
from models import Category, MenuItem, Order, OrderItem, PrintJob, Table, User, Zone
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
from services.printing.settings import seed_default_printers, seed_kitchen_printer_settings
from services.printing.ticket import build_batch_ticket_text
from websocket_manager import ConnectionManager


@pytest.fixture(autouse=True)
def _mock_hardware_printer_io(monkeypatch):
    """Never open TCP:9100 or win32print; builders/dispatch still execute in-process."""

    def _boom_net(*_a, **_k):
        raise AssertionError("backend_full suite must not open real network printers")

    def _boom_win(*_a, **_k):
        raise AssertionError("backend_full suite must not call win32print")

    monkeypatch.setattr(
        "services.printing.service.send_network_ticket", _boom_net, raising=False
    )
    monkeypatch.setattr(
        "services.printing.service.print_image_to_network", _boom_net, raising=False
    )
    try:
        import services.printing.windows_raw as win_mod

        monkeypatch.setattr(
            win_mod, "win32print", MagicMock(side_effect=_boom_win), raising=False
        )
    except Exception:
        pass

    # Allow file-backend / in-memory dispatch; capture payloads.
    kitchen_calls: list[dict] = []
    receipt_calls: list[dict] = []

    async def _kitchen(route, ticket, **kwargs):
        kitchen_calls.append({"route": route, "ticket": ticket, **kwargs})

    async def _receipt(**kwargs):
        receipt_calls.append(dict(kwargs))

    monkeypatch.setattr(
        "services.printing.print_jobs.dispatch_kitchen_ticket", _kitchen, raising=False
    )
    monkeypatch.setattr(
        "services.printing.print_jobs.dispatch_cashier_receipt", _receipt, raising=False
    )
    yield {"kitchen": kitchen_calls, "receipt": receipt_calls}


def _uid() -> str:
    return uuid.uuid4().hex[:8]


def _seed_shop(
    db_session,
    *,
    food_price=2000.0,
    drink_price=800.0,
    track=False,
    stock=0,
    modifiers=None,
    myanmar_name=False,
):
    suffix = _uid()
    zone = Zone(name=f"BF-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    table = Table(name=f"BF-T-{suffix}", zone_id=zone.id, status="available")
    food_cat = Category(name=f"BF-Food-{suffix}", printer_route="food")
    drink_cat = Category(name=f"BF-Drink-{suffix}", printer_route="drinks")
    db_session.add_all([table, food_cat, drink_cat])
    db_session.flush()
    food_name = f"မုန့်ဟင်းခါး-{suffix}" if myanmar_name else f"BF-FoodItem-{suffix}"
    drink_name = f"လဖက်ရည်-{suffix}" if myanmar_name else f"BF-DrinkItem-{suffix}"
    food = MenuItem(
        name=food_name,
        price=food_price,
        category_id=food_cat.id,
        is_available=True,
        track_stock=track,
        stock_qty=stock,
        modifiers_config=modifiers or [],
    )
    drink = MenuItem(
        name=drink_name,
        price=drink_price,
        category_id=drink_cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add_all([food, drink])
    db_session.commit()
    for obj in (table, food, drink, food_cat, drink_cat):
        db_session.refresh(obj)
    return table, food, drink, food_cat, drink_cat


def _submit(client, headers, *, table_id=None, order_type="dine_in", items, **extra):
    body = {"table_id": table_id, "order_type": order_type, "items": items, **extra}
    return client.post("/api/orders/submit", headers=headers, json=body)


def _checkout(client, headers, order_id, **body):
    body.setdefault("issue_receipt", False)
    return client.put(f"/api/orders/{order_id}/checkout", headers=headers, json=body)


# —— 1. Auth & RBAC ——


def test_bf_pin_login_logout_and_invalid_pin(client, seed_users, auth_headers):
    ok = client.post(
        "/api/auth/login-pin",
        json={"pin_code": "1111", "device_id": "bf-device-a"},
    )
    assert ok.status_code == 200, ok.text
    token1 = ok.json()["access_token"]
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token1}"})
    assert me.status_code == 200
    assert me.json()["role"] == "waiter"

    # Second login on single-device role revokes prior session (server-side logout).
    ok2 = client.post(
        "/api/auth/login-pin",
        json={"pin_code": "1111", "device_id": "bf-device-b"},
    )
    assert ok2.status_code == 200, ok2.text
    dead = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token1}"})
    assert dead.status_code == 401

    bad = client.post(
        "/api/auth/login-pin",
        json={"pin_code": "0000", "device_id": "bf-device-c"},
    )
    assert bad.status_code in (401, 403, 404)


def test_bf_waiter_blocked_from_checkout_and_menu_destructive(
    client, db_session, auth_headers, seed_users
):
    table, food, *_ = _seed_shop(db_session)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]

    checkout = _checkout(
        client,
        auth_headers("waiter"),
        oid,
        payment_method="cash",
        amount_tendered=2000.0,
    )
    assert checkout.status_code == 403, checkout.text

    delete = client.delete(
        f"/api/menu-items/{food.id}", headers=auth_headers("waiter")
    )
    assert delete.status_code == 403, delete.text


# —— 2. Order lifecycle & snapshots ——


def test_bf_dine_in_takeaway_and_addon_new_order_id(
    client, db_session, auth_headers, seed_users
):
    table, food, drink, *_ = _seed_shop(db_session)
    first = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert first.status_code == 200, first.text
    oid1 = first.json()["id"]

    addon = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": drink.id, "quantity": 1, "selected_modifiers": []}],
    )
    assert addon.status_code == 200, addon.text
    oid2 = addon.json()["id"]
    assert oid2 != oid1

    tw = _submit(
        client,
        auth_headers("waiter"),
        order_type="takeaway",
        customer_name="Walk-in A",
        items=[{"menu_item_id": drink.id, "quantity": 2, "selected_modifiers": []}],
    )
    assert tw.status_code == 200, tw.text
    tw_id = tw.json()["id"]
    tw_detail = client.get(
        f"/api/orders/{tw_id}/details", headers=auth_headers("waiter")
    )
    assert tw_detail.status_code == 200, tw_detail.text
    assert tw_detail.json().get("order_type") == "takeaway"

    # No table transfer/merge API in this build — assert OpenAPI has none.
    paths = client.get("/openapi.json").json()["paths"]
    transferish = [
        p
        for p in paths
        if any(k in p.lower() for k in ("transfer", "merge", "move-table", "combine"))
    ]
    assert transferish == []


def test_bf_modifier_snapshot_survives_menu_edit_and_delete(
    client, db_session, auth_headers, seed_users
):
    mods = [
        {
            "name": "Add-ons",
            "required": False,
            "max_select": 2,
            "options": [
                {"name": "ပဲကြော်", "price": 200.0},
                {"name": "ဥ", "price": 300.0},
            ],
        }
    ]
    table, food, *_ = _seed_shop(db_session, food_price=1000.0, modifiers=mods)
    original_name = food.name
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[
            {
                "menu_item_id": food.id,
                "quantity": 1,
                "selected_modifiers": [
                    {"group_name": "Add-ons", "name": "ပဲကြော်", "price": 200.0, "quantity": 1}
                ],
            }
        ],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]
    details = client.get(
        f"/api/orders/{oid}/details", headers=auth_headers("waiter")
    ).json()
    line = details["items"][0]
    snap_name = line.get("menu_item_name") or line.get("menu_item_name_at_sale")
    assert snap_name == original_name
    assert float(line["subtotal"]) >= 1200.0

    # Rename + soft-delete live menu; paid/open order snapshot must hold.
    client.put(
        f"/api/menu-items/{food.id}",
        headers=auth_headers("admin"),
        json={"name": "RENAMED-LIVE", "price": 9999.0},
    )
    client.delete(f"/api/menu-items/{food.id}", headers=auth_headers("admin"))
    details2 = client.get(
        f"/api/orders/{oid}/details", headers=auth_headers("cashier")
    ).json()
    line2 = details2["items"][0]
    assert (line2.get("menu_item_name") or line2.get("menu_item_name_at_sale")) == original_name
    assert float(line2["subtotal"]) == float(line["subtotal"])


def test_bf_paid_order_rejects_add_cancel_and_double_pay(
    client, db_session, auth_headers, seed_users
):
    table, food, *_ = _seed_shop(db_session, food_price=1500.0)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []}],
    )
    oid = sub.json()["id"]
    item_id = (
        client.get(f"/api/orders/{oid}/details", headers=auth_headers("cashier"))
        .json()["items"][0]["id"]
    )
    pay = _checkout(
        client,
        auth_headers("cashier"),
        oid,
        payment_method="cash",
        amount_tendered=1500.0,
    )
    assert pay.status_code == 200, pay.text

    again = _checkout(
        client,
        auth_headers("cashier"),
        oid,
        payment_method="cash",
        amount_tendered=1500.0,
    )
    assert again.status_code == 400, again.text

    cancel = client.put(
        f"/api/orders/{oid}/items/{item_id}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert cancel.status_code in (400, 403, 409), cancel.text

    append = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        order_id=oid,
        items=[{"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []}],
    )
    # Dine-in always new order id — paid order_id append should fail or ignore.
    assert append.status_code in (200, 400, 404, 422)
    if append.status_code == 200:
        assert append.json()["id"] != oid


# —— 3. Financial accuracy ——


def test_bf_cash_kpay_split_discount_and_adversarial(
    client, db_session, auth_headers, seed_users
):
    table, food, *_ = _seed_shop(db_session, food_price=4000.0)

    # Cash with change
    s1 = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []}],
    )
    p1 = _checkout(
        client,
        auth_headers("cashier"),
        s1.json()["id"],
        payment_method="cash",
        amount_tendered=5000.0,
    )
    assert p1.status_code == 200, p1.text
    assert float(p1.json()["change_amount"]) == 1000.0

    # KPay exact
    s2 = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []}],
    )
    p2 = _checkout(
        client,
        auth_headers("cashier"),
        s2.json()["id"],
        payment_method="kpay",
        amount_tendered=4000.0,
    )
    assert p2.status_code == 200, p2.text

    # Split + 10% discount
    s3 = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []}],
    )
    p3 = _checkout(
        client,
        auth_headers("cashier"),
        s3.json()["id"],
        payment_method="split",
        cash_amount=2000.0,
        kpay_amount=1600.0,
        mmqr_amount=0.0,
        discount_type="percentage",
        discount_value=10.0,
    )
    assert p3.status_code == 200, p3.text
    assert float(p3.json()["total_amount"]) == 3600.0

    # Adversarial: >100% discount → non-negative total
    s4 = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []}],
    )
    p4 = _checkout(
        client,
        auth_headers("cashier"),
        s4.json()["id"],
        payment_method="cash",
        amount_tendered=0.0,
        discount_type="percentage",
        discount_value=150.0,
    )
    if p4.status_code == 200:
        assert float(p4.json()["total_amount"]) >= 0.0
    else:
        assert p4.status_code in (400, 422)

    # Zero / negative qty
    for qty in (0, -2):
        bad = _submit(
            client,
            auth_headers("waiter"),
            table_id=table.id,
            items=[{"menu_item_id": food.id, "quantity": qty, "selected_modifiers": []}],
        )
        assert bad.status_code in (400, 422), bad.text


# —— 4. Inventory & concurrency ——


@pytest.fixture()
def file_client(tmp_path, monkeypatch):
    db_path = tmp_path / "backend_full_concurrency.db"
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

    # Concurrent writers + print queue workers on one TestClient can stall;
    # keep submit/checkout under test, skip background print dispatch here.
    async def _no_enqueue(_db, _ids):
        return None

    monkeypatch.setattr("routers.orders.enqueue_print_jobs", _no_enqueue)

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
        db.commit()
    finally:
        db.close()

    with TestClient(app) as client:
        yield client, SessionLocal


def _pin(client, pin: str, device: str) -> dict:
    res = client.post(
        "/api/auth/login-pin", json={"pin_code": pin, "device_id": device}
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_bf_concurrent_last_stock_unit_never_negative(file_client):
    client, SessionLocal = file_client
    db = SessionLocal()
    try:
        zone = Zone(name="BF-CZ")
        db.add(zone)
        db.flush()
        table = Table(name="BF-CT", zone_id=zone.id, status="available")
        cat = Category(name="BF-CC", printer_route="food")
        db.add_all([table, cat])
        db.flush()
        item = MenuItem(
            name="LastUnit",
            price=1000.0,
            category_id=cat.id,
            is_available=True,
            track_stock=True,
            stock_qty=1,
        )
        db.add(item)
        db.commit()
        tid, iid = table.id, item.id
    finally:
        db.close()

    h1 = _pin(client, "1111", "bf-w1")
    h2 = _pin(client, "1112", "bf-w2")
    payload = {
        "table_id": tid,
        "order_type": "dine_in",
        "items": [{"menu_item_id": iid, "quantity": 1, "selected_modifiers": []}],
    }

    def _race(headers):
        c = client  # shared TestClient is thread-safe enough for this suite
        return c.post("/api/orders/submit", headers=headers, json=payload).status_code

    with ThreadPoolExecutor(max_workers=2) as ex:
        codes = list(ex.map(_race, [h1, h2]))
    assert sorted(codes).count(200) == 1
    assert 400 in codes or 409 in codes or codes.count(200) == 1

    db = SessionLocal()
    try:
        item = db.query(MenuItem).filter(MenuItem.id == iid).one()
        assert int(item.stock_qty) == 0
        assert item.stock_qty >= 0
        assert item.is_available is False
    finally:
        db.close()


def test_bf_cancel_after_submit_does_not_restock(
    client, db_session, auth_headers, seed_users
):
    """Product rule: cancel after submit does NOT restore stock (kitchen already notified)."""
    table, food, *_ = _seed_shop(db_session, track=True, stock=5)
    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[{"menu_item_id": food.id, "quantity": 2, "selected_modifiers": []}],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]
    db_session.expire_all()
    assert db_session.get(MenuItem, food.id).stock_qty == 3

    item_id = (
        client.get(f"/api/orders/{oid}/details", headers=auth_headers("cashier"))
        .json()["items"][0]["id"]
    )
    cancel = client.put(
        f"/api/orders/{oid}/items/{item_id}/status",
        headers=auth_headers("cashier"),
        json={"status": "cancelled"},
    )
    assert cancel.status_code == 200, cancel.text
    db_session.expire_all()
    assert db_session.get(MenuItem, food.id).stock_qty == 3


def test_bf_burst_writes_no_database_locked(file_client):
    client, SessionLocal = file_client
    db = SessionLocal()
    try:
        zone = Zone(name="BF-BZ")
        db.add(zone)
        db.flush()
        tables = []
        cat = Category(name="BF-BC", printer_route="food")
        db.add(cat)
        db.flush()
        item = MenuItem(
            name="BurstItem",
            price=500.0,
            category_id=cat.id,
            is_available=True,
        )
        db.add(item)
        for i in range(4):
            t = Table(name=f"BF-BT{i}", zone_id=zone.id, status="available")
            db.add(t)
            tables.append(t)
        db.commit()
        ids = [t.id for t in tables]
        iid = item.id
    finally:
        db.close()

    # One waiter token (PIN roles are single-device — do not re-login mid-burst).
    headers = _pin(client, "1111", "bf-burst-shared")

    def _one(i):
        return client.post(
            "/api/orders/submit",
            headers=headers,
            json={
                "table_id": ids[i],
                "order_type": "dine_in",
                "items": [{"menu_item_id": iid, "quantity": 1, "selected_modifiers": []}],
            },
        )

    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(_one, i) for i in range(4)]
        results = [f.result() for f in as_completed(futs)]
    for res in results:
        assert res.status_code == 200, res.text
        assert "database is locked" not in res.text.lower()


# —— 5. WebSocket + mocked printing ——


def test_bf_websocket_survives_dead_client_and_continues():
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


def test_bf_websocket_endpoint_receives_broadcast(app, client, seed_users):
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
                asyncio.run(app.state.ws_manager.broadcast("new_order_batch", {"hello": True}))
            except BaseException as exc:  # noqa: BLE001
                err.append(exc)

        t = threading.Thread(target=_fire)
        t.start()
        t.join(timeout=5)
        assert not err, err
        msg = ws.receive_json()
        assert msg.get("event") == "new_order_batch"
        assert msg.get("data", {}).get("hello") is True


def test_bf_print_builders_myanmar_and_route_kitchen_vs_bar(
    client, db_session, auth_headers, seed_users, _mock_hardware_printer_io
):
    from models import KitchenPrinterSettings

    seed_kitchen_printer_settings(db_session)
    seed_default_printers(db_session, force=True)
    settings = db_session.query(KitchenPrinterSettings).filter_by(id=1).first()
    settings.backend = "file"
    settings.render_mode = "image"
    db_session.commit()

    table, food, drink, *_ = _seed_shop(db_session, myanmar_name=True)

    ticket_text = build_batch_ticket_text(
        route="food",
        items=[
            {
                "item_name": food.name,
                "quantity": 1,
                "selected_modifiers": [],
                "note": "",
            }
        ],
        table_number="1",
        order_id=1,
        created_at="2026-12-01 12:00",
        order_type="dine_in",
        waiter_name="mgmg",
    )
    assert ticket_text
    assert "မုန့်ဟင်းခါး" in ticket_text or food.name in ticket_text
    img = render_ticket_image(ticket_text, paper_width_px=576)
    assert img is not None
    assert img.size[0] > 0 and img.size[1] > 0

    receipt = build_receipt_text(
        order_id=1,
        served_by="mgmg",
        cashier_name="koko",
        location_label="1",
        items=[
            {
                "name": food.name,
                "quantity": 1,
                "unit_price": 2000.0,
                "subtotal": 2000.0,
                "selected_modifiers": [],
            }
        ],
        subtotal=2000.0,
        discount_amount=0.0,
        tax_amount=0.0,
        grand_total=2000.0,
        payment_method="cash",
        amount_tendered=2000.0,
        change_amount=0.0,
    )
    assert receipt and len(receipt) > 40

    sub = _submit(
        client,
        auth_headers("waiter"),
        table_id=table.id,
        items=[
            {"menu_item_id": food.id, "quantity": 1, "selected_modifiers": []},
            {"menu_item_id": drink.id, "quantity": 1, "selected_modifiers": []},
        ],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]

    import time

    for _ in range(40):
        db_session.expire_all()
        jobs = db_session.query(PrintJob).filter(PrintJob.order_id == oid).all()
        if jobs and all(j.print_status in ("printed", "failed") for j in jobs):
            break
        time.sleep(0.05)

    jobs = db_session.query(PrintJob).filter(PrintJob.order_id == oid).all()
    assert jobs
    assert any(j.kind == "kitchen" for j in jobs)
    assert any(j.route in ("food", "drinks", "bar") for j in jobs)

    pay = _checkout(
        client,
        auth_headers("cashier"),
        oid,
        payment_method="cash",
        amount_tendered=10000.0,
        issue_receipt=True,
    )
    assert pay.status_code == 200, pay.text
    db_session.expire_all()
    receipts = [
        j
        for j in db_session.query(PrintJob).filter(PrintJob.order_id == oid).all()
        if j.kind == "receipt"
    ]
    assert receipts
    assert receipts[0].print_status in ("printed", "failed")
