"""Phase 3 — printing pipeline QA suite (station routing, artifacts, offline resilience).

Isolation rules (non-negotiable):
- Every test gets its **own fresh SQLite file** under pytest's ``tmp_path`` (the
  module-level ``database.engine`` is already pointed at a throw-away file by
  ``tests/conftest.py``); no repo ``*.db`` file is ever opened, and the module
  guard below fails the run if one changes.
- **Only the final hardware hand-off is mocked**: ``socket.create_connection``
  (LAN / TCP 9100) and ``win32print`` (Windows spooler). Everything above that
  line runs for real: station routers, kitchen/receipt text builders, the
  Burmese shaper + Pillow rasteriser and the ESC/POS byte generators.  The
  mocks record the exact bytes each printer would have received.

Visual artifacts are written to ``test_artifacts/receipt_previews/``.  The PNGs
are *decoded back from the ESC/POS raster bytes that were sent to the mocked
printer*, i.e. exactly what the thermal head would have drawn.
"""

from __future__ import annotations

import asyncio
import socket
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageChops
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from auth import hash_password
from database import Base, get_db
from models import Order, OrderItem, PrintJob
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
from models import User
from services import validation_errors
from services.printing import image_renderer, print_jobs
from services.printing import service as printing_service
from services.printing.backends import escpos_network, escpos_windows
from websocket_manager import ConnectionManager

REPO = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = REPO / "test_artifacts" / "receipt_previews"

ADMIN_PASSWORD = "admin-pass-123"
PINS = {"waiter": "1111", "cashier": "2222"}

KITCHEN = ("10.0.0.10", 9100)
BAR = ("10.0.0.20", 9100)
COUNTER = ("10.0.0.30", 9100)

ESC_INIT = b"\x1b\x40"
GS_CUT = b"\x1d\x56"
GS_RASTER = b"\x1d\x76\x30\x00"

# --------------------------------------------------------------- DB isolation guard


def _repo_db_snapshot() -> dict[str, tuple[int, int]]:
    return {
        str(p): (p.stat().st_mtime_ns, p.stat().st_size)
        for pattern in ("*.db", "*.sqlite", "*.sqlite3")
        for p in REPO.glob(pattern)
    }


@pytest.fixture(scope="module", autouse=True)
def repo_databases_are_never_touched():
    import database

    assert Path(database.engine.url.database).resolve().parent != REPO
    before = _repo_db_snapshot()
    yield
    assert _repo_db_snapshot() == before, "a repo database file was modified by the suite"


# ------------------------------------------------------------------- hardware mocks


@dataclass
class Sent:
    host: str
    port: int
    data: bytes


@dataclass
class Hardware:
    """Recorder standing in for every physical printer path."""

    win32: MagicMock
    out_dir: Path
    sent: list[Sent] = field(default_factory=list)  # bytes that reached a LAN printer
    probes: list[tuple[str, int]] = field(default_factory=list)  # connect-only (health)
    timeouts: list[float | None] = field(default_factory=list)
    win_payloads: list[bytes] = field(default_factory=list)
    rendered: list[tuple[str, tuple[int, int]]] = field(default_factory=list)  # (text, size)
    fail: dict[str, BaseException] = field(default_factory=dict)  # host -> error on connect
    connect_delay: float = 0.0  # simulated blocking connect (seconds)

    def to(self, target: tuple[str, int]) -> list[bytes]:
        return [s.data for s in self.sent if (s.host, s.port) == target]

    def clear(self) -> None:
        self.sent.clear()
        self.probes.clear()
        self.win_payloads.clear()
        self.rendered.clear()

    def offline(self, exc: BaseException | None = None, *hosts: str) -> None:
        for host in hosts or (KITCHEN[0], BAR[0], COUNTER[0]):
            self.fail[host] = exc or ConnectionRefusedError(111, "Connection refused")

    def online(self) -> None:
        self.fail.clear()


@pytest.fixture(autouse=True)
def hw(monkeypatch, tmp_path):
    out_dir = tmp_path / "print-out"
    out_dir.mkdir()
    monkeypatch.setenv("PRINTER_BACKEND", "file")
    monkeypatch.setenv("PRINTER_RENDER_MODE", "text")
    monkeypatch.setenv("KITCHEN_PRINT_OUTPUT_DIR", str(out_dir))
    monkeypatch.setenv("PRINT_QUEUE_DELAY_SECONDS", "0")
    for route in ("FOOD", "DRINKS", "CASHIER", "BAR"):
        monkeypatch.delenv(f"PRINTER_{route}_HOST", raising=False)

    rec = Hardware(win32=MagicMock(name="win32print"), out_dir=out_dir)

    class _Conn:
        def __init__(self, address):
            self.address = address

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            if not self._sent:
                rec.probes.append(self.address)
            return False

        _sent = False

        def sendall(self, payload):
            self._sent = True
            rec.sent.append(Sent(self.address[0], int(self.address[1]), bytes(payload)))

    def _fake_create_connection(address, timeout=None, *a, **k):
        rec.timeouts.append(timeout)
        if rec.connect_delay:
            time.sleep(rec.connect_delay)  # blocking, like a SYN that is never answered
        err = rec.fail.get(address[0])
        if err is not None:
            raise err
        return _Conn(address)

    def _write(handle, payload):
        rec.win_payloads.append(bytes(payload))
        return len(payload)

    rec.win32.WritePrinter.side_effect = _write
    monkeypatch.setattr(escpos_windows, "win32print", rec.win32, raising=False)
    # Patch the *module attribute* used by both the sender and the health probe.
    monkeypatch.setattr(socket, "create_connection", _fake_create_connection)

    # Spy: the REAL renderer still runs; we only remember the text it was given.
    real_render = image_renderer.render_ticket_image

    def _spy(ticket_text, **kwargs):
        image = real_render(ticket_text, **kwargs)
        rec.rendered.append((ticket_text, image.size))
        return image

    monkeypatch.setattr(printing_service, "render_ticket_image", _spy)
    return rec


# -------------------------------------------------------------------- environment


class Shop:
    """Fresh app + fresh SQLite file + seeded printers/menu."""

    def __init__(self, app: FastAPI, client: TestClient, session_factory, hw: Hardware):
        self.app = app
        self.client = client
        self.Session = session_factory
        self.hw = hw
        self._tokens: dict[str, dict[str, str]] = {}
        self.printer_ids: dict[str, int] = {}
        self._cat: dict[str, int] = {}

    # -- auth
    def headers(self, role: str) -> dict[str, str]:
        if role not in self._tokens:
            if role == "admin":
                res = self.client.post(
                    "/api/auth/login",
                    json={"username": "admin", "password": ADMIN_PASSWORD, "device_id": "p3-admin"},
                )
            else:
                res = self.client.post(
                    "/api/auth/login-pin",
                    json={"pin_code": PINS[role], "device_id": f"p3-{role}"},
                )
            assert res.status_code == 200, res.text
            self._tokens[role] = {"Authorization": f"Bearer {res.json()['access_token']}"}
        return self._tokens[role]

    def api(self, method: str, path: str, role: str = "admin", **kw):
        return self.client.request(method, f"/api{path}", headers=self.headers(role), **kw)

    # -- printer configuration (through the real admin API)
    def configure(
        self,
        *,
        backend: str = "escpos_network",
        render_mode: str = "text",
        paper: int = 576,
        slip_mode: str = "combined",
        bar: bool = True,
    ) -> None:
        res = self.api(
            "PUT",
            "/admin/kitchen-printers",
            json={
                "backend": backend,
                "render_mode": render_mode,
                "paper_width_px": paper,
                "kitchen_slip_mode": slip_mode,
                "kitchen_slip_copies": 1,
            },
        )
        assert res.status_code == 200, res.text
        listed = self.api("GET", "/printers")
        assert listed.status_code == 200, listed.text
        rows = {p["role"]: p for p in listed.json()}
        for role, target in (("cashier", COUNTER), ("kitchen", KITCHEN)):
            put = self.api(
                "PUT",
                f"/printers/{rows[role]['id']}",
                json={"host": target[0], "port": target[1]},
            )
            assert put.status_code == 200, put.text
            self.printer_ids[role] = rows[role]["id"]
        if bar and "bar" not in rows:
            created = self.api(
                "POST",
                "/printers",
                json={"name": "Bar Printer", "host": BAR[0], "port": BAR[1], "role": "bar"},
            )
            assert created.status_code == 200, created.text
            self.printer_ids["bar"] = created.json()["id"]

    # -- menu
    def category(self, route: str) -> int:
        if route not in self._cat:
            res = self.api(
                "POST",
                "/categories/",
                json={"name": f"{route}-{uuid.uuid4().hex[:5]}", "printer_route": route},
            )
            assert res.status_code == 200, res.text
            self._cat[route] = res.json()["id"]
        return self._cat[route]

    def item(self, name: str, price: float, route: str = "food", **extra) -> dict:
        res = self.api(
            "POST",
            "/menu-items/",
            json={"name": name, "price": price, "category_id": self.category(route), **extra},
        )
        assert res.status_code == 200, res.text
        return res.json()

    def table(self, name: str) -> int:
        zone = self.api("POST", "/zones", json={"name": f"Z-{uuid.uuid4().hex[:5]}"})
        assert zone.status_code == 200, zone.text
        res = self.api("POST", "/tables", json={"name": name, "zone_id": zone.json()["id"]})
        assert res.status_code == 200, res.text
        return res.json()["id"]

    # -- orders
    def submit(self, items: list[dict], *, role="waiter", **body):
        return self.api("POST", "/orders/submit", role=role, json={"items": items, **body})

    def line(self, item: dict, qty: int = 1, *, mods=None, note=None, takeaway=False) -> dict:
        out = {
            "menu_item_id": item["id"],
            "quantity": qty,
            "selected_modifiers": mods or [],
            "is_takeaway": takeaway,
        }
        if note:
            out["note"] = note
        return out

    def checkout(self, order_id: int, role="cashier", **body):
        body.setdefault("printer_id", self.printer_ids.get("cashier"))
        return self.api("PUT", f"/orders/{order_id}/checkout", role=role, json=body)

    def order_row(self, order_id: int) -> dict:
        with self.Session() as db:
            o = db.query(Order).filter(Order.id == order_id).one()
            return {"status": o.status, "total": float(o.total_amount), "voucher": o.voucher_no}

    def jobs(self, order_id: int) -> list[dict]:
        res = self.api("GET", f"/orders/{order_id}/print-jobs")
        assert res.status_code == 200, res.text
        return res.json()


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
def shop(tmp_path, hw):
    db_path = tmp_path / "phase3.db"
    assert db_path.parent == tmp_path
    engine = create_engine(
        f"sqlite:///{db_path}", connect_args={"check_same_thread": False, "timeout": 30.0}
    )
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with Session() as db:
        db.add_all(
            [
                User(username="admin", role="admin", password_hash=hash_password(ADMIN_PASSWORD)),
                User(username="waiter1", role="waiter", password_hash=hash_password("x"),
                     pin_code=PINS["waiter"]),
                User(username="cashier1", role="cashier", password_hash=hash_password("x"),
                     pin_code=PINS["cashier"]),
            ]
        )
        db.commit()
    print_jobs.configure(session_factory=Session)
    app = _build_app(Session)
    client = TestClient(app)
    try:
        yield Shop(app, client, Session, hw)
    finally:
        print_jobs.configure()
        client.close()
        engine.dispose()
        for suffix in ("", "-wal", "-shm"):
            p = db_path.with_name(db_path.name + suffix)
            if p.exists():
                p.unlink()


# ------------------------------------------------------------------ ESC/POS decoding


@dataclass
class Decoded:
    text: str | None  # text-mode payloads
    image: Image.Image | None  # raster payloads (black ink = 0, white paper = 255)
    tail: bytes


def decode_escpos(data: bytes) -> Decoded:
    """Parse the payloads our builders emit (ESC @ + text|GS v 0 bands + feed + cut)."""
    assert data, "empty payload"
    assert data.startswith(ESC_INIT), "payload must start with ESC @ (initialize)"
    assert GS_CUT in data[-16:], "payload must end with a GS V (cut) command"
    i = 2
    bands: list[Image.Image] = []
    while data[i : i + 4] == GS_RASTER:
        xl, xh, yl, yh = data[i + 4 : i + 8]
        width_bytes, height = xl + 256 * xh, yl + 256 * yh
        raw = data[i + 8 : i + 8 + width_bytes * height]
        assert len(raw) == width_bytes * height, "truncated raster band"
        bits = Image.frombytes("1", (width_bytes * 8, height), raw)  # 1 bit = ink
        bands.append(ImageChops.invert(bits).convert("L"))  # -> ink black on white paper
        i += 8 + width_bytes * height
    if bands:
        image = Image.new("L", (bands[0].width, sum(b.height for b in bands)), 255)
        y = 0
        for band in bands:
            image.paste(band, (0, y))
            y += band.height
        return Decoded(None, image, data[i:])
    body = data[2:]
    cut_at = body.rfind(b"\x1b\x64")  # ESC d n (feed) precedes the cut
    text = body[: cut_at if cut_at != -1 else len(body)].decode("utf-8")  # strict
    return Decoded(text, None, data[i + len(text.encode("utf-8")) :])


def ink_columns(image: Image.Image) -> tuple[int, int] | None:
    """(first, last) x of any black pixel, or None when the image is blank."""
    box = ImageChops.invert(image.convert("L")).getbbox()
    return None if box is None else (box[0], box[2] - 1)


def save_artifact(stem: str, payload: bytes, ticket_text: str) -> Path:
    """Decode the bytes sent to the printer, write PNG + TXT, and validate both."""
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    decoded = decode_escpos(payload)
    assert decoded.image is not None, f"{stem}: expected a raster (image-mode) payload"
    png = ARTIFACT_DIR / f"{stem}.png"
    decoded.image.convert("1").save(png)
    (ARTIFACT_DIR / f"{stem}.txt").write_text(ticket_text, encoding="utf-8")
    with Image.open(png) as check:
        assert check.width > 0 and check.height > 0
    assert png.exists() and png.stat().st_size > 0
    return png


# ------------------------------------------------------------------- shared fixtures

EGG = {"name": "Egg", "price": 500.0, "group": "Extra"}
SPICY = {"name": "Extra Spicy", "price": 0.0, "group": "Extra"}
EXTRA_CONFIG = [
    {
        "group": "Extra",
        "is_required": False,
        "options": [{"name": "Egg", "price": 500.0}, {"name": "Extra Spicy", "price": 0.0}],
    }
]


def menu_basic(shop: Shop) -> SimpleNamespace:
    return SimpleNamespace(
        rice=shop.item("Fried Rice", 3500.0, "food", modifiers_config=EXTRA_CONFIG),
        noodle=shop.item("Shan Noodle", 2500.0, "food"),
        coffee=shop.item("Iced Coffee", 1800.0, "drinks"),
        tea=shop.item("Milk Tea", 1200.0, "drinks"),
    )


def text_of(payloads: list[bytes]) -> str:
    return "\n".join(decode_escpos(p).text or "" for p in payloads)


# ======================================================================================
# 1. STATION ROUTING
# ======================================================================================


class TestStationRouting:
    @pytest.mark.parametrize("slip_mode", ["combined", "per_item"])
    def test_food_only_to_kitchen_drinks_only_to_bar(self, shop, hw, slip_mode):
        shop.configure(slip_mode=slip_mode)
        m = menu_basic(shop)
        res = shop.submit(
            [
                shop.line(m.rice, 2, mods=[EGG, SPICY], note="no peanuts"),
                shop.line(m.noodle, 1),
                shop.line(m.coffee, 2),
                shop.line(m.tea, 1),
            ],
            table_id=shop.table("Garden 7"),
        )
        assert res.status_code == 200, res.text
        assert res.json().get("warning") in (None, "")

        kitchen, bar = text_of(hw.to(KITCHEN)), text_of(hw.to(BAR))
        assert "Fried Rice" in kitchen and "Shan Noodle" in kitchen
        assert "Egg" in kitchen and "Extra Spicy" in kitchen and "no peanuts" in kitchen
        assert "Iced Coffee" not in kitchen and "Milk Tea" not in kitchen
        assert "Iced Coffee" in bar and "Milk Tea" in bar
        assert "Fried Rice" not in bar and "Shan Noodle" not in bar and "Egg" not in bar
        assert hw.to(COUNTER) == [], "a kitchen/bar order must never reach the counter printer"
        # nothing else was dialled: exactly the kitchen and the bar
        assert {(s.host, s.port) for s in hw.sent} == {KITCHEN, BAR}

        expected = 1 if slip_mode == "combined" else 2
        assert len(hw.to(KITCHEN)) == expected, "kitchen slip count follows the slip mode"
        assert len(hw.to(BAR)) == (1 if slip_mode == "combined" else 2)

    def test_kitchen_slips_carry_no_prices(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        shop.submit([shop.line(m.rice, 1), shop.line(m.coffee, 1)], table_id=shop.table("T1"))
        everything = text_of([s.data for s in hw.sent])
        for money in ("3500", "1800", "5300"):
            assert money not in everything

    def test_payment_receipt_goes_only_to_counter(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        order_id = shop.submit(
            [shop.line(m.rice, 1), shop.line(m.coffee, 1)], table_id=shop.table("T2")
        ).json()["id"]
        hw.clear()

        res = shop.checkout(order_id, payment_method="cash", amount_tendered=10000)
        assert res.status_code == 200, res.text
        assert res.json().get("warning") in (None, "")
        assert hw.to(KITCHEN) == [] and hw.to(BAR) == []
        receipts = hw.to(COUNTER)
        assert len(receipts) == 1
        decoded = decode_escpos(receipts[0])
        assert decoded.text and "Fried Rice" in decoded.text and "Iced Coffee" in decoded.text
        assert "5300" in decoded.text and "4700" in decoded.text  # total + change

    def test_bar_falls_back_to_kitchen_printer_when_no_bar_printer(self, shop, hw):
        shop.configure(bar=False)
        m = menu_basic(shop)
        shop.submit([shop.line(m.rice), shop.line(m.coffee)], table_id=shop.table("T3"))
        assert hw.to(BAR) == []
        text = text_of(hw.to(KITCHEN))
        assert "Fried Rice" in text and "Iced Coffee" in text

    def test_inactive_bar_printer_is_never_dialled(self, shop, hw):
        shop.configure()
        shop.api("PUT", f"/printers/{shop.printer_ids['bar']}", json={"is_active": False})
        m = menu_basic(shop)
        shop.submit([shop.line(m.coffee)], table_id=shop.table("T4"))
        assert hw.to(BAR) == []
        assert "Iced Coffee" in text_of(hw.to(KITCHEN))

    def test_slip_header_has_table_waiter_and_order_context(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        shop.submit([shop.line(m.rice, 1, mods=[EGG], note="well done")], table_id=shop.table("Window 5"))
        text = text_of(hw.to(KITCHEN))
        assert "Window 5" in text and "waiter1" in text
        assert "Egg" in text and "well done" in text


class TestDeltaOnlyTickets:
    def test_dine_in_add_on_round_prints_only_the_new_items(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        table_id = shop.table("Delta 1")
        first = shop.submit([shop.line(m.rice, 1), shop.line(m.coffee, 1)], table_id=table_id)
        assert first.status_code == 200, first.text
        hw.clear()

        # Dine-in add-ons are a new order round on the same table (order_id is
        # takeaway-only), so each round carries only its own lines.
        second = shop.submit([shop.line(m.noodle, 3), shop.line(m.tea, 1)], table_id=table_id)
        assert second.status_code == 200, second.text

        kitchen, bar = text_of(hw.to(KITCHEN)), text_of(hw.to(BAR))
        assert "Shan Noodle" in kitchen and "Milk Tea" in bar
        assert "Fried Rice" not in kitchen, "already-sent food was re-printed"
        assert "Iced Coffee" not in bar, "already-sent drink was re-printed"
        assert len(hw.to(KITCHEN)) == 1 and len(hw.to(BAR)) == 1

    def test_takeaway_append_prints_only_the_appended_lines(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        first = shop.submit(
            [shop.line(m.rice, 1, takeaway=True)], order_type="takeaway", customer_name="Daw Mya"
        )
        assert first.status_code == 200, first.text
        hw.clear()
        second = shop.submit(
            [shop.line(m.noodle, 1, takeaway=True)],
            order_type="takeaway",
            customer_name="Daw Mya",
            order_id=first.json()["id"],
        )
        assert second.status_code == 200, second.text
        text = text_of(hw.to(KITCHEN))
        assert "Shan Noodle" in text and "Fried Rice" not in text

    def test_cancelling_a_line_sends_nothing_to_any_printer(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        order_id = shop.submit(
            [shop.line(m.rice), shop.line(m.coffee)], table_id=shop.table("Void 1")
        ).json()["id"]
        with shop.Session() as db:
            line = db.query(OrderItem).filter(OrderItem.order_id == order_id).first()
            line_id = line.id
        hw.clear()
        res = shop.api("PUT", f"/orders/{order_id}/items/{line_id}/status", role="cashier",
                       json={"status": "cancelled"})
        assert res.status_code == 200, res.text
        assert hw.sent == [], "a void must not re-print the order or any already-sent line"

    def test_retry_of_a_failed_slip_skips_lines_cancelled_meanwhile(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        hw.offline(None, KITCHEN[0])
        order_id = shop.submit(
            [shop.line(m.rice), shop.line(m.noodle)], table_id=shop.table("Void 2")
        ).json()["id"]
        failed = [j for j in shop.jobs(order_id) if j["print_status"] == "failed"]
        assert failed, "the kitchen slip should be recorded as failed"

        with shop.Session() as db:
            noodle_line = (
                db.query(OrderItem)
                .filter(OrderItem.order_id == order_id, OrderItem.menu_item_name_at_sale == "Shan Noodle")
                .one()
            )
            line_id = noodle_line.id
        cancel = shop.api("PUT", f"/orders/{order_id}/items/{line_id}/status", role="cashier",
                          json={"status": "cancelled"})
        assert cancel.status_code == 200, cancel.text

        hw.online()
        hw.clear()
        retry = shop.api("POST", f"/orders/{order_id}/retry-print", role="cashier")
        assert retry.status_code == 200, retry.text
        text = text_of(hw.to(KITCHEN))
        assert "Fried Rice" in text
        assert "Shan Noodle" not in text, "a voided line was sent to the kitchen on retry"

    def test_cancelled_order_slips_are_not_reprinted(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        hw.offline(None, KITCHEN[0])
        order_id = shop.submit([shop.line(m.rice)], table_id=shop.table("Void 3")).json()["id"]
        res = shop.api("POST", f"/orders/{order_id}/cancel", role="cashier")
        assert res.status_code == 200, res.text
        hw.online()
        hw.clear()
        shop.api("POST", f"/orders/{order_id}/retry-print", role="cashier")
        assert hw.sent == []


# ======================================================================================
# 2. VISUAL ARTIFACTS
# ======================================================================================

BURMESE_DISHES = [
    "ကြက်သားနှင့် ဘဲဥကြော်ထမင်းကြော် အထူးအစာအမျိုးမျိုးပါဝင်သော ဆိုင်၏ ကိုယ်ပိုင်အထူးဟင်းလျာကြီး",
    "ရှမ်းခေါက်ဆွဲကြီးအသားညှပ်ပေါင်မုန့်နှင့်ကြက်သားကြော်ထုပ်ပိုးသီးသန့်",
]
BURMESE_MODS = [
    {"name": "ကြက်ဥ အပို နှစ်လုံး", "price": 500.0, "group": "အပို"},
    {"name": "ငရုတ်သီးအစပ်ပြင်းပြင်း ထည့်ပေးပါ", "price": 0.0, "group": "အပို"},
    {"name": "ဆန်ပြုတ်ပြင်ဆင်ထားသော အဖြူရောင်ထမင်းပူပူ", "price": 1000.0, "group": "အပို"},
]
BURMESE_NOTE = "ဆားနည်းနည်းထည့်ပါ၊ ငရုတ်သီးမထည့်ပါနှင့်၊ မုန်လာဥနှစ်ကိုက်ပိုပေးပါ"
BURMESE_CONFIG = [
    {
        "group": "အပို",
        "is_required": False,
        "options": [{"name": m["name"], "price": m["price"]} for m in BURMESE_MODS],
    }
]


def _only(items: list[bytes]) -> bytes:
    assert len(items) == 1, f"expected exactly one payload, got {len(items)}"
    return items[0]


def _assert_ticket_png(png: Path, *, width: int):
    assert png.exists()
    with Image.open(png) as img:
        assert img.width == width > 0 and img.height > 0
        cols = ink_columns(img)
    assert cols is not None, f"{png.name} is blank"
    return cols


class TestVisualArtifacts:
    def test_01_dine_in_receipt(self, shop, hw):
        shop.configure(render_mode="image")
        rice = shop.item("Fried Rice", 3500.0, "food", tax_type="percentage", tax_value=5.0,
                         modifiers_config=EXTRA_CONFIG)
        coffee = shop.item("Iced Coffee", 1800.0, "drinks", tax_type="percentage", tax_value=5.0)
        order_id = shop.submit(
            [shop.line(rice, 2, mods=[EGG, SPICY]), shop.line(coffee, 1)],
            table_id=shop.table("Garden 12"),
        ).json()["id"]
        hw.clear()

        res = shop.checkout(order_id, payment_method="cash", amount_tendered=20000)
        assert res.status_code == 200, res.text
        assert res.json().get("warning") in (None, "")
        payload = _only(hw.to(COUNTER))
        text, size = [r for r in hw.rendered][-1]
        png = save_artifact("01_dine_in_receipt", payload, text)
        _assert_ticket_png(png, width=576)
        assert "Fried Rice" in text and "Egg" in text
        assert "Tax" in text, "tax line missing from the receipt"
        assert "Change" in text, "cash change line missing from the receipt"

    def test_02_split_bill_receipt(self, shop, hw):
        shop.configure(render_mode="image")
        m = menu_basic(shop)
        order_id = shop.submit(
            [shop.line(m.rice, 2), shop.line(m.noodle, 1), shop.line(m.coffee, 2)],
            table_id=shop.table("Garden 3"),
        ).json()["id"]
        hw.clear()
        # total 3500*2 + 2500 + 1800*2 = 13100; 10% discount = 1310 -> 11790
        res = shop.checkout(
            order_id,
            payment_method="split",
            discount_type="percentage",
            discount_value=10,
            cash_amount=8000,
            kpay_amount=2000,
            mmqr_amount=1790,
        )
        assert res.status_code == 200, res.text
        assert res.json().get("warning") in (None, "")
        payload = _only(hw.to(COUNTER))
        text, _ = hw.rendered[-1]
        png = save_artifact("02_split_bill_receipt", payload, text)
        _assert_ticket_png(png, width=576)
        assert "1310" in text, "discount amount missing from the receipt"
        lowered = text.lower()
        assert "cash" in lowered and "kpay" in lowered and "mmqr" in lowered

    def test_03_kitchen_ticket(self, shop, hw):
        shop.configure(render_mode="image", slip_mode="combined")
        m = menu_basic(shop)
        shop.submit(
            [
                shop.line(m.rice, 2, mods=[EGG, SPICY], note="No peanuts, extra crispy"),
                shop.line(m.noodle, 1, note="Less salt"),
            ],
            table_id=shop.table("Window 5"),
        )
        payload = _only(hw.to(KITCHEN))
        text, _ = hw.rendered[-1]
        png = save_artifact("03_kitchen_ticket", payload, text)
        _assert_ticket_png(png, width=576)
        for must in ("Window 5", "waiter1", "Fried Rice", "Egg", "Extra Spicy", "No peanuts"):
            assert must in text, f"{must!r} missing from kitchen ticket"

    def test_03b_kitchen_ticket_58mm(self, shop, hw):
        shop.configure(render_mode="image", paper=384)
        m = menu_basic(shop)
        shop.submit([shop.line(m.rice, 1, mods=[EGG], note="No peanuts")], table_id=shop.table("Window 5"))
        payload = _only(hw.to(KITCHEN))
        text, _ = hw.rendered[-1]
        png = save_artifact("03_kitchen_ticket_58mm", payload, text)
        cols = _assert_ticket_png(png, width=384)
        assert cols[1] < 384 - 4, "58 mm ticket is clipped on the right"

    def test_04_burmese_long_name_stress(self, shop, hw):
        shop.configure(render_mode="image", slip_mode="combined")
        big = shop.item(BURMESE_DISHES[0], 623500.0, "food", modifiers_config=BURMESE_CONFIG)
        mid = shop.item(BURMESE_DISHES[1], 12500.0, "food", modifiers_config=BURMESE_CONFIG)
        order_id = shop.submit(
            [
                shop.line(big, 2, mods=BURMESE_MODS, note=BURMESE_NOTE),
                shop.line(mid, 3, mods=BURMESE_MODS[:2]),
            ],
            table_id=shop.table("စားပွဲ ၁၂ (ဥယျာဉ်ဘက်)"),
        ).json()["id"]
        kitchen_payload = _only(hw.to(KITCHEN))
        kitchen_text, _ = hw.rendered[-1]
        hw.clear()

        # dish 1: (623,500 + 500 + 0 + 1,000) x 2 = 1,250,000 ; dish 2: (12,500 + 500) x 3 = 39,000
        res = shop.checkout(order_id, payment_method="cash", amount_tendered=2_000_000)
        assert res.status_code == 200, res.text
        assert res.json().get("warning") in (None, "")
        receipt_payload = _only(hw.to(COUNTER))
        receipt_text, _ = hw.rendered[-1]

        png = save_artifact("04_burmese_long_name_stress", receipt_payload, receipt_text)
        kitchen_png = save_artifact("04b_burmese_long_name_kitchen_ticket", kitchen_payload, kitchen_text)
        assert "1250000.00" in receipt_text  # line total of the big dish
        assert "1289000.00" in receipt_text  # grand total
        for name in BURMESE_DISHES:
            assert name in receipt_text and name in kitchen_text  # nothing dropped

        for path in (png, kitchen_png):
            first, last = _assert_ticket_png(path, width=576)
            assert last <= 576 - 6, f"{path.name}: text runs into the right paper edge (clipped)"
            assert first >= 4, f"{path.name}: text touches the left paper edge"

    def test_every_artifact_exists_and_is_valid(self):
        """Runs after the artifact tests above (file order) — final sanity sweep."""
        expected = [
            "01_dine_in_receipt", "02_split_bill_receipt", "03_kitchen_ticket",
            "04_burmese_long_name_stress",
        ]
        for stem in expected:
            png, txt = ARTIFACT_DIR / f"{stem}.png", ARTIFACT_DIR / f"{stem}.txt"
            assert png.exists(), f"{png} missing"
            assert txt.read_text(encoding="utf-8").strip(), f"{txt} empty"
            with Image.open(png) as img:
                assert img.width > 0 and img.height > 0

    def test_text_mode_payload_keeps_burmese_utf8_intact(self, shop, hw):
        shop.configure(render_mode="text")
        big = shop.item(BURMESE_DISHES[0], 3000.0, "food")
        shop.submit([shop.line(big, 1, note=BURMESE_NOTE)], table_id=shop.table("စားပွဲ ၃"))
        payload = _only(hw.to(KITCHEN))
        decoded = decode_escpos(payload)  # strict utf-8
        assert BURMESE_DISHES[0] in decoded.text and BURMESE_NOTE in decoded.text
        assert "စားပွဲ ၃" in decoded.text

    def test_every_payload_has_init_and_cut(self, shop, hw):
        for mode in ("text", "image"):
            hw.clear()
            shop.configure(render_mode=mode)
            m = menu_basic(shop) if mode == "text" else menu_basic(shop)
            order_id = shop.submit(
                [shop.line(m.rice), shop.line(m.coffee)], table_id=shop.table(f"T-{mode}")
            ).json()["id"]
            shop.checkout(order_id, payment_method="cash", amount_tendered=100000)
            assert hw.sent, "nothing reached the (mock) printers"
            for sent in hw.sent:
                assert sent.data.startswith(ESC_INIT)
                assert GS_CUT in sent.data
                decode_escpos(sent.data)  # structurally valid

    def test_windows_spooler_payload_is_the_same_valid_raster(self, shop, hw):
        shop.configure(backend="windows_printer", render_mode="image")
        put = shop.api("PUT", f"/printers/{shop.printer_ids['cashier']}",
                       json={"windows_printer_name": "POS-80"})
        assert put.status_code == 200, put.text
        m = menu_basic(shop)
        order_id = shop.submit([shop.line(m.rice)], table_id=shop.table("Win 1")).json()["id"]
        hw.clear()
        res = shop.checkout(order_id, payment_method="cash", amount_tendered=5000)
        assert res.status_code == 200, res.text
        assert res.json().get("warning") in (None, "")
        assert len(hw.win_payloads) == 1
        decoded = decode_escpos(hw.win_payloads[0])
        assert decoded.image is not None and decoded.image.width == 576
        assert hw.to(COUNTER) == [], "windows receipt must not also hit the LAN"
        hw.win32.OpenPrinter.assert_called()
        hw.win32.ClosePrinter.assert_called()


class TestRasterBytes:
    @staticmethod
    def _reference_band(bw: Image.Image) -> bytes:
        """The original per-pixel GS v 0 encoder (kept as the oracle)."""
        width, height = bw.size
        width_bytes = (width + 7) // 8
        pixels = bw.load()
        raster = bytearray()
        for y in range(height):
            for byte_x in range(width_bytes):
                value = 0
                for bit in range(8):
                    x = byte_x * 8 + bit
                    if x < width and pixels[x, y] == 0:
                        value |= 0x80 >> bit
                raster.append(value)
        return (
            b"\x1d\x76\x30\x00"
            + bytes([width_bytes % 256, width_bytes // 256, height % 256, height // 256])
            + bytes(raster)
        )

    @pytest.mark.parametrize("size", [(576, 37), (384, 64), (13, 9), (8, 1), (575, 20)])
    def test_fast_raster_is_byte_identical_to_reference(self, size):
        import random

        from services.printing.ticket import _raster_band_bytes

        rng = random.Random(size[0] * 1000 + size[1])
        img = Image.new("1", size, 1)
        img.putdata([rng.choice((0, 1)) for _ in range(size[0] * size[1])])
        assert _raster_band_bytes(img) == self._reference_band(img)


# ---- wrapping unit tests (the renderer itself, no hardware involved) ----------


class TestLineWrapping:
    def _wrap(self, text: str, width: int = 576):
        return image_renderer.wrap_ticket_line(text, paper_width_px=width)

    @pytest.mark.parametrize("width", [384, 576])
    def test_every_wrapped_segment_fits_the_paper(self, width):
        text = "#1  2x " + BURMESE_DISHES[0] + "  1250000.00"
        segments = self._wrap(text, width)
        assert len(segments) > 1
        for seg in segments:
            assert image_renderer.measure_ticket_line(seg) <= width - 2 * image_renderer.PADDING_X_PX

    def test_wrapping_loses_no_characters(self):
        text = "#1  2x " + BURMESE_DISHES[0] + " " + BURMESE_DISHES[1] + "  1250000.00"
        joined = "".join("".join(seg.split()) for seg in self._wrap(text))
        assert joined == "".join(text.split())

    def test_never_splits_a_burmese_syllable(self):
        for text in BURMESE_DISHES + [BURMESE_NOTE]:
            for seg in self._wrap("    " + text * 2, 384)[1:]:
                first = seg.lstrip()[0]
                assert not unicodedata.category(first).startswith("M"), (
                    f"segment starts with a combining mark U+{ord(first):04X}"
                )

    def test_short_lines_are_untouched(self):
        assert self._wrap("Fried Rice x2   7000.00") == ["Fried Rice x2   7000.00"]
        assert self._wrap("") == [""]


# ======================================================================================
# 3. OFFLINE PRINTER RESILIENCE
# ======================================================================================

OFFLINE_ERRORS = [
    pytest.param(ConnectionRefusedError(111, "Connection refused"), id="connection-refused"),
    pytest.param(socket.timeout("timed out"), id="socket-timeout"),
    pytest.param(OSError(113, "No route to host"), id="no-route"),
]


class _PyWinError(Exception):
    """Stand-in for ``pywintypes.error`` (errno, function, message)."""


class TestOfflineResilience:
    @pytest.mark.parametrize("exc", OFFLINE_ERRORS)
    def test_order_submit_survives_offline_kitchen(self, shop, hw, exc):
        shop.configure()
        m = menu_basic(shop)
        hw.offline(exc)
        res = shop.submit([shop.line(m.rice), shop.line(m.coffee)], table_id=shop.table("Off 1"))
        assert res.status_code == 200, res.text  # never a 500
        body = res.json()
        assert body["id"] and body["total_amount"] == 5300.0
        assert body["warning"] and "offline" in body["warning"].lower()
        assert shop.order_row(body["id"])["status"] != "paid"
        assert shop.order_row(body["id"])["total"] == 5300.0  # persisted

        jobs = shop.jobs(body["id"])
        assert jobs and all(j["print_status"] == "failed" for j in jobs)
        assert all((j["error_message"] or "").strip() for j in jobs)

    @pytest.mark.parametrize("exc", OFFLINE_ERRORS)
    def test_checkout_settles_and_persists_with_offline_counter(self, shop, hw, exc):
        shop.configure()
        m = menu_basic(shop)
        order_id = shop.submit([shop.line(m.rice)], table_id=shop.table("Off 2")).json()["id"]
        hw.offline(exc, COUNTER[0])
        res = shop.checkout(order_id, payment_method="cash", amount_tendered=5000)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["status"] == "paid" and body["voucher_no"]
        assert body["warning"] and body["warning"].startswith("Receipt was not printed")
        row = shop.order_row(order_id)
        assert row["status"] == "paid" and row["total"] == 3500.0 and row["voucher"]
        receipt_jobs = [j for j in shop.jobs(order_id) if j["kind"] == "receipt"]
        assert receipt_jobs and receipt_jobs[-1]["print_status"] == "failed"

    @pytest.mark.parametrize(
        "which, err",
        [
            ("OpenPrinter", _PyWinError(2, "OpenPrinter", "The printer is offline.")),
            ("StartDocPrinter", _PyWinError(5, "StartDocPrinter", "Access is denied.")),
            ("WritePrinter", _PyWinError(170, "WritePrinter", "The requested resource is in use (printer busy)")),
        ],
    )
    def test_windows_spooler_errors_are_graceful(self, shop, hw, which, err):
        shop.configure(backend="windows_printer", render_mode="image")
        shop.api("PUT", f"/printers/{shop.printer_ids['cashier']}",
                 json={"windows_printer_name": "POS-80"})
        m = menu_basic(shop)
        order_id = shop.submit([shop.line(m.rice)], table_id=shop.table("Off 3")).json()["id"]
        getattr(hw.win32, which).side_effect = err
        res = shop.checkout(order_id, payment_method="cash", amount_tendered=5000)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["status"] == "paid"
        assert body["warning"] and "not printed" in body["warning"].lower()
        assert "POS-80" in body["warning"]  # actionable: names the queue
        assert shop.order_row(order_id)["status"] == "paid"

    @pytest.mark.parametrize("exc", OFFLINE_ERRORS)
    def test_test_print_endpoint_returns_clean_error_payload(self, shop, hw, exc):
        shop.configure(render_mode="image")
        hw.offline(exc, COUNTER[0])
        res = shop.api("POST", f"/printers/{shop.printer_ids['cashier']}/test-print")
        assert res.status_code == 502, res.text  # a clean gateway error, not a 500 traceback
        detail = res.json()["detail"]
        assert isinstance(detail, dict)
        assert detail["message"] and detail["hint"] and detail["error"]
        assert "Traceback" not in res.text

    def test_test_print_succeeds_when_online(self, shop, hw):
        shop.configure(render_mode="image")
        res = shop.api("POST", f"/printers/{shop.printer_ids['cashier']}/test-print", role="cashier")
        assert res.status_code == 200, res.text
        payload = _only(hw.to(COUNTER))
        assert decode_escpos(payload).image is not None

    def test_failed_slips_can_be_reprinted_when_the_printer_returns(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        hw.offline()
        order_id = shop.submit([shop.line(m.rice), shop.line(m.coffee)],
                               table_id=shop.table("Off 4")).json()["id"]
        assert all(j["print_status"] == "failed" for j in shop.jobs(order_id))
        hw.online()
        hw.clear()
        retry = shop.api("POST", f"/orders/{order_id}/retry-print", role="cashier")
        assert retry.status_code == 200, retry.text
        assert all(j["print_status"] == "printed" for j in shop.jobs(order_id))
        assert "Fried Rice" in text_of(hw.to(KITCHEN)) and "Iced Coffee" in text_of(hw.to(BAR))

    def test_every_lan_connection_has_a_finite_timeout(self, shop, hw):
        shop.configure(render_mode="image")
        m = menu_basic(shop)
        order_id = shop.submit([shop.line(m.rice), shop.line(m.coffee)],
                               table_id=shop.table("Off 5")).json()["id"]
        shop.checkout(order_id, payment_method="cash", amount_tendered=9000)
        shop.api("POST", f"/printers/{shop.printer_ids['cashier']}/test-print")
        assert hw.timeouts, "no LAN connection was attempted"
        assert all(t is not None and 0 < t <= 10 for t in hw.timeouts), hw.timeouts

    def test_kitchen_failure_does_not_block_the_counter_receipt(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        order_id = shop.submit([shop.line(m.rice)], table_id=shop.table("Off 6")).json()["id"]
        hw.offline(None, KITCHEN[0], BAR[0])
        hw.clear()
        res = shop.checkout(order_id, payment_method="cash", amount_tendered=4000)
        assert res.status_code == 200 and res.json().get("warning") in (None, "")
        assert len(hw.to(COUNTER)) == 1


class TestEventLoopStaysResponsive:
    """The FastAPI event loop must keep ticking while a printer is slow/unreachable."""

    BUDGET = 0.25  # seconds: longest tolerated gap between two loop iterations

    def _measure(self, shop: Shop, request) -> tuple[httpx.Response, float, float]:
        """Run ``request(client)`` on the app's own loop; return (response, max_lag, elapsed)."""

        async def scenario():
            transport = httpx.ASGITransport(app=shop.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://pos") as client:
                loop = asyncio.get_running_loop()
                lags: list[float] = []
                stop = asyncio.Event()

                async def ticker():
                    last = loop.time()
                    while not stop.is_set():
                        await asyncio.sleep(0.01)
                        now = loop.time()
                        lags.append(now - last - 0.01)
                        last = now

                task = asyncio.create_task(ticker())
                await asyncio.sleep(0.05)
                started = loop.time()
                response = await request(client)
                elapsed = loop.time() - started
                stop.set()
                await task
                return response, max(lags), elapsed

        return asyncio.run(scenario())

    def test_unreachable_kitchen_probe_does_not_freeze_the_loop(self, shop, hw):
        shop.configure()
        m = menu_basic(shop)
        table_id = shop.table("Slow 1")
        hw.offline(socket.timeout("timed out"))
        hw.connect_delay = 0.4  # each connect attempt blocks for 0.4 s (probe + send)
        headers = shop.headers("waiter")
        body = {
            "table_id": table_id,
            "items": [shop.line(m.rice), shop.line(m.coffee)],
        }

        response, lag, elapsed = self._measure(
            shop, lambda c: c.post("/api/orders/submit", headers=headers, json=body)
        )
        assert response.status_code == 200, response.text
        assert response.json()["warning"]
        assert lag < self.BUDGET, (
            f"event loop was blocked for {lag:.2f}s while the printer was unreachable "
            f"(request took {elapsed:.2f}s)"
        )

    def test_slow_counter_printer_does_not_freeze_the_loop_at_checkout(self, shop, hw):
        shop.configure(render_mode="image")
        m = menu_basic(shop)
        order_id = shop.submit([shop.line(m.rice), shop.line(m.coffee)],
                               table_id=shop.table("Slow 2")).json()["id"]
        hw.offline(socket.timeout("timed out"), COUNTER[0])
        hw.connect_delay = 0.6
        headers = shop.headers("cashier")
        body = {"payment_method": "cash", "amount_tendered": 9000,
                "printer_id": shop.printer_ids["cashier"]}

        response, lag, elapsed = self._measure(
            shop, lambda c: c.put(f"/api/orders/{order_id}/checkout", headers=headers, json=body)
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "paid"
        assert response.json()["warning"].startswith("Receipt was not printed")
        assert lag < self.BUDGET, f"event loop blocked for {lag:.2f}s (request {elapsed:.2f}s)"

    def test_rendering_a_long_burmese_receipt_does_not_freeze_the_loop(self, shop, hw):
        shop.configure(render_mode="image")
        big = shop.item(BURMESE_DISHES[0], 625000.0, "food", modifiers_config=BURMESE_CONFIG)
        lines = [shop.line(big, 1, mods=BURMESE_MODS, note=BURMESE_NOTE) for _ in range(8)]
        order_id = shop.submit(lines, table_id=shop.table("Slow 3")).json()["id"]
        headers = shop.headers("cashier")
        body = {"payment_method": "cash", "amount_tendered": 9_000_000,
                "printer_id": shop.printer_ids["cashier"]}
        hw.clear()

        response, lag, elapsed = self._measure(
            shop, lambda c: c.put(f"/api/orders/{order_id}/checkout", headers=headers, json=body)
        )
        assert response.status_code == 200, response.text
        assert len(hw.to(COUNTER)) == 1
        assert lag < self.BUDGET, (
            f"rasterising a tall receipt blocked the event loop for {lag:.2f}s "
            f"(request {elapsed:.2f}s)"
        )
