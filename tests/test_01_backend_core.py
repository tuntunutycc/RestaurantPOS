"""Phase 1 — backend core QA suite (auth/RBAC, order lifecycle, money, stock).

Isolation rules (non-negotiable):
- Every test gets its **own fresh SQLite file** under pytest's ``tmp_path``; no
  repo ``*.db`` file is ever opened (the module-level ``database.engine`` is
  already pointed at a throw-away file by ``tests/conftest.py``, and the print
  workers are re-pointed at the per-test database below).
- All printer I/O is mocked: ``win32print`` and ``socket.create_connection``
  (LAN / port 9100) are replaced by recorders, so nothing can hang or fail
  because hardware is unplugged. The default backend is the file backend,
  writing into ``tmp_path`` only.

Everything is driven through the real FastAPI routers (same wiring as
``main.py``), exactly the way the browser clients call them.
"""

from __future__ import annotations

import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from auth import hash_password
from database import Base, get_db
from models import MenuItem, Order, OrderItem, Table, User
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
from services.printing import print_jobs
from services.printing.backends import escpos_network, escpos_windows
from services.printing.config import PrinterConfig, PrinterEndpoint
from websocket_manager import ConnectionManager

PINS = {"waiter": "1111", "cashier": "2222"}
ADMIN_PASSWORD = "admin-pass-123"
ADMIN_PIN_TRAP = "9999"  # an admin row that (wrongly) also has a PIN: must still be refused


# ------------------------------------------------------------------- DB isolation guard

_REPO = Path(__file__).resolve().parents[1]


def _repo_db_snapshot() -> dict[str, tuple[int, int]]:
    return {
        str(p): (p.stat().st_mtime_ns, p.stat().st_size)
        # Only the database files themselves: a developer's live `uvicorn --reload`
        # (holding pos.db open) legitimately touches the -wal/-shm side files.
        for pattern in ("*.db", "*.sqlite", "*.sqlite3")
        for p in _REPO.glob(pattern)
    }


@pytest.fixture(scope="module", autouse=True)
def repo_databases_are_never_touched():
    """Hard guarantee for the whole module: no .db file in the repo root changes."""
    import database

    assert Path(database.engine.url.database).resolve().parent != _REPO
    before = _repo_db_snapshot()
    yield
    assert _repo_db_snapshot() == before, "a repo database file was modified by the suite"


# --------------------------------------------------------------------------- mocks


@pytest.fixture(autouse=True)
def hardware(monkeypatch, tmp_path):
    """Mock every physical printer path; default to the safe file backend."""
    out_dir = tmp_path / "print-out"
    out_dir.mkdir()
    monkeypatch.setenv("PRINTER_BACKEND", "file")
    monkeypatch.setenv("PRINTER_RENDER_MODE", "text")
    monkeypatch.setenv("KITCHEN_PRINT_OUTPUT_DIR", str(out_dir))
    for route in ("FOOD", "DRINKS", "CASHIER", "BAR"):
        monkeypatch.delenv(f"PRINTER_{route}_HOST", raising=False)

    hw = SimpleNamespace(win32=MagicMock(name="win32print"), lan=[], sent=[], out_dir=out_dir)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def sendall(self, payload):
            hw.sent.append(payload)

    def _fake_create_connection(address, timeout=None, *a, **k):
        hw.lan.append(address)
        return _Conn()

    hw.win32.WritePrinter.side_effect = lambda handle, payload: len(payload)
    monkeypatch.setattr(escpos_windows, "win32print", hw.win32, raising=False)
    monkeypatch.setattr(escpos_network.socket, "create_connection", _fake_create_connection)
    return hw


# ----------------------------------------------------------------------- environment


class Env:
    """A fresh app + fresh SQLite file + helpers (one per test)."""

    def __init__(self, client: TestClient, session_factory, db_path):
        self.client = client
        self.Session = session_factory
        self.db_path = db_path
        self._tokens: dict[str, dict[str, str]] = {}
        self._admin_h = None

    # -- auth helpers --
    def headers(self, role: str) -> dict[str, str]:
        if role in self._tokens:
            return self._tokens[role]
        if role == "admin":
            res = self.client.post(
                "/api/auth/login",
                json={"username": "admin", "password": ADMIN_PASSWORD, "device_id": "qa-admin"},
            )
        else:
            res = self.client.post(
                "/api/auth/login-pin",
                json={"pin_code": PINS[role], "device_id": f"qa-{role}"},
            )
        assert res.status_code == 200, res.text
        self._tokens[role] = {"Authorization": f"Bearer {res.json()['access_token']}"}
        return self._tokens[role]

    def db(self):
        return self.Session()

    # -- seeding through the real API --
    def table(self, name: str | None = None) -> int:
        zone = self.client.post(
            "/api/zones", headers=self.headers("admin"), json={"name": f"Z-{uuid.uuid4().hex[:6]}"}
        )
        assert zone.status_code == 200, zone.text
        res = self.client.post(
            "/api/tables",
            headers=self.headers("admin"),
            json={"name": name or f"T-{uuid.uuid4().hex[:6]}", "zone_id": zone.json()["id"]},
        )
        assert res.status_code == 200, res.text
        return res.json()["id"]

    def category(self) -> int:
        res = self.client.post(
            "/api/categories/",
            headers=self.headers("admin"),
            json={"name": f"C-{uuid.uuid4().hex[:6]}", "printer_route": "food"},
        )
        assert res.status_code == 200, res.text
        return res.json()["id"]

    def dish(self, name: str = "Fried Rice", price: float = 3500.0, **extra) -> dict:
        body = {"name": name, "price": price, "category_id": self.category(), **extra}
        res = self.client.post("/api/menu-items/", headers=self.headers("admin"), json=body)
        assert res.status_code == 200, res.text
        return res.json()

    # -- order helpers --
    def submit(self, role="waiter", **body):
        return self.client.post("/api/orders/submit", headers=self.headers(role), json=body)

    def order(self, dish_id: int, qty: int = 1, *, table_id=None, role="waiter", mods=None,
              order_type="dine_in", **extra) -> int:
        if order_type == "dine_in" and table_id is None:
            table_id = self.table()
        res = self.submit(
            role,
            table_id=table_id,
            order_type=order_type,
            items=[{"menu_item_id": dish_id, "quantity": qty, "selected_modifiers": mods or []}],
            **extra,
        )
        assert res.status_code == 200, res.text
        return res.json()["id"]

    def checkout(self, order_id: int, role="cashier", **body):
        body.setdefault("issue_receipt", False)
        return self.client.put(
            f"/api/orders/{order_id}/checkout", headers=self.headers(role), json=body
        )

    def pay_cash(self, order_id: int, tendered: float, **body):
        return self.checkout(order_id, payment_method="cash", amount_tendered=tendered, **body)

    def details(self, order_id: int, role="admin") -> dict:
        res = self.client.get(f"/api/orders/{order_id}/details", headers=self.headers(role))
        assert res.status_code == 200, res.text
        return res.json()

    def stock(self, item_id: int) -> tuple[int, bool]:
        with self.db() as db:
            row = db.query(MenuItem).filter(MenuItem.id == item_id).one()
            return int(row.stock_qty), bool(row.is_available)

    def order_row(self, order_id: int) -> dict:
        with self.db() as db:
            o = db.query(Order).filter(Order.id == order_id).one()
            return {
                "status": o.status,
                "total": float(o.total_amount),
                "voucher": o.voucher_no,
                "method": o.payment_method,
                "lines": sorted(
                    (oi.id, oi.menu_item_name_at_sale, float(oi.subtotal), oi.item_status)
                    for oi in db.query(OrderItem).filter(OrderItem.order_id == order_id)
                ),
            }


def _build_app(session_factory) -> FastAPI:
    app = FastAPI()
    validation_errors.install(app)
    app.state.ws_manager = ConnectionManager()
    for module in (
        setup_router, root_users_router, auth_router, menu_router, orders_router,
        reports_router, analytics_router, tables_router, users_router,
        kitchen_printers_router, receipt_settings_router, menu_backup_router,
        printers_router, predefined_instructions_router,
    ):
        app.include_router(module.router)

    def _get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    return app


@pytest.fixture()
def env(tmp_path):
    db_path = tmp_path / "phase1.db"
    assert db_path.parent == tmp_path  # never anywhere else
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False, "timeout": 30.0}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    with Session() as db:
        db.add_all(
            [
                User(username="admin", role="admin", password_hash=hash_password(ADMIN_PASSWORD),
                     pin_code=ADMIN_PIN_TRAP),
                User(username="waiter1", role="waiter", password_hash=hash_password("x"),
                     pin_code=PINS["waiter"]),
                User(username="cashier1", role="cashier", password_hash=hash_password("x"),
                     pin_code=PINS["cashier"]),
                User(username="account1", role="account", password_hash=hash_password("x"),
                     pin_code="3355"),
            ]
        )
        db.commit()

    # Print workers open their own sessions: point them at THIS test's database.
    print_jobs.configure(session_factory=Session)
    client = TestClient(_build_app(Session))
    try:
        yield Env(client, Session, db_path)
    finally:
        print_jobs.configure()
        client.close()
        engine.dispose()
        for suffix in ("", "-wal", "-shm"):
            p = db_path.with_name(db_path.name + suffix)
            if p.exists():
                p.unlink()


# ========================================================================== 1. AUTH


class TestAuth:
    def test_waiter_and_cashier_pin_login_and_me(self, env):
        for role, pin in PINS.items():
            res = env.client.post(
                "/api/auth/login-pin", json={"pin_code": pin, "device_id": f"d-{role}"}
            )
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["user"]["role"] == role and body["access_token"]
            me = env.client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"}
            )
            assert me.status_code == 200 and me.json()["role"] == role

    def test_admin_logs_in_with_password_and_pin_is_refused(self, env):
        ok = env.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": ADMIN_PASSWORD, "device_id": "d"},
        )
        assert ok.status_code == 200 and ok.json()["user"]["role"] == "admin"
        # Admin never uses the 4-digit PIN, even if a PIN is stored on the row.
        pin = env.client.post(
            "/api/auth/login-pin", json={"pin_code": ADMIN_PIN_TRAP, "device_id": "d"}
        )
        assert pin.status_code == 403
        bad = env.client.post(
            "/api/auth/login", json={"username": "admin", "password": "nope", "device_id": "d"}
        )
        assert bad.status_code == 401

    @pytest.mark.parametrize("pin", ["0000", "1112", "2223", "9998"])
    def test_wrong_pin_is_401(self, env, pin):
        res = env.client.post("/api/auth/login-pin", json={"pin_code": pin, "device_id": "d"})
        assert res.status_code == 401
        assert "access_token" not in res.json()

    @pytest.mark.parametrize("pin", ["", "12", "12345", "abcd", "12 4", "１２３４", "-123"])
    def test_malformed_pin_is_rejected_cleanly(self, env, pin):
        res = env.client.post("/api/auth/login-pin", json={"pin_code": pin, "device_id": "d"})
        assert res.status_code in (401, 422), res.text
        assert res.status_code < 500

    def test_new_login_revokes_old_session_and_deleted_user_is_cut_off(self, env):
        first = env.client.post(
            "/api/auth/login-pin", json={"pin_code": PINS["waiter"], "device_id": "phone-1"}
        ).json()["access_token"]
        old = {"Authorization": f"Bearer {first}"}
        assert env.client.get("/api/auth/me", headers=old).status_code == 200
        env.client.post(
            "/api/auth/login-pin", json={"pin_code": PINS["waiter"], "device_id": "phone-2"}
        )
        # Session-revocation is this system's "logout": the old token is dead.
        assert env.client.get("/api/auth/me", headers=old).status_code == 401
        assert env.client.get("/api/orders/", headers=old).status_code == 401

    def test_missing_and_garbage_tokens_are_401(self, env):
        assert env.client.get("/api/auth/me").status_code == 401
        for token in ("garbage", "a.b.c", ""):
            res = env.client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
            assert res.status_code == 401


# =========================================================================== RBAC


def _report_urls():
    """Store-level reports: a waiter must get 403 on every one of them."""
    today = date.today().isoformat()
    q = f"date={today}&start_date={today}&end_date={today}&year={date.today().year}&period=daily"
    return [
        f"/api/reports/sales?{q}",
        "/api/reports/summary/today",
        f"/api/reports/top-items?{q}",
        f"/api/reports/item-sales?{q}",
        f"/api/reports/item-sales/trend?{q}",
        f"/api/reports/hourly-trend?{q}",
        f"/api/reports/daily-sales?{q}",
        f"/api/reports/monthly-sales?{q}",
        f"/api/reports/category-sales?{q}",
        f"/api/reports/cancellations?{q}",
        f"/api/reports/sales/by-cashier?{q}",
    ]


class TestWaiterIsBlocked:
    def test_waiter_cannot_settle(self, env):
        dish = env.dish()
        oid = env.order(dish["id"])
        tid = env.table()
        body = {"payment_method": "cash", "amount_tendered": 99999, "issue_receipt": False}
        for method in (env.client.put, env.client.post):
            assert method(
                f"/api/orders/{oid}/checkout", headers=env.headers("waiter"), json=body
            ).status_code == 403
            assert method(
                f"/api/orders/checkout-by-table/{tid}", headers=env.headers("waiter"), json=body
            ).status_code == 403
        assert env.order_row(oid)["status"] == "open"  # nothing was settled

    def test_waiter_cannot_void_or_cancel(self, env):
        dish = env.dish()
        oid = env.order(dish["id"])
        line = env.details(oid)["items"][0]["id"]
        h = env.headers("waiter")
        assert env.client.post(f"/api/orders/{oid}/cancel", headers=h).status_code == 403
        assert env.client.put(
            f"/api/orders/{oid}/items/{line}/status", headers=h, json={"status": "cancelled"}
        ).status_code == 403
        assert env.client.put(
            f"/api/orders/{oid}/status", headers=h, json={"status": "cancelled"}
        ).status_code == 403
        assert env.order_row(oid)["status"] == "open"
        assert env.order_row(oid)["lines"][0][3] != "cancelled"

    def test_waiter_cannot_mark_orders_paid_or_completed_around_checkout(self, env):
        """PUT /status must not be a back door to settlement."""
        oid = env.order(env.dish()["id"])
        for status in ("paid", "completed"):
            res = env.client.put(
                f"/api/orders/{oid}/status", headers=env.headers("waiter"), json={"status": status}
            )
            assert res.status_code in (400, 403), (status, res.text)
        assert env.order_row(oid)["status"] == "open"
        assert env.order_row(oid)["voucher"] is None

    def test_waiter_cannot_edit_menu_or_categories_or_floor(self, env):
        dish = env.dish()
        h = env.headers("waiter")
        calls = [
            env.client.post("/api/menu-items/", headers=h,
                            json={"name": "X", "price": 1, "category_id": 1}),
            env.client.put(f"/api/menu-items/{dish['id']}", headers=h, json={"price": 1}),
            env.client.delete(f"/api/menu-items/{dish['id']}", headers=h),
            env.client.put(f"/api/menu-items/{dish['id']}/toggle-promoted", headers=h),
            env.client.put(f"/api/menu-items/{dish['id']}/toggle-availability", headers=h),
            env.client.patch(f"/api/menu-items/{dish['id']}/availability", headers=h,
                             json={"is_available": False}),
            env.client.patch(f"/api/menu-items/{dish['id']}/stock", headers=h,
                             json={"stock_qty": 5}),
            env.client.post("/api/categories/", headers=h, json={"name": "Nope"}),
            env.client.post("/api/zones", headers=h, json={"name": "Nope"}),
            env.client.post("/api/tables", headers=h, json={"name": "N", "zone_id": 1}),
        ]
        assert [c.status_code for c in calls] == [403] * len(calls)
        live = env.client.get("/api/menu-items/", headers=h).json()
        assert [m["price"] for m in live if m["id"] == dish["id"]] == [3500.0]

    @pytest.mark.parametrize("url", _report_urls())
    def test_waiter_cannot_read_reports(self, env, url):
        res = env.client.get(url, headers=env.headers("waiter"))
        assert res.status_code == 403, f"{url}: {res.status_code} {res.text[:120]}"

    def test_waiter_staff_reports_are_self_only(self, env):
        """by-order-staff / promoted-by-waiter are waiter-visible by design (FR-P2) but
        must never show another employee's numbers."""
        promo = env.dish("Promo", 1000.0, is_promoted=True)
        env.pay_cash(env.order(promo["id"], 1, role="cashier"), 1000)  # someone else's sale
        env.pay_cash(env.order(promo["id"], 2, role="waiter"), 2000)
        me = env.client.get("/api/auth/me", headers=env.headers("waiter")).json()["id"]
        today = _myanmar_today()
        for path in ("/api/reports/sales/by-order-staff", "/api/reports/sales/promoted-by-waiter"):
            res = env.client.get(
                path, headers=env.headers("waiter"),
                params={"start_date": today, "end_date": today},
            )
            assert res.status_code == 200, (path, res.text)
            rows = res.json()
            assert rows and {r["user_id"] for r in rows} == {me}, (path, rows)
            admin_rows = env.client.get(
                path, headers=env.headers("admin"),
                params={"start_date": today, "end_date": today},
            ).json()
            assert len({r["user_id"] for r in admin_rows}) == 2, path

    def test_anonymous_gets_401_on_protected_routes(self, env):
        for method, url in (
            ("get", "/api/orders/"),
            ("post", "/api/orders/submit"),
            ("put", "/api/orders/1/checkout"),
            ("get", "/api/reports/summary/today"),
            ("post", "/api/menu-items/"),
        ):
            assert getattr(env.client, method)(url).status_code == 401, url

    def test_cashier_without_cancel_permission_cannot_void(self, env):
        oid = env.order(env.dish()["id"])
        with env.db() as db:
            db.query(User).filter(User.username == "cashier1").one().can_cancel_orders = False
            db.commit()
        assert env.client.post(
            f"/api/orders/{oid}/cancel", headers=env.headers("cashier")
        ).status_code == 403
        assert env.order_row(oid)["status"] == "open"
        assert env.client.post(
            f"/api/orders/{oid}/cancel", headers=env.headers("admin")
        ).status_code == 200


# ================================================================ 2. ORDER LIFECYCLE


class TestOrderLifecycle:
    def test_dine_in_with_modifiers_and_snapshot_fields(self, env):
        dish = env.dish(
            "Mohinga", 3000.0,
            modifiers_config=[{"group": "Extra", "is_required": False,
                               "options": [{"name": "Egg", "price": 500.0}]}],
        )
        tid = env.table("A1")
        res = env.submit(
            table_id=tid, order_type="dine_in",
            items=[{"menu_item_id": dish["id"], "quantity": 2,
                    "selected_modifiers": [{"name": "Egg", "price": 500.0, "group": "Extra",
                                            "quantity": 2}],
                    "note": "no chili"}],
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["is_new_order"] is True
        assert body["total_amount"] == (3000.0 + 2 * 500.0) * 2 == 8000.0
        d = env.details(body["id"])
        assert d["order_type"] == "dine_in" and d["status"] == "open"
        line = d["items"][0]
        assert line["quantity"] == 2 and line["subtotal"] == 8000.0
        assert line["menu_item_name"] == "Mohinga"
        assert [m["name"] for m in line["selected_modifiers"]] == ["Egg"]
        assert line["selected_modifiers"][0]["quantity"] == 2
        with env.db() as db:
            assert db.query(Table).filter(Table.id == tid).one().status in ("occupied", "dining")

    def test_takeaway_order_and_append_extra_items(self, env):
        a, b = env.dish("Samosa", 800.0), env.dish("Tea", 500.0)
        first = env.submit(
            order_type="takeaway", customer_name="U Ba",
            items=[{"menu_item_id": a["id"], "quantity": 2, "is_takeaway": True,
                    "selected_modifiers": []}],
        )
        assert first.status_code == 200, first.text
        oid = first.json()["id"]
        assert first.json()["total_amount"] == 1600.0
        more = env.submit(
            order_type="takeaway", order_id=oid,
            items=[{"menu_item_id": b["id"], "quantity": 3, "is_takeaway": True,
                    "selected_modifiers": []}],
        )
        assert more.status_code == 200, more.text
        assert more.json()["id"] == oid and more.json()["is_new_order"] is False
        assert more.json()["total_amount"] == 1600.0 + 1500.0
        d = env.details(oid)
        assert len(d["items"]) == 2 and d["customer_name"] == "U Ba"
        assert all(i["is_takeaway"] for i in d["items"])

    def test_append_to_unknown_or_dine_in_order_is_rejected_cleanly(self, env):
        dish = env.dish()
        line = [{"menu_item_id": dish["id"], "quantity": 1, "selected_modifiers": []}]
        unknown = env.submit(order_type="takeaway", order_id=987654, items=line)
        assert unknown.status_code == 404
        dine = env.submit(order_type="dine_in", order_id=1, table_id=env.table(), items=line)
        assert dine.status_code == 400
        for bad in (
            env.submit(order_type="dine_in", items=line),  # no table
            env.submit(order_type="dine_in", table_id=424242, items=line),
            env.submit(order_type="takeaway", items=[]),
        ):
            assert bad.status_code in (400, 404, 422)

    def test_same_table_many_orders_settle_together_under_one_voucher(self, env):
        """Table 'merge': several open Order IDs on one table are paid as one bill."""
        d1, d2 = env.dish("Noodle", 2000.0), env.dish("Juice", 1000.0)
        tid = env.table("B2")
        o1 = env.order(d1["id"], 1, table_id=tid)
        o2 = env.order(d2["id"], 3, table_id=tid)
        assert o1 != o2  # dine-in never appends: a new Order ID per submit
        active = env.client.get(f"/api/orders/active-by-table/{tid}", headers=env.headers("cashier"))
        assert active.status_code == 200
        assert {o["id"] for o in active.json()} == {o1, o2}
        res = env.client.put(
            f"/api/orders/checkout-by-table/{tid}", headers=env.headers("cashier"),
            json={"payment_method": "cash", "amount_tendered": 6000, "issue_receipt": False},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert sorted(body["order_ids"]) == sorted([o1, o2]) and body["voucher_no"]
        assert env.order_row(o1)["voucher"] == env.order_row(o2)["voucher"] == body["voucher_no"]
        assert env.order_row(o1)["status"] == env.order_row(o2)["status"] == "paid"
        assert env.order_row(o1)["total"] + env.order_row(o2)["total"] == 5000.0
        with env.db() as db:
            assert db.query(Table).filter(Table.id == tid).one().status == "available"

    def test_paid_order_keeps_original_name_and_price_after_menu_edit_and_delete(self, env):
        dish = env.dish("Fried Rice", 3500.0)
        oid = env.order(dish["id"], 2)
        paid = env.pay_cash(oid, 7000)
        assert paid.status_code == 200, paid.text

        edit = env.client.put(
            f"/api/menu-items/{dish['id']}", headers=env.headers("admin"),
            json={"name": "Pork Rice", "price": 9999.0},
        )
        assert edit.status_code == 200, edit.text
        d = env.details(oid)
        assert d["items"][0]["menu_item_name"] == "Fried Rice"
        assert d["items"][0]["subtotal"] == 7000.0 and d["total_amount"] == 7000.0
        # A new order does use the new menu (the snapshot is per line, not global).
        new_oid = env.order(dish["id"], 1)
        assert env.details(new_oid)["items"][0]["menu_item_name"] == "Pork Rice"
        assert env.details(new_oid)["total_amount"] == 9999.0
        assert env.client.post(
            f"/api/orders/{new_oid}/cancel", headers=env.headers("admin")
        ).status_code == 200

        gone = env.client.delete(f"/api/menu-items/{dish['id']}", headers=env.headers("admin"))
        assert gone.status_code == 200, gone.text
        d2 = env.details(oid)
        assert d2["items"][0]["menu_item_name"] == "Fried Rice"
        assert d2["items"][0]["subtotal"] == 7000.0
        row = env.order_row(oid)
        assert row["lines"][0][1] == "Fried Rice" and row["lines"][0][2] == 7000.0
        hist = env.client.get(
            "/api/orders/daily-history", headers=env.headers("admin"),
            params={"date": _myanmar_today()},
        )
        assert hist.status_code == 200
        mine = [o for o in hist.json()["orders"] if o["id"] == oid][0]
        assert mine["items"][0]["menu_item_name"] == "Fried Rice"
        assert mine["total_amount"] == 7000.0


def _myanmar_today() -> str:
    from services.myanmar_time import myanmar_calendar_date

    return myanmar_calendar_date().isoformat()


class TestPaidOrderLock:
    @pytest.fixture()
    def paid(self, env):
        dish = env.dish("Locked Dish", 4000.0)
        oid = env.order(dish["id"], 1, order_type="takeaway", customer_name="Lock")
        res = env.pay_cash(oid, 4000)
        assert res.status_code == 200, res.text
        line = env.details(oid)["items"][0]["id"]
        return SimpleNamespace(env=env, id=oid, dish=dish, line=line, before=env.order_row(oid))

    def _unchanged(self, paid):
        assert paid.env.order_row(paid.id) == paid.before

    def test_cannot_add_items(self, paid):
        env = paid.env
        res = env.submit(
            order_type="takeaway", order_id=paid.id,
            items=[{"menu_item_id": paid.dish["id"], "quantity": 1, "selected_modifiers": []}],
        )
        assert res.status_code in (400, 404), res.text
        self._unchanged(paid)

    def test_cannot_cancel_item_or_whole_order(self, paid):
        env = paid.env
        for role in ("admin", "cashier"):
            r1 = env.client.put(
                f"/api/orders/{paid.id}/items/{paid.line}/status", headers=env.headers(role),
                json={"status": "cancelled"},
            )
            assert r1.status_code == 400, (role, r1.text)
            r2 = env.client.post(f"/api/orders/{paid.id}/cancel", headers=env.headers(role))
            assert r2.status_code == 400, (role, r2.text)
        assert env.client.put(
            f"/api/orders/{paid.id}/items/{paid.line}/status", headers=env.headers("waiter"),
            json={"status": "cancelled"},
        ).status_code == 403
        self._unchanged(paid)

    def test_status_endpoint_cannot_void_or_reopen_a_paid_order(self, paid):
        env = paid.env
        for role in ("admin", "cashier"):
            for status in ("cancelled", "open", "pending", "dining"):
                res = env.client.put(
                    f"/api/orders/{paid.id}/status", headers=env.headers(role),
                    json={"status": status},
                )
                assert res.status_code in (400, 403, 409), (role, status, res.text)
        self._unchanged(paid)
        assert env.order_row(paid.id)["status"] == "paid"

    def test_cannot_pay_twice_or_change_payment(self, paid):
        env = paid.env
        again = env.pay_cash(paid.id, 4000)
        assert again.status_code == 400
        other = env.checkout(paid.id, payment_method="kpay", amount_tendered=4000)
        assert other.status_code == 400
        self._unchanged(paid)

    def test_no_endpoint_lets_a_client_edit_a_line_price(self, paid):
        env = paid.env
        for method, url, body in (
            ("put", f"/api/orders/{paid.id}/items/{paid.line}", {"subtotal": 1}),
            ("patch", f"/api/orders/{paid.id}/items/{paid.line}", {"subtotal": 1}),
            ("put", f"/api/orders/{paid.id}", {"total_amount": 1}),
            ("patch", f"/api/orders/{paid.id}", {"total_amount": 1}),
        ):
            res = getattr(env.client, method)(url, headers=env.headers("admin"), json=body)
            assert res.status_code in (404, 405), (url, res.status_code)
        self._unchanged(paid)

    def test_served_status_change_never_touches_money(self, paid):
        env = paid.env
        res = env.client.put(
            f"/api/orders/{paid.id}/items/{paid.line}/status", headers=env.headers("cashier"),
            json={"status": "served"},
        )
        assert res.status_code == 200, res.text
        assert env.order_row(paid.id)["total"] == paid.before["total"]
        assert env.order_row(paid.id)["status"] == "paid"


# ======================================================================== 3. MONEY


class TestMoney:
    def test_cash_exact_and_change(self, env):
        d = env.dish("Plate", 3500.0)
        oid = env.order(d["id"], 1, mods=[{"name": "Egg", "price": 500.0, "quantity": 1}])
        res = env.pay_cash(oid, 5000)
        assert res.status_code == 200, res.text
        b = res.json()
        assert (b["status"], b["total_amount"], b["amount_tendered"], b["change_amount"]) == (
            "paid", 4000.0, 5000.0, 1000.0)
        assert b["cash_amount"] == 4000.0 and b["kpay_amount"] == 0.0 and b["mmqr_amount"] == 0.0
        assert b["voucher_no"]

    @pytest.mark.parametrize("method", ["kpay", "mmqr"])
    def test_mobile_qr_is_exact_with_no_change(self, env, method):
        oid = env.order(env.dish("QR Dish", 2500.0)["id"], 2)
        short = env.checkout(oid, payment_method=method, amount_tendered=4999)
        assert short.status_code == 400
        over = env.checkout(oid, payment_method=method, amount_tendered=5001)
        assert over.status_code == 400  # a transfer is exact: no change to give
        assert env.order_row(oid)["status"] == "open"
        ok = env.checkout(oid, payment_method=method, amount_tendered=5000)
        assert ok.status_code == 200, ok.text
        b = ok.json()
        assert b["payment_method"] == method and b["change_amount"] == 0.0
        assert b[f"{method}_amount"] == 5000.0 and b["cash_amount"] == 0.0
        assert b["mobile_money_amount"] == 5000.0

    def test_split_cash_kpay_mmqr_with_change(self, env):
        oid = env.order(env.dish("Split", 5000.0)["id"], 2)  # 10 000
        res = env.checkout(oid, cash_amount=5000, kpay_amount=3000, mmqr_amount=2000)
        assert res.status_code == 200, res.text
        b = res.json()
        assert b["payment_method"] == "split"
        assert (b["cash_amount"], b["kpay_amount"], b["mmqr_amount"]) == (5000.0, 3000.0, 2000.0)
        assert b["mobile_money_amount"] == 5000.0 and b["change_amount"] == 0.0

        oid2 = env.order(env.dish("Split2", 5000.0)["id"], 2)
        res2 = env.checkout(oid2, cash_amount=10000, kpay_amount=4000)  # cash covers 6000
        assert res2.status_code == 200, res2.text
        b2 = res2.json()
        assert b2["cash_amount"] == 6000.0 and b2["kpay_amount"] == 4000.0
        assert b2["amount_tendered"] == 10000.0 and b2["change_amount"] == 4000.0
        assert round(b2["cash_amount"] + b2["kpay_amount"] + b2["mmqr_amount"], 2) == b2["total_amount"]

    def test_split_underpay_and_mobile_overpay_are_400(self, env):
        oid = env.order(env.dish("Split3", 5000.0)["id"], 1)
        under = env.checkout(oid, cash_amount=1000, kpay_amount=1000)
        assert under.status_code == 400
        over = env.checkout(oid, cash_amount=0, kpay_amount=4000, mmqr_amount=2000)
        assert over.status_code == 400
        assert env.order_row(oid)["status"] == "open"

    def test_checkout_percentage_discount_and_tax_are_exact(self, env):
        d = env.dish("Precise2", 2000.0, discount_type="percentage", discount_value=10.0,
                     tax_type="percentage", tax_value=5.0)
        oid = env.order(d["id"], 3, mods=[{"name": "Ex", "price": 250.0, "quantity": 1}])
        subtotal = 6420.0  # (1800 + 90 + 250) * 3
        assert env.details(oid)["total_amount"] == subtotal
        res = env.pay_cash(oid, 6000, discount_type="percentage", discount_value=10)
        assert res.status_code == 200, res.text
        b = res.json()
        payable = round(subtotal - subtotal * 0.10, 2)  # 5778.00
        assert b["total_amount"] == payable == 5778.0
        assert b["discount_type"] == "percentage" and b["discount_value"] == 10.0
        assert b["tax_amount"] == 90.0 * 3 == 270.0
        assert b["amount_tendered"] == 6000.0 and b["change_amount"] == round(6000 - payable, 2)

    def test_checkout_amount_discount_and_rounding(self, env):
        d = env.dish("Odd", 333.33)
        oid = env.order(d["id"], 3)  # 333 * 3 = 999 (whole Kyat ROUND_HALF_UP)
        assert env.details(oid)["total_amount"] == 999.0
        res = env.pay_cash(oid, 1000, discount_type="amount", discount_value=0.99)
        assert res.status_code == 200, res.text
        assert res.json()["total_amount"] == 998.0 and res.json()["change_amount"] == 2.0

    def test_discount_never_makes_total_negative(self, env):
        oid = env.order(env.dish("Cheap", 1000.0)["id"], 1)
        res = env.pay_cash(oid, 0, discount_type="amount", discount_value=5000)
        assert res.status_code == 200, res.text
        assert res.json()["total_amount"] == 0.0 and res.json()["change_amount"] == 0.0

    def test_underpayment_is_400_and_order_stays_open(self, env):
        oid = env.order(env.dish("Under", 1000.0)["id"], 1)
        res = env.pay_cash(oid, 999.99)
        assert res.status_code == 400
        assert env.order_row(oid)["status"] == "open" and env.order_row(oid)["voucher"] is None

    @pytest.mark.parametrize("qty", [0, -1, -50])
    def test_zero_or_negative_quantity_is_rejected_and_nothing_is_saved(self, env, qty):
        d = env.dish("Qty", 1000.0, track_stock=True, stock_qty=5)
        res = env.submit(
            table_id=env.table(), order_type="dine_in",
            items=[{"menu_item_id": d["id"], "quantity": qty, "selected_modifiers": []}],
        )
        assert res.status_code in (400, 422), res.text
        assert env.stock(d["id"]) == (5, True)
        with env.db() as db:
            assert db.query(Order).count() == 0

    @pytest.mark.parametrize("value", [100.01, 101, 150, 1000])
    def test_checkout_discount_over_100_percent_is_rejected(self, env, value):
        oid = env.order(env.dish("Disc", 1000.0)["id"], 1)
        res = env.pay_cash(oid, 1000, discount_type="percentage", discount_value=value)
        assert res.status_code in (400, 422), res.text
        assert env.order_row(oid)["status"] == "open"

    def test_negative_discount_and_bad_payloads_never_500(self, env):
        oid = env.order(env.dish("Bad", 1000.0)["id"], 1)
        cases = [
            dict(payment_method="cash", amount_tendered=1000, discount_type="percentage",
                 discount_value=-5),
            dict(payment_method="cash", amount_tendered=1000, discount_type="amount",
                 discount_value=-5),
            dict(payment_method="cash", amount_tendered=1000, discount_type="bogus",
                 discount_value=5),
            dict(payment_method="bitcoin", amount_tendered=1000),
            dict(payment_method="mobile_money", amount_tendered=1000),
            dict(payment_method="cash"),
            dict(),
            dict(payment_method="cash", amount_tendered=-1),
            dict(payment_method="cash", amount_tendered="abc"),
            dict(cash_amount=-5, kpay_amount=-1),
            dict(mobile_money_amount=500, payment_method="cash", amount_tendered=1000),
        ]
        for body in cases:
            res = env.checkout(oid, **body)
            assert res.status_code in (400, 422), (body, res.status_code, res.text)
        assert env.order_row(oid)["status"] == "open"

    def test_duplicate_payment_submissions_pay_exactly_once(self, env):
        oid = env.order(env.dish("Once", 1500.0)["id"], 2)
        first = env.pay_cash(oid, 3000)
        assert first.status_code == 200, first.text
        voucher = first.json()["voucher_no"]
        for _ in range(3):
            dup = env.pay_cash(oid, 3000)
            assert dup.status_code == 400, dup.text
        after = env.order_row(oid)
        assert after["voucher"] == voucher and after["total"] == 3000.0
        with env.db() as db:
            paid = db.query(Order).filter(Order.status == "paid").count()
            assert paid == 1

    def test_checkout_of_unknown_and_cancelled_orders(self, env):
        assert env.pay_cash(987654, 100).status_code == 404
        oid = env.order(env.dish("Cx", 1000.0)["id"], 1)
        assert env.client.post(f"/api/orders/{oid}/cancel", headers=env.headers("admin")).status_code == 200
        assert env.pay_cash(oid, 1000).status_code == 400

    def test_receipt_is_printed_through_the_file_backend_not_hardware(self, env, hardware):
        oid = env.order(env.dish("Receipt", 1200.0)["id"], 1)
        res = env.client.put(
            f"/api/orders/{oid}/checkout", headers=env.headers("cashier"),
            json={"payment_method": "cash", "amount_tendered": 2000, "issue_receipt": True},
        )
        assert res.status_code == 200, res.text
        assert res.json().get("warning") in (None, "")
        out = hardware.out_dir / "cashier_printer_output.txt"
        assert out.exists() and "Receipt" in out.read_text(encoding="utf-8")
        assert hardware.lan == [] and hardware.sent == []
        hardware.win32.OpenPrinter.assert_not_called()


# ======================================================================== 4. STOCK


class TestStock:
    def test_submit_decrements_and_zero_auto_disables(self, env):
        d = env.dish("Limited", 1000.0, track_stock=True, stock_qty=3)
        env.order(d["id"], 2)
        assert env.stock(d["id"]) == (1, True)
        env.order(d["id"], 1)
        assert env.stock(d["id"]) == (0, False)  # auto sold-out at zero
        res = env.submit(
            table_id=env.table(), order_type="dine_in",
            items=[{"menu_item_id": d["id"], "quantity": 1, "selected_modifiers": []}],
        )
        assert res.status_code == 400
        assert "sold out" in res.text.lower() or "stock" in res.text.lower()
        assert env.stock(d["id"]) == (0, False)

    def test_ordering_more_than_available_is_rejected_atomically(self, env):
        tracked = env.dish("Few", 1000.0, track_stock=True, stock_qty=2)
        other = env.dish("Plenty", 500.0, track_stock=True, stock_qty=10)
        res = env.submit(
            table_id=env.table(), order_type="dine_in",
            items=[
                {"menu_item_id": other["id"], "quantity": 4, "selected_modifiers": []},
                {"menu_item_id": tracked["id"], "quantity": 3, "selected_modifiers": []},
            ],
        )
        assert res.status_code == 400 and "stock" in res.text.lower()
        # All-or-nothing: the other line was not taken out of stock either.
        assert env.stock(tracked["id"]) == (2, True)
        assert env.stock(other["id"]) == (10, True)
        with env.db() as db:
            assert db.query(Order).count() == 0

    def test_same_item_split_over_two_lines_is_counted_together(self, env):
        d = env.dish("Split-lines", 1000.0, track_stock=True, stock_qty=3)
        res = env.submit(
            table_id=env.table(), order_type="dine_in",
            items=[{"menu_item_id": d["id"], "quantity": 2, "selected_modifiers": []},
                   {"menu_item_id": d["id"], "quantity": 2, "selected_modifiers": []}],
        )
        assert res.status_code == 400
        assert env.stock(d["id"]) == (3, True)

    def test_failed_submit_does_not_leak_stock(self, env):
        d = env.dish("Leak", 1000.0, track_stock=True, stock_qty=4)
        res = env.submit(
            table_id=env.table(), order_type="dine_in",
            items=[{"menu_item_id": d["id"], "quantity": 2, "selected_modifiers": []},
                   {"menu_item_id": 987654, "quantity": 1, "selected_modifiers": []}],
        )
        assert res.status_code == 404
        assert env.stock(d["id"]) == (4, True)

    def test_untracked_item_never_runs_out(self, env):
        d = env.dish("Untracked", 700.0)  # track_stock False
        for _ in range(3):
            env.order(d["id"], 50)
        assert env.stock(d["id"])[1] is True

    def test_cancel_after_submit_does_not_restock_per_spec(self, env):
        """specs/feature-menu-stock: the kitchen already got the slip, so a void does NOT
        restock (restore-on-cancel is an explicit non-goal). Totals still drop correctly."""
        d = env.dish("Void", 1000.0, track_stock=True, stock_qty=5)
        oid = env.order(d["id"], 2)
        assert env.stock(d["id"]) == (3, True)
        line = env.details(oid)["items"][0]["id"]
        res = env.client.put(
            f"/api/orders/{oid}/items/{line}/status", headers=env.headers("cashier"),
            json={"status": "cancelled"},
        )
        assert res.status_code == 200, res.text
        assert env.stock(d["id"]) == (3, True)
        row = env.order_row(oid)
        assert row["status"] == "cancelled" and row["total"] == 0.0
        oid2 = env.order(d["id"], 1)
        assert env.client.post(f"/api/orders/{oid2}/cancel", headers=env.headers("admin")).status_code == 200
        assert env.stock(d["id"]) == (2, True)

    def test_manual_stock_top_up_by_cashier_reopens_sold_out_item(self, env):
        d = env.dish("Refill", 1000.0, track_stock=True, stock_qty=1)
        env.order(d["id"], 1)
        assert env.stock(d["id"]) == (0, False)
        up = env.client.patch(
            f"/api/menu-items/{d['id']}/stock", headers=env.headers("cashier"), json={"stock_qty": 4}
        )
        assert up.status_code == 200, up.text
        assert up.json()["stock_qty"] == 4
        avail = env.client.patch(
            f"/api/menu-items/{d['id']}/availability", headers=env.headers("cashier"),
            json={"is_available": True},
        )
        assert avail.status_code == 200, avail.text
        assert env.stock(d["id"]) == (4, True)
        env.order(d["id"], 4)
        assert env.stock(d["id"]) == (0, False)
        assert env.client.patch(
            f"/api/menu-items/{d['id']}/stock", headers=env.headers("cashier"),
            json={"stock_qty": -1},
        ).status_code == 422


# ================================================================ printer mocks sanity


class TestPrinterMocksAreSafe:
    def test_lan_and_windows_paths_hit_recorders_not_hardware(self, hardware, tmp_path):
        cfg = PrinterConfig(
            backend="escpos_network", render_mode="text", paper_width_px=576,
            output_dir=str(tmp_path),
            routes={"food": PrinterEndpoint(host="10.255.255.1", port=9100)},
        )
        escpos_network.send_network_ticket(cfg, "food", b"\x1b@hello")
        assert hardware.lan == [("10.255.255.1", 9100)]
        assert hardware.sent == [b"\x1b@hello"]
        escpos_windows.send_raw_to_windows_printer("POS-80", b"\x1b@x")
        hardware.win32.OpenPrinter.assert_called_once_with("POS-80")
        hardware.win32.WritePrinter.assert_called_once()

    def test_unplugged_lan_printer_cannot_hang_an_order_or_a_checkout(self, env, hardware, monkeypatch):
        def _boom(*a, **k):
            raise OSError("no route to printer")

        monkeypatch.setattr(escpos_network.socket, "create_connection", _boom)
        d = env.dish("Offline", 1000.0)
        oid = env.order(d["id"], 1)  # kitchen slip goes to file backend; never blocks the order
        res = env.client.put(
            f"/api/orders/{oid}/checkout", headers=env.headers("cashier"),
            json={"payment_method": "cash", "amount_tendered": 1000, "issue_receipt": True},
        )
        assert res.status_code == 200, res.text
        assert env.order_row(oid)["status"] == "paid"
