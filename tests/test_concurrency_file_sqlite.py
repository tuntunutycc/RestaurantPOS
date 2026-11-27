"""Hardware-free concurrency + integrity tests on a *file* SQLite database.

Uses WAL + busy_timeout and a per-request Session (NullPool) so SQLite locking
matches multi-station Wi-Fi usage better than the shared in-memory StaticPool
used by the default TestClient fixture.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed

import pytest
from fastapi import FastAPI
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
from websocket_manager import ConnectionManager


@pytest.fixture()
def file_client(tmp_path):
    db_path = tmp_path / "concurrency.db"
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

    # Seed roles (unique PINs for concurrent cashier logins)
    db = SessionLocal()
    try:
        users = [
            User(username="root", role="root", password_hash=hash_password("root123")),
            User(username="admin", role="admin", password_hash=hash_password("admin123")),
            User(username="account1", role="account", password_hash="x", pin_code="3355"),
            User(username="waiter1", role="waiter", password_hash="x", pin_code="1111"),
            User(username="waiter2", role="waiter", password_hash="x", pin_code="1112"),
            User(username="cashier1", role="cashier", password_hash="x", pin_code="2222"),
            User(username="cashier2", role="cashier", password_hash="x", pin_code="2223"),
        ]
        db.add_all(users)
        zone = Zone(name="Conc-Z")
        db.add(zone)
        db.flush()
        tables = [
            Table(name=str(i), zone_id=zone.id, status="available") for i in range(1, 6)
        ]
        db.add_all(tables)
        cat = Category(name="Conc-C", printer_route="food")
        db.add(cat)
        db.flush()
        items = [
            MenuItem(
                name="Conc Dish",
                price=1000.0,
                category_id=cat.id,
                is_available=True,
                modifiers_config=[],
            ),
            MenuItem(
                name="Conc Stock",
                price=500.0,
                category_id=cat.id,
                is_available=True,
                track_stock=True,
                stock_qty=1,
                modifiers_config=[],
            ),
            MenuItem(
                name="Conc SoldOut",
                price=800.0,
                category_id=cat.id,
                is_available=False,
                modifiers_config=[],
            ),
        ]
        db.add_all(items)
        db.commit()
        # Pre-seed printer settings so concurrent submits do not race on id=1 insert.
        from services.printing.settings import seed_kitchen_printer_settings

        seed_kitchen_printer_settings(db)
        meta = {
            "tables": [t.id for t in tables],
            "dish_id": items[0].id,
            "stock_id": items[1].id,
            "soldout_id": items[2].id,
            "cashier1_id": users[5].id,
            "waiter1_id": users[3].id,
        }
    finally:
        db.close()

    client = TestClient(app)
    client.meta = meta  # type: ignore[attr-defined]
    client.SessionLocal = SessionLocal  # type: ignore[attr-defined]
    yield client
    app.dependency_overrides.clear()
    engine.dispose()


def _pin(client: TestClient, pin: str, device: str) -> dict[str, str]:
    res = client.post(
        "/api/auth/login-pin",
        json={"pin_code": pin, "device_id": device},
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _password(client: TestClient, username: str, password: str, device: str) -> dict[str, str]:
    res = client.post(
        "/api/auth/login",
        json={"username": username, "password": password, "device_id": device},
    )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_sold_out_main_item_rejected_on_submit(file_client):
    w = _pin(file_client, "1111", "w-sold")
    meta = file_client.meta
    res = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": None,
            "order_type": "takeaway",
            "items": [
                {
                    "menu_item_id": meta["soldout_id"],
                    "quantity": 1,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    assert res.status_code == 400, res.text
    assert "sold out" in res.text.lower()


def test_multi_waiter_different_tables_concurrent(file_client):
    meta = file_client.meta
    w1 = _pin(file_client, "1111", "w1-a")
    w2 = _pin(file_client, "1112", "w2-a")

    def _submit(headers, table_id):
        return file_client.post(
            "/api/orders/submit",
            headers=headers,
            json={
                "table_id": table_id,
                "order_type": "dine_in",
                "items": [
                    {
                        "menu_item_id": meta["dish_id"],
                        "quantity": 1,
                        "selected_modifiers": [],
                    }
                ],
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(_submit, w1, meta["tables"][0]),
            pool.submit(_submit, w2, meta["tables"][1]),
        ]
        results = [f.result() for f in as_completed(futs)]

    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    ids = {r.json()["id"] for r in results}
    assert len(ids) == 2


def test_two_waiters_same_table_totals_consistent(file_client):
    meta = file_client.meta
    table_id = meta["tables"][2]
    w1 = _pin(file_client, "1111", "w1-same")
    w2 = _pin(file_client, "1112", "w2-same")

    def _submit(headers):
        return file_client.post(
            "/api/orders/submit",
            headers=headers,
            json={
                "table_id": table_id,
                "order_type": "dine_in",
                "items": [
                    {
                        "menu_item_id": meta["dish_id"],
                        "quantity": 1,
                        "selected_modifiers": [],
                    }
                ],
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_submit, [w1, w2]))

    assert all(r.status_code == 200 for r in results), [r.text for r in results]
    order_ids = {r.json()["id"] for r in results}
    assert len(order_ids) == 1
    order_id = next(iter(order_ids))
    details = file_client.get(
        f"/api/orders/{order_id}/details",
        headers=_pin(file_client, "2222", "c-same"),
    )
    assert details.status_code == 200, details.text
    body = details.json()
    assert len(body["items"]) == 2
    assert float(body["total_amount"]) == 2000.0


def test_double_checkout_race_only_one_paid(file_client):
    meta = file_client.meta
    w = _pin(file_client, "1111", "w-dpay")
    submit = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": meta["tables"][3],
            "order_type": "dine_in",
            "items": [
                {
                    "menu_item_id": meta["dish_id"],
                    "quantity": 1,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    assert submit.status_code == 200, submit.text
    order_id = submit.json()["id"]
    tot = float(submit.json()["total_amount"])

    # Two cashiers on different devices (single-device policy per PIN user)
    c1 = _pin(file_client, "2222", "c1-dpay")
    c2 = _pin(file_client, "2223", "c2-dpay")

    def _pay(headers):
        return file_client.put(
            f"/api/orders/{order_id}/checkout",
            headers=headers,
            json={
                "payment_method": "cash",
                "amount_tendered": tot * 2,
                "issue_receipt": False,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [f.result() for f in as_completed([pool.submit(_pay, c1), pool.submit(_pay, c2)])]

    codes = sorted(r.status_code for r in results)
    assert codes.count(200) == 1, [r.text for r in results]
    assert any(r.status_code == 400 for r in results)
    assert any("already paid" in r.text.lower() for r in results if r.status_code == 400)

    db = file_client.SessionLocal()
    try:
        order = db.query(Order).filter(Order.id == order_id).one()
        assert order.status == "paid"
        assert order.checked_out_by_id in (meta["cashier1_id"],) or order.checked_out_by_id is not None
        paid_count = db.query(Order).filter(Order.id == order_id, Order.status == "paid").count()
        assert paid_count == 1
    finally:
        db.close()


def test_concurrent_stock_last_unit_one_wins(file_client):
    meta = file_client.meta
    w = _pin(file_client, "1111", "w-stock")
    # Two separate takeaway orders each wanting qty 1 of stock_qty=1
    order_ids = []
    for i in range(2):
        res = file_client.post(
            "/api/orders/submit",
            headers=w,
            json={
                "table_id": None,
                "order_type": "takeaway",
                "items": [
                    {
                        "menu_item_id": meta["stock_id"],
                        "quantity": 1,
                        "selected_modifiers": [],
                    }
                ],
            },
        )
        assert res.status_code == 200, res.text
        order_ids.append(res.json()["id"])

    c1 = _pin(file_client, "2222", "c1-stock")
    c2 = _pin(file_client, "2223", "c2-stock")

    def _pay(order_id, headers):
        return file_client.put(
            f"/api/orders/{order_id}/checkout",
            headers=headers,
            json={
                "payment_method": "cash",
                "amount_tendered": 99999,
                "issue_receipt": False,
            },
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(_pay, order_ids[0], c1),
            pool.submit(_pay, order_ids[1], c2),
        ]
        results = [f.result() for f in as_completed(futs)]

    ok = [r for r in results if r.status_code == 200]
    bad = [r for r in results if r.status_code != 200]
    assert len(ok) == 1, [r.text for r in results]
    assert len(bad) == 1
    assert bad[0].status_code == 400
    assert "stock" in bad[0].text.lower()

    db = file_client.SessionLocal()
    try:
        item = db.query(MenuItem).filter(MenuItem.id == meta["stock_id"]).one()
        assert int(item.stock_qty) == 0
        assert item.is_available is False
    finally:
        db.close()


def test_burst_reads_writes_no_database_locked(file_client):
    meta = file_client.meta
    w = _pin(file_client, "1111", "w-burst")
    c = _pin(file_client, "2222", "c-burst")
    errors: list[str] = []

    def work(i: int):
        try:
            if i % 3 == 0:
                r = file_client.get("/api/tables/status", headers=w)
            elif i % 3 == 1:
                r = file_client.post(
                    "/api/orders/submit",
                    headers=w,
                    json={
                        "table_id": None,
                        "order_type": "takeaway",
                        "items": [
                            {
                                "menu_item_id": meta["dish_id"],
                                "quantity": 1,
                                "selected_modifiers": [],
                            }
                        ],
                    },
                )
                if r.status_code == 200:
                    oid = r.json()["id"]
                    file_client.put(
                        f"/api/orders/{oid}/checkout",
                        headers=c,
                        json={
                            "payment_method": "cash",
                            "amount_tendered": 99999,
                            "issue_receipt": False,
                        },
                    )
            else:
                r = file_client.get(
                    "/api/reports/summary/today",
                    headers=_password(file_client, "admin", "admin123", f"adm-{i}"),
                )
            if "database is locked" in (r.text or "").lower():
                errors.append(r.text)
        except Exception as exc:  # noqa: BLE001 — surface lock errors
            if "database is locked" in str(exc).lower():
                errors.append(str(exc))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(work, range(24)))

    assert not errors, errors


def test_waiter_forbidden_checkout_and_admin_reports(file_client):
    meta = file_client.meta
    w = _pin(file_client, "1111", "w-rbac")
    submit = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": meta["tables"][4],
            "order_type": "dine_in",
            "items": [
                {
                    "menu_item_id": meta["dish_id"],
                    "quantity": 1,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    assert submit.status_code == 200, submit.text
    oid = submit.json()["id"]
    pay = file_client.put(
        f"/api/orders/{oid}/checkout",
        headers=w,
        json={"payment_method": "cash", "amount_tendered": 99999, "issue_receipt": False},
    )
    assert pay.status_code == 403, pay.text
    rep = file_client.get(
        "/api/reports/sales/by-cashier?start_date=2026-01-01&end_date=2026-12-31",
        headers=w,
    )
    assert rep.status_code == 403, rep.text


def test_invalid_inputs_and_paid_state_transitions(file_client):
    meta = file_client.meta
    w = _pin(file_client, "1111", "w-neg")
    c = _pin(file_client, "2222", "c-neg")

    empty = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={"table_id": None, "order_type": "takeaway", "items": []},
    )
    assert empty.status_code == 400, empty.text

    bad_qty = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": None,
            "order_type": "takeaway",
            "items": [
                {
                    "menu_item_id": meta["dish_id"],
                    "quantity": 0,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    assert bad_qty.status_code in (400, 422), bad_qty.text

    missing = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": None,
            "order_type": "takeaway",
            "items": [
                {
                    "menu_item_id": 999999,
                    "quantity": 1,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    assert missing.status_code == 404, missing.text

    submit = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": None,
            "order_type": "takeaway",
            "items": [
                {
                    "menu_item_id": meta["dish_id"],
                    "quantity": 1,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    oid = submit.json()["id"]
    tot = float(submit.json()["total_amount"])
    pay = file_client.put(
        f"/api/orders/{oid}/checkout",
        headers=c,
        json={"payment_method": "cash", "amount_tendered": tot, "issue_receipt": False},
    )
    assert pay.status_code == 200, pay.text

    add_paid = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": None,
            "order_type": "takeaway",
            "order_id": oid,
            "items": [
                {
                    "menu_item_id": meta["dish_id"],
                    "quantity": 1,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    assert add_paid.status_code in (400, 404), add_paid.text

    cancel_paid = file_client.post(
        f"/api/orders/{oid}/cancel",
        headers=c,
    )
    assert cancel_paid.status_code == 400, cancel_paid.text


def test_checkout_attribution_checked_out_by(file_client):
    meta = file_client.meta
    w = _pin(file_client, "1111", "w-attr")
    c = _pin(file_client, "2222", "c-attr")
    submit = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": None,
            "order_type": "takeaway",
            "items": [
                {
                    "menu_item_id": meta["dish_id"],
                    "quantity": 1,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    oid = submit.json()["id"]
    pay = file_client.put(
        f"/api/orders/{oid}/checkout",
        headers=c,
        json={"payment_method": "cash", "amount_tendered": 99999, "issue_receipt": False},
    )
    assert pay.status_code == 200, pay.text
    db = file_client.SessionLocal()
    try:
        order = db.query(Order).filter(Order.id == oid).one()
        assert order.checked_out_by_id == meta["cashier1_id"]
        line = db.query(OrderItem).filter(OrderItem.order_id == oid).one()
        assert line.created_by_id == meta["waiter1_id"]
    finally:
        db.close()


def test_printer_lan_failure_still_pays(file_client, monkeypatch):
    from models import Printer
    from services.printing.settings import seed_default_printers

    db = file_client.SessionLocal()
    try:
        seed_default_printers(db, force=True)
        cashier = (
            db.query(Printer)
            .filter(Printer.role == "cashier")
            .order_by(Printer.id.asc())
            .first()
        )
        assert cashier is not None
        cashier.host = "127.0.0.1"
        cashier.port = 9100
        db.commit()
    finally:
        db.close()

    admin = _password(file_client, "admin", "admin123", "adm-print")
    put = file_client.put(
        "/api/admin/kitchen-printers",
        headers=admin,
        json={
            "backend": "escpos_network",
            "render_mode": "text",
            "paper_width_px": 576,
            "routes": [],
        },
    )
    assert put.status_code == 200, put.text

    def _boom(*_a, **_k):
        raise ConnectionError("Connection refused")

    monkeypatch.setattr("services.printing.service.send_network_ticket", _boom)
    monkeypatch.setattr("services.printing.service.print_image_to_network", _boom)

    meta = file_client.meta
    w = _pin(file_client, "1111", "w-print")
    c = _pin(file_client, "2222", "c-print")
    submit = file_client.post(
        "/api/orders/submit",
        headers=w,
        json={
            "table_id": None,
            "order_type": "takeaway",
            "items": [
                {
                    "menu_item_id": meta["dish_id"],
                    "quantity": 1,
                    "selected_modifiers": [],
                }
            ],
        },
    )
    oid = submit.json()["id"]
    pay = file_client.put(
        f"/api/orders/{oid}/checkout",
        headers=c,
        json={
            "payment_method": "cash",
            "amount_tendered": 99999,
            "issue_receipt": True,
        },
    )
    assert pay.status_code == 200, pay.text
    assert pay.json()["status"] == "paid"
    jobs = file_client.get(
        f"/api/orders/{oid}/print-jobs",
        headers=c,
    )
    assert jobs.status_code == 200, jobs.text
    receipt = [j for j in jobs.json() if j.get("kind") == "receipt"]
    assert receipt and receipt[0]["print_status"] == "failed"
