"""Phase 2 - Frontend QA: clickability, dead buttons, stuck-disabled recovery, live sync.

Real headless Chromium against an ephemeral FastAPI server that uses a fresh temporary
SQLite database (never a repo ``*.db``).  The server is started through a tiny launcher
that mocks ``win32print`` and LAN (port 9100) printing *before* the app is imported, so a
UI print trigger can never hang on missing hardware.

Zero-tolerance gate (see :class:`Gate`): every page fails the test on any ``console.error``,
uncaught ``pageerror``, failing (4xx/5xx) static asset, or broken text (``NaN``,
``undefined``, ``[object Object]``).  The only exceptions are tests that *inject* a fault on
purpose (``page.route`` 4xx/5xx); those whitelist the exact console noise that fault makes.

No test ever uses ``force=True``: Playwright's actionability checks (visible, stable,
enabled, **receives pointer events**) are the clickability oracle.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import textwrap
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

pytest.importorskip("playwright")
from playwright.sync_api import expect  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

REPO = Path(__file__).resolve().parents[1]

VIEWPORTS = {
    "desktop": {"viewport": {"width": 1440, "height": 900}},
    "mobile": {
        "viewport": {"width": 390, "height": 844},
        "is_mobile": True,
        "has_touch": True,
        "device_scale_factor": 2,
    },
}
VP = pytest.mark.parametrize("vp", ["desktop", "mobile"])

PINS = {"waiter": "1111", "cashier": "2222"}
ADMIN_USER, ADMIN_PASS = "qa-admin", "admin-pass-1"
ROOT_USER, ROOT_PASS = "root", "root123"

BROKEN_TEXT = re.compile(r"(?<![\w-])(NaN|undefined|\[object Object\])(?![\w-])")
# A snake_case word in *visible* text is an i18n key that was never translated.
RAW_I18N_KEY = re.compile(r"(?<![\w@./-])([a-z]{2,}(?:_[a-z]{2,})+)(?![\w@./-])")
# Console noise the *browser* itself emits for an HTTP error response we injected on purpose.
FAULT_NOISE = (r"Failed to load resource", r"Simulated", r"Table is not available", r"Failed to fetch")
STATIC_EXT = (".js", ".css", ".html", ".png", ".jpg", ".jpeg", ".svg", ".ico", ".woff", ".woff2")

LAUNCHER = textwrap.dedent(
    '''
    """Test-only launcher: mock USB/LAN printers BEFORE the app is imported."""
    import socket
    import sys
    import types

    fake = types.ModuleType("win32print")
    for _name in ("OpenPrinter", "StartDocPrinter", "StartPagePrinter", "EndPagePrinter",
                  "EndDocPrinter", "ClosePrinter"):
        setattr(fake, _name, lambda *a, **k: 1)
    fake.WritePrinter = lambda handle, payload: len(payload)
    fake.EnumPrinters = lambda *a, **k: []
    fake.PRINTER_ENUM_LOCAL = 2
    fake.PRINTER_ENUM_CONNECTIONS = 4
    sys.modules["win32print"] = fake


    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def sendall(self, payload):
            return None

        def recv(self, n=0):
            return b""

        def settimeout(self, *a):
            return None

        def shutdown(self, *a):
            return None

        def close(self):
            return None


    _real_create_connection = socket.create_connection


    def _guarded(address, *args, **kwargs):
        if int(address[1]) == 9100:  # LAN ESC/POS printers never touch the network
            return _Conn()
        return _real_create_connection(address, *args, **kwargs)


    socket.create_connection = _guarded

    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    '''
)


# --------------------------------------------------------------------------------------
# Server + browser fixtures
# --------------------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _repo_db_snapshot() -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for pattern in ("*.db", "*.sqlite", "*.sqlite3"):
        for p in REPO.glob(pattern):
            st = p.stat()
            out[p.name] = (st.st_size, int(st.st_mtime_ns))
    return out


class Srv:
    """Handle to the isolated server: base URL, API helpers and seeded ids."""

    def __init__(self, base: str, root_token: str, seed: dict):
        self.base = base
        self.root_token = root_token
        self.seed = seed
        self._n = 0

    # -- plain API ------------------------------------------------------------------
    def api(self, method: str, path: str, token: str | None = None, **kw) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token or self.root_token}"}
        return httpx.request(method, f"{self.base}{path}", headers=headers, timeout=20.0, **kw)

    def uid(self, prefix: str = "") -> str:
        self._n += 1
        return f"{prefix}{self._n}{uuid.uuid4().hex[:3]}"

    def login(self, who: str) -> tuple[str, dict]:
        """API login (also used to inject a session into a browser context)."""
        dev = f"qa-{who}-{uuid.uuid4().hex[:6]}"
        if who == "admin":
            res = httpx.post(
                f"{self.base}/api/auth/login",
                json={"username": ADMIN_USER, "password": ADMIN_PASS, "device_id": dev},
                timeout=20.0,
            )
        else:
            res = httpx.post(
                f"{self.base}/api/auth/login-pin",
                json={"pin_code": PINS[who], "device_id": dev},
                timeout=20.0,
            )
        assert res.status_code == 200, res.text
        body = res.json()
        return body["access_token"], body["user"]

    # -- data builders ----------------------------------------------------------------
    def fresh_table(self, zone: str = "main") -> dict:
        name = self.uid("Q")
        res = self.api("POST", "/api/tables", json={"name": name, "zone_id": self.seed["zones"][zone]})
        assert res.status_code == 200, res.text
        return {"id": res.json()["id"], "name": name}

    def fresh_item(
        self,
        name: str | None = None,
        price: int = 700,
        *,
        stock: int | None = None,
        category: str = "mains",
        modifiers: list | None = None,
    ) -> dict:
        name = name or self.uid("Item")
        body = {
            "name": name,
            "price": price,
            "category_id": self.seed["categories"][category],
            "is_available": True,
            "modifiers_config": modifiers or [],
        }
        if stock is not None:
            body.update({"track_stock": True, "stock_qty": stock})
        res = self.api("POST", "/api/menu-items/", json=body)
        assert res.status_code == 200, res.text
        return {"id": res.json()["id"], "name": name, "price": price}

    def submit(self, table_id: int, items: list[tuple[int, int]]) -> dict:
        payload = {
            "table_id": table_id,
            "order_type": "dine_in",
            "items": [
                {"menu_item_id": mid, "quantity": q, "is_takeaway": False, "selected_modifiers": []}
                for mid, q in items
            ],
        }
        res = self.api("POST", "/api/orders/submit", json=payload)
        assert res.status_code == 200, res.text
        return res.json()

    def table_status(self, table_id: int) -> str:
        for zone in self.api("GET", "/api/tables/status").json():
            for t in zone["tables"]:
                if t["id"] == table_id:
                    return str(t["status"]).lower()
        raise AssertionError(f"table {table_id} not found")

    def item(self, item_id: int) -> dict:
        for m in self.api("GET", "/api/menu-items/").json():
            if m["id"] == item_id:
                return m
        raise AssertionError(f"item {item_id} not found")

    def active_orders(self, table_id: int) -> list[dict]:
        res = self.api("GET", f"/api/orders/active-by-table/{table_id}")
        assert res.status_code == 200, res.text
        data = res.json()
        return data if isinstance(data, list) else ([data] if data else [])

    def order_details(self, order_id: int) -> dict:
        res = self.api("GET", f"/api/orders/{order_id}/details")
        assert res.status_code == 200, res.text
        return res.json()


@pytest.fixture(scope="module")
def ui_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("ui-click-sync")
    db_path = root / "ui_click_sync.db"
    print_dir = root / "print"
    print_dir.mkdir()
    launcher = root / "launch_server.py"
    launcher.write_text(LAUNCHER)
    port = _free_port()
    env = os.environ.copy()
    env.update(
        DATABASE_URL=f"sqlite:///{db_path}",
        KITCHEN_PRINT_OUTPUT_DIR=str(print_dir),
        PRINTER_BACKEND="file",
        PRINTER_RENDER_MODE="text",
        PYTHONPATH=str(REPO),
    )
    for route in ("FOOD", "DRINKS", "CASHIER", "BAR"):
        env.pop(f"PRINTER_{route}_HOST", None)
    env.pop("PORT", None)
    before = _repo_db_snapshot()

    proc = subprocess.Popen(
        [sys.executable, str(launcher), str(port)],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 40
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"server exited early: {out}")
        try:
            if httpx.get(f"{base}/api/setup/status", timeout=1.0).status_code == 200:
                break
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError(f"server did not become ready: {last}")

    root_token, seed = _seed_shop(base)
    yield Srv(base, root_token, seed)

    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    assert _repo_db_snapshot() == before, "a repo *.db file was touched by the UI suite"
    assert db_path.exists()  # data lives only in the temp dir


def _seed_shop(base: str) -> tuple[str, dict]:
    with httpx.Client(base_url=base, timeout=20.0) as c:
        assert c.get("/api/setup/status").json().get("needs_setup") is True
        res = c.post("/api/setup/root", json={"username": ROOT_USER, "password": ROOT_PASS})
        assert res.status_code == 200, res.text
        token = res.json()["access_token"]
        H = {"Authorization": f"Bearer {token}"}

        res = c.post("/api/root/admins", headers=H, json={"username": ADMIN_USER, "password": ADMIN_PASS})
        assert res.status_code == 200, res.text
        for username, role in (("waiter-qa", "waiter"), ("cashier-qa", "cashier")):
            res = c.post(
                "/api/admin/users",
                headers=H,
                json={"username": username, "role": role, "pin_code": PINS[role]},
            )
            assert res.status_code in (200, 201), res.text

        zones, tables = {}, {}
        for key, zname, tnames in (("main", "Main Hall", ["A1", "A2", "A3"]), ("patio", "Patio", ["P1", "P2"])):
            zr = c.post("/api/zones", headers=H, json={"name": zname})
            assert zr.status_code == 200, zr.text
            zones[key] = zr.json()["id"]
            for tname in tnames:
                tr = c.post("/api/tables", headers=H, json={"name": tname, "zone_id": zones[key]})
                assert tr.status_code == 200, tr.text
                tables[tname] = tr.json()["id"]

        cats = {}
        for key, name, route in (("mains", "Mains", "food"), ("drinks", "Drinks", "drinks")):
            cr = c.post("/api/categories/", headers=H, json={"name": name, "printer_route": route})
            assert cr.status_code == 200, cr.text
            cats[key] = cr.json()["id"]

        def item(name, price, cat, **extra):
            body = {
                "name": name,
                "price": price,
                "category_id": cats[cat],
                "is_available": True,
                "modifiers_config": [],
                **extra,
            }
            ir = c.post("/api/menu-items/", headers=H, json=body)
            assert ir.status_code == 200, ir.text
            return ir.json()["id"]

        items = {
            "dish": item(
                "Demo Dish",
                1000,
                "mains",
                modifiers_config=[
                    {
                        "group": "Extras",
                        "is_required": False,
                        "options": [{"name": "Egg", "price": 200}, {"name": "Cheese", "price": 300}],
                    }
                ],
            ),
            "salad": item(
                "Spicy Salad",
                800,
                "mains",
                modifiers_config=[
                    {
                        "group": "Spice",
                        "is_required": True,
                        "options": [{"name": "Mild", "price": 0}, {"name": "Hot", "price": 100}],
                    }
                ],
            ),
            "drink": item("Demo Drink", 500, "drinks"),
            "limited": item("Limited Stock", 300, "mains", track_stock=True, stock_qty=3),
        }
        return token, {"zones": zones, "tables": tables, "categories": cats, "items": items}


@pytest.fixture(scope="module")
def browser_module():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


# --------------------------------------------------------------------------------------
# Zero-tolerance gate + page helpers
# --------------------------------------------------------------------------------------


class Gate:
    """Collects browser errors; ``check()`` raises on the first problem (call it often)."""

    def __init__(self, page, allow: tuple[str, ...] = ()):
        self.page = page
        self.allow = [re.compile(a) for a in allow]
        self.errors: list[str] = []
        page.on("pageerror", lambda exc: self.errors.append(f"pageerror: {exc}"))
        page.on("console", self._on_console)
        page.on("response", self._on_response)

    def _on_console(self, msg):
        if msg.type != "error":
            return
        text = msg.text
        if any(p.search(text) for p in self.allow):
            return
        self.errors.append(f"console.error: {text}")

    def _on_response(self, resp):
        try:
            path = resp.url.split("?", 1)[0]
            is_static = path.endswith(STATIC_EXT) or "/static/" in path
            if resp.status >= 400 and is_static:
                self.errors.append(f"asset {resp.status}: {resp.url}")
        except Exception:  # noqa: BLE001
            pass

    def check(self, where: str = "") -> None:
        if self.errors:
            pytest.fail(f"[gate{(' @ ' + where) if where else ''}] " + " | ".join(self.errors[:5]), pytrace=False)
        try:
            body = self.page.locator("body").inner_text(timeout=5000)
            values = self.page.evaluate(
                "() => Array.from(document.querySelectorAll('input,textarea,select'))"
                ".map(e => e.value).filter(Boolean).join('\\n')"
            )
        except Exception:  # noqa: BLE001 - mid-navigation
            return
        for blob, label in ((body, "text"), (values, "field value")):
            m = BROKEN_TEXT.search(blob or "")
            if not m and label == "text":
                m = RAW_I18N_KEY.search(blob or "")  # e.g. "walk_in_takeaway" leaked as UI text
            if m:
                ctx = (blob or "")[max(0, m.start() - 40) : m.end() + 40].replace("\n", " ")
                pytest.fail(f"[gate{(' @ ' + where) if where else ''}] broken {label} {m.group(1)!r}: ...{ctx}...", pytrace=False)


@contextmanager
def session(browser, srv: Srv, vp: str, who: str | None, path: str | None, allow: tuple[str, ...] = ()):
    ctx = browser.new_context(**VIEWPORTS[vp])
    ctx.set_default_timeout(8000)
    if who:
        token, user = srv.login(who)
        ctx.add_init_script(
            f"localStorage.setItem('pos_token', {json.dumps(token)});"
            f"localStorage.setItem('pos_user', {json.dumps(json.dumps(user))});"
        )
    page = ctx.new_page()
    gate = Gate(page, allow)
    try:
        if path:
            page.goto(f"{srv.base}{path}", wait_until="domcontentloaded")
        yield page, gate
        gate.check("end of test")
    finally:
        ctx.close()


def click(gate: Gate, locator, label: str = "") -> None:
    """Normal user click (never force) + immediate gate check."""
    try:
        locator.click(timeout=8000)
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"UNCLICKABLE {label or locator}: {str(exc).splitlines()[0]}\n{exc}", pytrace=False)
    gate.check(f"after click {label}")


def money(text: str) -> int:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else 0


def h_overflow(page) -> tuple[int, int]:
    return tuple(  # type: ignore[return-value]
        page.evaluate("() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]")
    )


def assert_no_h_overflow(page, where: str) -> None:
    sw, cw = h_overflow(page)
    assert sw <= cw, f"[{where}] horizontal overflow: scrollWidth={sw} > clientWidth={cw}"


def blockers(page) -> list[str]:
    """Visible, pointer-active, position:fixed elements that cover most of the viewport."""
    return page.evaluate(
        """() => {
          const vw = innerWidth, vh = innerHeight, out = [];
          for (const el of document.querySelectorAll('body *')) {
            const cs = getComputedStyle(el);
            if (cs.position !== 'fixed') continue;
            if (cs.display === 'none' || cs.visibility === 'hidden') continue;
            if (parseFloat(cs.opacity) === 0 || cs.pointerEvents === 'none') continue;
            const r = el.getBoundingClientRect();
            const w = Math.min(r.right, vw) - Math.max(r.left, 0);
            const h = Math.min(r.bottom, vh) - Math.max(r.top, 0);
            if (w > 0 && h > 0 && (w * h) >= 0.5 * vw * vh) out.push(el.id || el.className);
          }
          return out;
        }"""
    )


def assert_no_overlay(page, where: str) -> None:
    """Closing animations (slide-out drawers) may take a moment; a *lingering* overlay never goes."""
    deadline = time.time() + 2.0
    left = blockers(page)
    while left and time.time() < deadline:
        page.wait_for_timeout(100)
        left = blockers(page)
    assert not left, f"[{where}] lingering full-screen overlay: {left}"


def assert_topmost(locator, where: str) -> None:
    """Scroll to the very bottom edge of the viewport and verify nothing covers the element."""
    ok = locator.evaluate(
        """el => {
          el.scrollIntoView({block: 'end', inline: 'nearest'});
          const r = el.getBoundingClientRect();
          const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
          return !!t && (t === el || el.contains(t) || t.contains(el));
        }"""
    )
    assert ok, f"[{where}] element is covered by another element when scrolled to the bottom edge"


# --------------------------------------------------------------------------------------
# Waiter helpers
# --------------------------------------------------------------------------------------


def wait_waiter_ready(page) -> None:
    page.wait_for_selector("#menu-grid [data-menu-card-id]")
    page.wait_for_selector("#table-cards .table-card")


def select_table(page, gate: Gate, table_id: int) -> None:
    click(gate, page.locator(f'#table-cards .table-card[data-table-id="{table_id}"]'), f"table {table_id}")
    expect(page.locator("#cart-context-title")).not_to_have_text(re.compile("No Active Order"))


def waiter_add_item(page, gate: Gate, item_id: int, *, extra_plus: int = 0) -> None:
    click(gate, page.locator(f'#menu-grid .add-to-cart-btn[data-id="{item_id}"]'), f"add item {item_id}")
    expect(page.locator("#modifier-modal")).to_be_visible()
    for _ in range(extra_plus):
        click(gate, page.locator("#modifier-modal-qty-plus"), "modal qty +")
    click(gate, page.locator("#modifier-modal-add"), "modal Add")
    expect(page.locator("#modifier-modal")).to_be_hidden()


def card_state(page, table_id: int, *, cashier: bool = False) -> tuple[str, str]:
    sel = (
        f'#cashier-tables-grid .cashier-table-card[data-cashier-table-id="{table_id}"]'
        if cashier
        else f'#table-cards .table-card[data-table-id="{table_id}"]'
    )
    loc = page.locator(sel)
    return (loc.get_attribute("class") or ""), (loc.inner_text() or "")


def expect_table_occupied(page, table_id: int, *, cashier: bool = False, timeout: int = 3000) -> None:
    sel = (
        f'#cashier-tables-grid .cashier-table-card[data-cashier-table-id="{table_id}"]'
        if cashier
        else f'#table-cards .table-card[data-table-id="{table_id}"]'
    )
    expect(page.locator(sel)).to_contain_text("Occupied", timeout=timeout)
    expect(page.locator(sel)).to_have_class(re.compile("bg-red-"), timeout=timeout)


def expect_table_free(page, table_id: int, *, cashier: bool = False, timeout: int = 3000) -> None:
    sel = (
        f'#cashier-tables-grid .cashier-table-card[data-cashier-table-id="{table_id}"]'
        if cashier
        else f'#table-cards .table-card[data-table-id="{table_id}"]'
    )
    expect(page.locator(sel)).to_contain_text("Free", timeout=timeout)
    expect(page.locator(sel)).to_have_class(re.compile("bg-green-"), timeout=timeout)


def wait_cashier_ready(page) -> None:
    page.wait_for_selector("#cashier-tables-grid .cashier-table-card")


def open_cashier_bill(page, gate: Gate, table_id: int) -> None:
    click(
        gate,
        page.locator(f'#cashier-tables-grid .cashier-table-card[data-cashier-table-id="{table_id}"]'),
        f"cashier table {table_id}",
    )
    expect(page.locator("#receipt-container")).to_be_visible()


def wait_menu_rows(page) -> None:
    page.wait_for_selector("#menu-items-list tr[data-menu-category-id]")


# ======================================================================================
# 0. Smoke: every page loads clean (both viewports)
# ======================================================================================


@VP
def test_00_server_is_isolated_and_printers_are_mocked(ui_server, vp):
    health = ui_server.api("GET", "/api/printers/health")
    assert health.status_code == 200, health.text
    assert health.json().get("backend") == "file"
    assert "qa-" not in str(REPO / "pos.db")  # sanity: we are not pointing at the dev DB


@VP
def test_00_all_pages_load_clean(browser_module, ui_server, vp):
    with session(browser_module, ui_server, vp, None, None) as (page, gate):
        for path in ("/login", "/pin-login"):
            page.goto(f"{ui_server.base}{path}", wait_until="domcontentloaded")
            page.wait_for_load_state("networkidle")
            gate.check(path)
            if vp == "mobile":
                assert_no_h_overflow(page, path)
    for who, paths in (
        ("waiter", ["/waiter", "/table-dashboard"]),
        ("cashier", ["/counter?tab=cashier", "/order-history"]),
        ("admin", ["/counter", "/table-dashboard", "/order-history"]),
    ):
        with session(browser_module, ui_server, vp, who, None) as (page, gate):
            for path in paths:
                page.goto(f"{ui_server.base}{path}", wait_until="domcontentloaded")
                page.wait_for_load_state("networkidle")
                gate.check(f"{who} {path}")
                if vp == "mobile":
                    assert_no_h_overflow(page, f"{who} {path}")


# ======================================================================================
# 1. Clickability & overlay interception sweep
# ======================================================================================


@VP
def test_01_login_pin_pad_clickable(browser_module, ui_server, vp):
    # A wrong PIN legitimately makes the browser log a 401 console error -> whitelist only that.
    with session(
        browser_module, ui_server, vp, None, "/pin-login", allow=(r"Failed to load resource.*401",)
    ) as (page, gate):
        page.wait_for_selector("button.numpad-btn")
        if vp == "mobile":
            assert_no_h_overflow(page, "pin-login")
            assert_topmost(page.locator('button.numpad-btn[data-digit="0"]'), "pin 0 (bottom row)")
            assert_topmost(page.locator("#btn-back"), "pin backspace")
        for digit in "123456789":
            click(gate, page.locator(f'button.numpad-btn[data-digit="{digit}"]'), f"digit {digit}")
            click(gate, page.locator("#btn-clear"), "clear")
        # backspace + clear really edit the PIN (dots)
        click(gate, page.locator('button.numpad-btn[data-digit="1"]'), "1")
        click(gate, page.locator('button.numpad-btn[data-digit="2"]'), "2")
        filled = lambda: page.locator("#pin-dots .pin-dot.bg-slate-500").count()  # noqa: E731
        assert filled() == 2
        click(gate, page.locator("#btn-back"), "backspace")
        assert filled() == 1
        click(gate, page.locator("#btn-clear"), "clear")
        assert filled() == 0
        # wrong PIN -> visible error, pad stays usable (not stuck busy)
        for digit in "9999":
            click(gate, page.locator(f'button.numpad-btn[data-digit="{digit}"]'), f"wrong {digit}")
        expect(page.locator("#pin-error")).to_be_visible()
        expect(page.locator("#pin-dots")).not_to_have_attribute("aria-busy", "true")
        assert filled() == 0
        # correct PIN works afterwards
        for digit in PINS["waiter"]:
            click(gate, page.locator(f'button.numpad-btn[data-digit="{digit}"]'), f"pin {digit}")
        page.wait_for_url(re.compile(r"/waiter"), timeout=10000)


def test_01_login_password_form_admin(browser_module, ui_server):
    with session(browser_module, ui_server, "desktop", None, "/login") as (page, gate):
        page.fill("#username", ADMIN_USER)
        page.fill("#password", ADMIN_PASS)
        click(gate, page.locator("#login-submit"), "login submit")
        page.wait_for_url(re.compile(r"/counter"), timeout=10000)


@VP
def test_01_waiter_clickability_sweep(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    occupied = srv.fresh_table()
    free = srv.fresh_table()
    srv.submit(occupied["id"], [(seed["items"]["drink"], 1)])
    dish = seed["items"]["dish"]

    with session(browser_module, srv, vp, "waiter", "/waiter") as (page, gate):
        wait_waiter_ready(page)
        gate.check("waiter loaded")
        if vp == "mobile":
            assert_no_h_overflow(page, "waiter initial")

        # Menu categories: every tab, twice, active highlight follows the click.
        tabs = page.locator("#category-tabs .category-tab")
        for _round in range(2):
            for i in range(tabs.count()):
                click(gate, tabs.nth(i), f"category tab {i}")
                expect(page.locator("#category-tabs .category-tab").nth(i)).to_have_class(re.compile("bg-blue-600"))
        click(gate, page.locator('#category-tabs .category-tab[data-category-id=""]'), "category All")

        # Zones: each tab twice, takeaway view and back.
        zones = page.locator("#zone-tabs .zone-tab")
        for _round in range(2):
            for i in range(zones.count()):
                click(gate, zones.nth(i), f"zone tab {i}")
        click(gate, page.locator('#zone-tabs .zone-tab[data-zone-id=""]'), "zone All")

        # Clicking a menu item with no order context must warn, not open a modal.
        click(gate, page.locator(f'#menu-grid .add-to-cart-btn[data-id="{dish}"]'), "add (no context)")
        expect(page.locator("#modifier-modal")).to_be_hidden()
        expect(page.locator("#toast-container")).to_contain_text(re.compile("Table|table"))

        select_table(page, gate, free["id"])

        # Modifier modal: open/close every way, twice, then use the underlying UI normally.
        for _round in range(2):
            click(gate, page.locator(f'#menu-grid .add-to-cart-btn[data-id="{dish}"]'), "open modal (+)")
            expect(page.locator("#modifier-modal")).to_be_visible()
            if vp == "mobile":
                assert_no_h_overflow(page, "modifier modal open")
                assert_topmost(page.locator("#modifier-modal-add"), "modal Add button")
                assert_topmost(page.locator("#modifier-modal-cancel"), "modal Cancel button")
            click(gate, page.locator("#modifier-modal-close"), "modal X")
            expect(page.locator("#modifier-modal")).to_be_hidden()
            click(gate, page.locator(f'#menu-grid [data-menu-card-id="{dish}"] span.font-medium'), "open modal (card)")
            expect(page.locator("#modifier-modal")).to_be_visible()
            click(gate, page.locator("#modifier-modal-cancel"), "modal Cancel")
            expect(page.locator("#modifier-modal")).to_be_hidden()
            assert_no_overlay(page, "after modifier modal closed")
            # underlying buttons must be clickable again
            click(gate, page.locator('#category-tabs .category-tab[data-category-id=""]'), "tab after modal")
            click(gate, page.locator("#btn-change-table"), "change table after modal")

        # Required add-on group is enforced and recoverable.
        salad = seed["items"]["salad"]
        click(gate, page.locator(f'#menu-grid .add-to-cart-btn[data-id="{salad}"]'), "open salad modal")
        expect(page.locator("#modifier-modal")).to_be_visible()
        click(gate, page.locator("#modifier-modal-add"), "Add without required choice")
        expect(page.locator("#modifier-modal")).to_be_visible()  # blocked, still open
        click(gate, page.locator('#modifier-modal-groups input[type="radio"]').first, "required radio")
        click(gate, page.locator("#modifier-modal-add"), "Add with required choice")
        expect(page.locator("#modifier-modal")).to_be_hidden()
        assert page.locator("#cart-list li").count() == 1

        # Cart: qty +/-, remove, clear.
        before = money(page.locator("#cart-grand-total").inner_text())
        assert before == 800, before
        click(gate, page.locator('#cart-list .cart-qty-btn[data-cart-qty-delta="1"]').first, "cart +")
        expect(page.locator("#cart-grand-total")).to_have_text(re.compile("1,?600"))
        click(gate, page.locator('#cart-list .cart-qty-btn[data-cart-qty-delta="-1"]').first, "cart -")
        click(gate, page.locator('#cart-list .cart-qty-btn[data-cart-qty-delta="-1"]').first, "cart - (remove)")
        expect(page.locator("#cart-list")).to_contain_text("empty", ignore_case=True)
        expect(page.locator("#submit-order")).to_be_disabled()
        waiter_add_item(page, gate, dish)
        click(gate, page.locator("#cart-clear-context"), "clear context")
        expect(page.locator("#cart-context-title")).to_contain_text("No Active Order")

        # Walk-in takeaway modal: open/close each way, twice, underlying still clickable.
        for closer in ("#takeaway-modal-close", "#takeaway-modal-cancel"):
            click(gate, page.locator("#btn-walk-in-takeaway"), "walk-in takeaway")
            expect(page.locator("#takeaway-modal")).to_be_visible()
            click(gate, page.locator(closer), f"takeaway {closer}")
            expect(page.locator("#takeaway-modal")).to_be_hidden()
            assert_no_overlay(page, "after takeaway modal closed")
            click(gate, page.locator('#zone-tabs .zone-tab[data-zone-id=""]'), "zone after takeaway modal")
        click(gate, page.locator("#btn-walk-in-takeaway"), "walk-in takeaway (confirm)")
        click(gate, page.locator("#takeaway-modal-confirm"), "takeaway confirm")
        expect(page.locator("#takeaway-modal")).to_be_hidden()
        expect(page.locator("#selected-table-label")).to_contain_text("Takeaway")
        click(gate, page.locator("#cart-clear-context"), "clear takeaway context")

        # Occupied table -> details modal: both close buttons, twice; then underlying works.
        for closer in ("#active-order-modal-close", "#waiter-table-details-close"):
            click(gate, page.locator(f'#table-cards .table-card[data-table-id="{occupied["id"]}"]'), "occupied table")
            expect(page.locator("#active-order-modal")).to_be_visible()
            expect(page.locator("#waiter-table-details-content")).to_contain_text("Demo Drink")
            if vp == "mobile":
                assert_no_h_overflow(page, "table details open")
            click(gate, page.locator(closer), f"details {closer}")
            expect(page.locator("#active-order-modal")).to_be_hidden()
            assert_no_overlay(page, "after table details closed")
            select_table(page, gate, free["id"])
            click(gate, page.locator("#cart-clear-context"), "clear after details")
        # "Add More Items" from the details modal activates the table context.
        click(gate, page.locator(f'#table-cards .table-card[data-table-id="{occupied["id"]}"]'), "occupied table")
        click(gate, page.locator("#waiter-table-details-add-more"), "Add More Items")
        expect(page.locator("#active-order-modal")).to_be_hidden()
        expect(page.locator("#cart-context-title")).to_contain_text(occupied["name"])

        if vp == "mobile":
            waiter_add_item(page, gate, dish)
            assert_topmost(page.locator("#submit-order"), "Submit Order (mobile bottom edge)")
            last_card = page.locator("#menu-grid .menu-item-card").last
            assert_topmost(last_card, "last menu card (mobile bottom edge)")
            assert_no_h_overflow(page, "waiter with cart")


@VP
def test_01_counter_admin_clickability_sweep(browser_module, ui_server, vp):
    srv = ui_server
    with session(browser_module, srv, vp, "admin", "/counter") as (page, gate):
        page.wait_for_selector("#tab-dashboard")
        gate.check("counter loaded")
        panels = {
            "#tab-dashboard": "#panel-dashboard",
            "#tab-cashier": "#panel-cashier",
            "#tab-menu": "#panel-menu",
            "#tab-users": "#panel-users",
            "#tab-audit-logs": "#panel-audit-logs",
            "#tab-tables": "#panel-tables",
        }
        for _round in range(2):
            for tab, panel in panels.items():
                if not page.locator(tab).is_visible():
                    continue
                click(gate, page.locator(tab), tab)
                expect(page.locator(panel)).to_be_visible()
                if vp == "mobile":
                    assert_no_h_overflow(page, f"admin {tab}")
        # Dashboard sub-tabs
        click(gate, page.locator("#tab-dashboard"), "#tab-dashboard")
        subtabs = page.locator("[data-dashboard-tab-btn]")
        for _round in range(2):
            for i in range(subtabs.count()):
                if not subtabs.nth(i).is_visible():
                    continue
                key = subtabs.nth(i).get_attribute("data-dashboard-tab-btn")
                click(gate, subtabs.nth(i), f"subtab {key}")
                expect(page.locator(f'[data-dashboard-tab-content="{key}"]')).to_be_visible()
                if vp == "mobile":
                    assert_no_h_overflow(page, f"dashboard subtab {key}")

        # Menu management: category edit modal + printer modal open/close twice, then use the page.
        click(gate, page.locator("#tab-menu"), "menu tab")
        wait_menu_rows(page)
        for _round in range(2):
            click(gate, page.locator("[data-edit-category-id]").first, "category Edit")
            expect(page.locator("#category-edit-modal")).to_be_visible()
            click(gate, page.locator("#category-edit-cancel"), "category modal cancel")
            expect(page.locator("#category-edit-modal")).to_be_hidden()
            assert_no_overlay(page, "after category modal closed")
            click(gate, page.locator("#btn-add-printer"), "Add printer")
            expect(page.locator("#printer-modal")).to_be_visible()
            click(gate, page.locator("#printer-modal-cancel"), "printer modal cancel")
            expect(page.locator("#printer-modal")).to_be_hidden()
            assert_no_overlay(page, "after printer modal closed")
            click(gate, page.locator(".menu-category-tab").first, "menu category tab after modals")

        # Menu item Edit -> form populated, Cancel resets; repeat; Promote toggles and row stays clickable.
        item = srv.fresh_item(srv.uid("Edit"), 650)
        page.reload(wait_until="domcontentloaded")
        click(gate, page.locator("#tab-menu"), "menu tab")
        wait_menu_rows(page)
        row = page.locator(f'#menu-items-list tr:has([data-edit-menu-item-id="{item["id"]}"])')
        for _round in range(2):
            click(gate, row.locator("[data-edit-menu-item-id]"), "item Edit")
            expect(page.locator("#menu-edit-item-id")).to_have_value(str(item["id"]))
            expect(page.locator("#item-name")).to_have_value(item["name"])
            click(gate, page.locator("#btn-cancel-menu-edit"), "cancel edit")
            expect(page.locator("#menu-edit-item-id")).to_have_value("")
        # actual edit round trip: price changes in the table without reload
        click(gate, row.locator("[data-edit-menu-item-id]"), "item Edit")
        page.fill("#item-price", "777")
        with page.expect_response(lambda r: r.request.method == "PUT" and f"/menu-items/{item['id']}" in r.url) as resp:
            click(gate, page.locator("#btn-submit-menu-item"), "save item")
        assert resp.value.status == 200
        expect(row).to_contain_text("777")
        assert srv.item(item["id"])["price"] == 777
        if vp == "mobile":
            assert_no_h_overflow(page, "menu tab")


@VP
def test_01_cashier_and_table_dashboard_clickability(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    tbl = srv.fresh_table()
    other = srv.fresh_table()
    srv.submit(tbl["id"], [(seed["items"]["dish"], 2)])

    with session(browser_module, srv, vp, "cashier", "/counter?tab=cashier") as (page, gate):
        wait_cashier_ready(page)
        gate.check("cashier loaded")
        if vp == "mobile":
            assert_no_h_overflow(page, "cashier tab")
        # zone tabs twice
        zones = page.locator("#cashier-zone-tabs button")
        for _round in range(2):
            for i in range(zones.count()):
                click(gate, zones.nth(i), f"cashier zone {i}")
        click(gate, page.locator('#cashier-zone-tabs button[data-cashier-zone-id=""]'), "cashier zone All")
        # open bill, switch away and back twice (selection ring / receipt must follow clicks)
        for _round in range(2):
            open_cashier_bill(page, gate, tbl["id"])
            expect(page.locator("#receipt-content")).to_contain_text("Demo Dish")
            # a free table does not break the bill pane
            click(gate, page.locator(f'#cashier-tables-grid [data-cashier-table-id="{other["id"]}"]'), "free table")
        open_cashier_bill(page, gate, tbl["id"])
        if vp == "mobile":
            assert_no_h_overflow(page, "cashier bill open")
            assert_topmost(page.locator("#btn-process-payment"), "Confirm Payment (mobile bottom edge)")
        # payment method toggle buttons are all clickable
        toggles = page.locator("#payment-method-toggle button")
        for i in range(toggles.count()):
            click(gate, toggles.nth(i), f"payment toggle {i}")
        click(gate, toggles.first, "payment toggle back")
        # tabs away and back keep the page usable
        for tab in ("#tab-menu", "#tab-cashier"):
            click(gate, page.locator(tab), tab)
        wait_cashier_ready(page)
        assert_no_overlay(page, "cashier after tab round trip")

    with session(browser_module, srv, vp, "waiter", "/table-dashboard") as (page, gate):
        page.wait_for_selector("#tables-grid .table-card")
        if vp == "mobile":
            assert_no_h_overflow(page, "table-dashboard")
        zones = page.locator("#zone-tabs .zone-tab")
        for _round in range(2):
            for i in range(zones.count()):
                click(gate, zones.nth(i), f"dash zone {i}")
        click(gate, page.locator('#zone-tabs .zone-tab[data-zone-id=""]'), "dash zone All")
        card = page.locator(f'#tables-grid .table-card[data-table-id="{tbl["id"]}"]')
        for closer in ("#btn-close-sidebar", "#order-sidebar-backdrop", "#btn-close-sidebar"):
            click(gate, card, "occupied dashboard table")
            expect(page.locator("#order-sidebar")).not_to_have_class(re.compile("translate-x-full"))
            expect(page.locator("#sidebar-content")).to_contain_text("Demo Dish")
            if vp == "mobile":
                assert_no_h_overflow(page, "dashboard sidebar open")
            click(gate, page.locator(closer), f"dashboard {closer}")
            expect(page.locator("#order-sidebar")).to_have_class(re.compile("translate-x-full"))
            assert_no_overlay(page, "after dashboard sidebar closed")
            click(gate, page.locator("#btn-refresh-grid"), "refresh grid")


# ======================================================================================
# 2. Post-render dead-button check (controls created AFTER a dynamic re-render)
# ======================================================================================


@VP
def test_02_waiter_controls_alive_after_rerender(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    free = srv.fresh_table()
    drink = seed["items"]["drink"]

    with session(browser_module, srv, vp, "waiter", "/waiter") as (page, gate):
        wait_waiter_ready(page)
        select_table(page, gate, free["id"])

        # Re-render #1: category switch rebuilds the grid; the NEW '+' buttons must work.
        click(gate, page.locator('#category-tabs .category-tab', has_text="Drinks"), "Drinks tab")
        expect(page.locator(f'#menu-grid .add-to-cart-btn[data-id="{drink}"]')).to_be_visible()
        assert page.locator("#menu-grid [data-menu-card-id]").count() >= 1
        waiter_add_item(page, gate, drink)
        assert page.locator("#cart-list li").count() == 1

        # Re-render #2: cart is rebuilt on every change; new +/- buttons must work repeatedly.
        for expected in (2, 3):
            click(gate, page.locator('#cart-list .cart-qty-btn[data-cart-qty-delta="1"]').first, "cart +")
            expect(page.locator("#cart-list li").first).to_contain_text(re.compile(rf"\b{expected}\b"))
        assert money(page.locator("#cart-grand-total").inner_text()) == 3 * 500
        click(gate, page.locator('#cart-list .cart-qty-btn[data-cart-qty-delta="-1"]').first, "cart -")
        assert money(page.locator("#cart-grand-total").inner_text()) == 2 * 500

        # Re-render #3: live WS push of a NEW menu item -> its card must be clickable.
        new_item = srv.fresh_item(srv.uid("Live"), 640, category="drinks")
        new_btn = page.locator(f'#menu-grid .add-to-cart-btn[data-id="{new_item["id"]}"]')
        expect(new_btn).to_be_visible(timeout=4000)
        click(gate, new_btn, "WS-created item +")
        expect(page.locator("#modifier-modal-title")).to_have_text(new_item["name"])
        click(gate, page.locator("#modifier-modal-cancel"), "modal cancel")

        # Re-render #4: live price edit re-renders the grid AND the cart; buttons keep working.
        res = srv.api(
            "PUT",
            f"/api/menu-items/{new_item['id']}",
            json={
                "name": new_item["name"],
                "price": 650,
                "category_id": seed["categories"]["drinks"],
                "is_available": True,
                "modifiers_config": [],
            },
        )
        assert res.status_code == 200, res.text
        expect(page.locator(f'#menu-grid [data-menu-card-id="{new_item["id"]}"]')).to_contain_text("650", timeout=4000)
        click(gate, page.locator(f'#menu-grid .add-to-cart-btn[data-id="{new_item["id"]}"]'), "re-rendered +")
        expect(page.locator("#modifier-modal-base-price")).to_contain_text("650")
        click(gate, page.locator("#modifier-modal-add"), "modal add")
        assert page.locator("#cart-list li").count() == 2

        # Re-render #5: live NEW table -> clickable card -> becomes the order context.
        new_table = srv.fresh_table()
        card = page.locator(f'#table-cards .table-card[data-table-id="{new_table["id"]}"]')
        expect(card).to_be_visible(timeout=4000)
        click(gate, card, "WS-created table")
        expect(page.locator("#cart-context-title")).to_contain_text(new_table["name"])

        # Re-render #6: live availability toggle disables + re-enables the real button.
        srv.api("PATCH", f"/api/menu-items/{new_item['id']}/availability", json={"is_available": False})
        expect(page.locator(f'#menu-grid .add-to-cart-btn[data-id="{new_item["id"]}"]')).to_be_disabled(timeout=4000)
        srv.api("PATCH", f"/api/menu-items/{new_item['id']}/availability", json={"is_available": True})
        again = page.locator(f'#menu-grid .add-to-cart-btn[data-id="{new_item["id"]}"]')
        expect(again).to_be_enabled(timeout=4000)
        click(gate, again, "re-enabled +")
        expect(page.locator("#modifier-modal")).to_be_visible()
        click(gate, page.locator("#modifier-modal-cancel"), "modal cancel")


@VP
def test_02_admin_menu_controls_alive_after_rerender(browser_module, ui_server, vp):
    srv = ui_server
    a = srv.fresh_item(srv.uid("Dead"), 410)
    b = srv.fresh_item(srv.uid("Dead"), 420, stock=5)

    with session(browser_module, srv, vp, "admin", "/counter") as (page, gate):
        click(gate, page.locator("#tab-menu"), "menu tab")
        wait_menu_rows(page)
        row_a = page.locator(f'#menu-items-list tr:has([data-edit-menu-item-id="{a["id"]}"])')

        # Promote re-renders the whole table; the NEW buttons (Edit, Disable, Promote) must be alive.
        with page.expect_response(lambda r: "toggle-promoted" in r.url and r.request.method == "PUT") as resp:
            click(gate, row_a.locator("[data-toggle-promoted-id]"), "Promote")
        assert resp.value.status == 200
        expect(row_a.locator("[data-toggle-promoted-id]")).to_have_text("Unpromote")
        click(gate, row_a.locator("[data-edit-menu-item-id]"), "Edit after re-render")
        expect(page.locator("#menu-edit-item-id")).to_have_value(str(a["id"]))
        click(gate, page.locator("#btn-cancel-menu-edit"), "cancel edit")

        with page.expect_response(lambda r: f"/menu-items/{a['id']}/availability" in r.url) as resp:
            click(gate, row_a.locator("[data-toggle-availability-id]"), "Disable")
        assert resp.value.status == 200
        expect(row_a.locator("[data-toggle-availability-id]")).to_have_text("Enable")
        expect(row_a).to_contain_text("Sold Out")
        # and the re-rendered Enable button works
        with page.expect_response(lambda r: f"/menu-items/{a['id']}/availability" in r.url) as resp:
            click(gate, row_a.locator("[data-toggle-availability-id]"), "Enable")
        assert resp.value.status == 200
        expect(row_a).to_contain_text("Available")

        # Category tab filter re-renders visibility; rows that come back are still clickable.
        click(gate, page.locator("#menu-category-tabs .menu-category-tab", has_text="Drinks"), "Drinks filter")
        expect(row_a).to_be_hidden()
        click(gate, page.locator("#menu-category-tabs .menu-category-tab", has_text="ALL"), "ALL filter")
        click(gate, row_a.locator("[data-edit-menu-item-id]"), "Edit after filter")
        expect(page.locator("#item-name")).to_have_value(a["name"])
        click(gate, page.locator("#btn-cancel-menu-edit"), "cancel edit")

        # Stock Save on a re-rendered row issues PATCH /stock and the row reflects it.
        row_b = page.locator(f'#menu-items-list tr:has([data-save-stock-qty-id="{b["id"]}"])')
        row_b.locator("[data-stock-qty-input]").fill("9")
        with page.expect_response(lambda r: f"/menu-items/{b['id']}/stock" in r.url) as resp:
            click(gate, row_b.locator("[data-save-stock-qty-id]"), "Save stock")
        assert resp.value.status == 200
        expect(row_b.locator("[data-stock-qty-input]")).to_have_value("9")
        assert srv.item(b["id"])["stock_qty"] == 9

        # A live WS push (another client adds an item) re-renders rows; the new row is alive.
        c = srv.fresh_item(srv.uid("WsRow"), 430)
        row_c = page.locator(f'#menu-items-list tr:has([data-edit-menu-item-id="{c["id"]}"])')
        expect(row_c).to_be_visible(timeout=4000)
        click(gate, row_c.locator("[data-edit-menu-item-id]"), "Edit WS-created row")
        expect(page.locator("#item-name")).to_have_value(c["name"])
        click(gate, page.locator("#btn-cancel-menu-edit"), "cancel edit")
        if vp == "mobile":
            assert_no_h_overflow(page, "menu tab after re-renders")


@VP
def test_02_cashier_controls_alive_after_live_update(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    t1 = srv.fresh_table()
    t2 = srv.fresh_table()
    srv.submit(t1["id"], [(seed["items"]["dish"], 1), (seed["items"]["drink"], 1)])

    with session(browser_module, srv, vp, "cashier", "/counter?tab=cashier") as (page, gate):
        wait_cashier_ready(page)
        open_cashier_bill(page, gate, t1["id"])
        # Cancel one line (re-renders the bill); the remaining line's Cancel button must be alive.
        assert page.locator("[data-cashier-cancel-item-id]").count() == 2
        click(gate, page.locator("[data-cashier-cancel-item-id]").first, "Cancel Item")
        click(gate, page.locator("[data-confirm-ok]"), "confirm cancel")
        expect(page.locator("[data-cashier-cancel-item-id]")).to_have_count(1, timeout=4000)
        expect(page.locator("#receipt-content")).not_to_contain_text("Demo Dish")

        # A live order on another table appears as a NEW card -> opening its bill works.
        srv.submit(t2["id"], [(seed["items"]["drink"], 2)])
        expect_table_occupied(page, t2["id"], cashier=True, timeout=4000)
        open_cashier_bill(page, gate, t2["id"])
        expect(page.locator("#receipt-content")).to_contain_text("Demo Drink")
        expect(page.locator("#checkout-header")).to_contain_text(t2["name"])

        # Pay: amount tendered -> change updates, Confirm issues the checkout request.
        page.fill("#amount-tendered", "5000")
        expect(page.locator("#change-amount")).to_have_text(re.compile("4,?000"))
        with page.expect_response(lambda r: "/checkout-by-table/" in r.url) as resp:
            click(gate, page.locator("#btn-process-payment"), "Confirm Payment")
        assert resp.value.status == 200
        expect_table_free(page, t2["id"], cashier=True, timeout=4000)
        expect(page.locator("#receipt-placeholder")).to_be_visible()


# ======================================================================================
# 3. Stuck-disabled recovery: a failed request must show an error AND re-enable the control
# ======================================================================================


def _fail(status: int, detail: str):
    def handler(route):
        route.fulfill(status=status, content_type="application/json", body=json.dumps({"detail": detail}))

    return handler


def expect_error_toast(page, text: str) -> None:
    expect(page.locator("#toast-container")).to_contain_text(text, timeout=4000)


@VP
def test_03_waiter_submit_failures_reenable_button(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    tbl = srv.fresh_table()
    with session(browser_module, srv, vp, "waiter", "/waiter", allow=FAULT_NOISE) as (page, gate):
        wait_waiter_ready(page)
        select_table(page, gate, tbl["id"])
        waiter_add_item(page, gate, seed["items"]["drink"])
        submit = page.locator("#submit-order")
        expect(submit).to_be_enabled()

        for label, handler, shown in (
            ("500", _fail(500, "Simulated kitchen failure"), "Simulated kitchen failure"),
            ("400", _fail(400, "Table is not available"), "Table is not available"),
            ("network abort", lambda route: route.abort(), "Failed to fetch"),
        ):
            page.route("**/api/orders/submit", handler)
            click(gate, submit, f"Submit ({label})")
            expect_error_toast(page, shown)
            expect(submit).to_be_enabled(timeout=3000)  # not stuck disabled
            assert page.locator("#cart-list li").count() == 1, "cart must survive a failed submit"
            assert srv.table_status(tbl["id"]) == "available", "failed submit must not occupy the table"
            page.unroute("**/api/orders/submit")

        click(gate, submit, "Submit (real)")
        expect_table_occupied(page, tbl["id"])
        expect(page.locator("#cart-list")).to_contain_text("empty", ignore_case=True)
        assert srv.table_status(tbl["id"]) == "occupied"


@VP
def test_03_cashier_payment_failures_reenable_button(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    tbl = srv.fresh_table()
    srv.submit(tbl["id"], [(seed["items"]["dish"], 1)])
    with session(browser_module, srv, vp, "cashier", "/counter?tab=cashier", allow=FAULT_NOISE) as (page, gate):
        wait_cashier_ready(page)
        open_cashier_bill(page, gate, tbl["id"])
        page.fill("#amount-tendered", "5000")
        pay = page.locator("#btn-process-payment")
        for label, handler, shown in (
            ("500", _fail(500, "Simulated payment outage"), "Simulated payment outage"),
            ("400", _fail(400, "Simulated bad amount"), "Simulated bad amount"),
            ("network abort", lambda route: route.abort(), "Payment failed"),
        ):
            page.route("**/api/orders/checkout-by-table/**", handler)
            click(gate, pay, f"Confirm Payment ({label})")
            expect_error_toast(page, shown)
            expect(pay).to_be_enabled(timeout=3000)
            expect(pay).not_to_have_text(re.compile("Processing"))
            expect(page.locator("#receipt-container")).to_be_visible()  # bill still open
            assert srv.table_status(tbl["id"]) == "occupied", "failed payment must not close the table"
            page.unroute("**/api/orders/checkout-by-table/**")
        click(gate, pay, "Confirm Payment (real)")
        expect_table_free(page, tbl["id"], cashier=True)
        assert srv.table_status(tbl["id"]) == "available"


@VP
def test_03_cashier_cancel_item_failure_recovers(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    tbl = srv.fresh_table()
    srv.submit(tbl["id"], [(seed["items"]["dish"], 1), (seed["items"]["drink"], 1)])
    with session(browser_module, srv, vp, "cashier", "/counter?tab=cashier", allow=FAULT_NOISE) as (page, gate):
        wait_cashier_ready(page)
        open_cashier_bill(page, gate, tbl["id"])
        page.route("**/api/orders/*/items/*/status", _fail(500, "Simulated cancel outage"))
        btn = page.locator("[data-cashier-cancel-item-id]").first
        click(gate, btn, "Cancel Item")
        click(gate, page.locator("[data-confirm-ok]"), "confirm")
        expect_error_toast(page, "Simulated cancel outage")
        expect(page.locator("[data-cashier-cancel-item-id]").first).to_be_enabled(timeout=3000)
        assert page.locator("[data-cashier-cancel-item-id]").count() == 2
        page.unroute("**/api/orders/*/items/*/status")
        click(gate, page.locator("[data-cashier-cancel-item-id]").first, "Cancel Item (real)")
        click(gate, page.locator("[data-confirm-ok]"), "confirm")
        expect(page.locator("[data-cashier-cancel-item-id]")).to_have_count(1, timeout=4000)


@VP
def test_03_waiter_served_toggle_failure_recovers(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    tbl = srv.fresh_table()
    srv.submit(tbl["id"], [(seed["items"]["dish"], 1), (seed["items"]["drink"], 1)])
    with session(browser_module, srv, vp, "waiter", "/waiter", allow=FAULT_NOISE) as (page, gate):
        wait_waiter_ready(page)
        click(gate, page.locator(f'#table-cards .table-card[data-table-id="{tbl["id"]}"]'), "occupied table")
        expect(page.locator("#waiter-table-details-content")).to_contain_text("Demo Dish")
        # by design a waiter has NO cancel button on a submitted order (fraud control)
        assert page.locator("[data-cancel-order-item-id]").count() == 0
        page.route("**/api/orders/*/items/*/status", _fail(500, "Simulated status outage"))
        click(gate, page.locator("[data-toggle-served-item-id]").first, "served toggle (failing)")
        expect_error_toast(page, "Simulated status outage")
        expect(page.locator("[data-toggle-served-item-id]").first).to_be_enabled(timeout=3000)
        page.unroute("**/api/orders/*/items/*/status")
        click(gate, page.locator("[data-toggle-served-item-id]").first, "served toggle (real)")
        expect(page.locator("#waiter-table-details-content")).to_contain_text(re.compile("Served|served"))


@VP
def test_03_admin_menu_failures_reenable_controls(browser_module, ui_server, vp):
    srv = ui_server
    item = srv.fresh_item(srv.uid("Fail"), 450, stock=4)
    with session(browser_module, srv, vp, "admin", "/counter", allow=FAULT_NOISE) as (page, gate):
        click(gate, page.locator("#tab-menu"), "menu tab")
        wait_menu_rows(page)
        row = page.locator(f'#menu-items-list tr:has([data-edit-menu-item-id="{item["id"]}"])')

        page.route("**/toggle-promoted", _fail(500, "Simulated promote outage"))
        click(gate, row.locator("[data-toggle-promoted-id]"), "Promote (failing)")
        expect_error_toast(page, "Simulated promote outage")
        expect(row.locator("[data-toggle-promoted-id]")).to_be_enabled(timeout=3000)
        page.unroute("**/toggle-promoted")

        page.route("**/menu-items/*/stock", _fail(400, "Simulated stock rejection"))
        row.locator("[data-stock-qty-input]").fill("1")
        click(gate, row.locator("[data-save-stock-qty-id]"), "Save stock (failing)")
        expect_error_toast(page, "Simulated stock rejection")
        expect(row.locator("[data-save-stock-qty-id]")).to_be_enabled(timeout=3000)
        expect(row.locator("[data-stock-qty-input]")).to_be_enabled(timeout=3000)
        page.unroute("**/menu-items/*/stock")

        page.route(re.compile(rf".*/api/menu-items/{item['id']}$"), lambda route: _fail(500, "Simulated save outage")(route)
                   if route.request.method == "PUT" else route.continue_())
        click(gate, row.locator("[data-edit-menu-item-id]"), "Edit")
        click(gate, page.locator("#btn-submit-menu-item"), "Save (failing)")
        expect_error_toast(page, "Simulated save outage")
        expect(page.locator("#btn-submit-menu-item")).to_be_enabled(timeout=3000)
        page.unroute(re.compile(rf".*/api/menu-items/{item['id']}$"))
        assert srv.item(item["id"])["stock_qty"] == 4  # nothing leaked through the failures


# ======================================================================================
# 4. Immediate reactivity + DB parity (no reload), then reload and assert the same state
# ======================================================================================


@VP
def test_04_waiter_order_lifecycle_no_reload_and_db_parity(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    tbl = srv.fresh_table()
    dish = seed["items"]["dish"]  # 1000, option Egg +200

    with session(browser_module, srv, vp, "waiter", "/waiter") as (page, gate):
        wait_waiter_ready(page)
        select_table(page, gate, tbl["id"])
        card = page.locator(f'#table-cards .table-card[data-table-id="{tbl["id"]}"]')
        expect(card).to_have_class(re.compile("ring-2"))  # selection reflected immediately
        expect(page.locator("#menu-order-context-label")).to_contain_text(tbl["name"])

        # add item (with an add-on) -> cart row + totals + Submit enabled, no reload
        click(gate, page.locator(f'#menu-grid .add-to-cart-btn[data-id="{dish}"]'), "add dish")
        click(gate, page.locator('#modifier-modal-groups [data-mod-qty-btn="plus"]').first, "Egg +")
        click(gate, page.locator("#modifier-modal-qty-plus"), "qty +")
        click(gate, page.locator("#modifier-modal-add"), "modal Add")
        expect(page.locator("#cart-list li")).to_have_count(1)
        expect(page.locator("#cart-list")).to_contain_text("Egg")
        assert money(page.locator("#cart-grand-total").inner_text()) == 2 * 1200
        expect(page.locator("#submit-order")).to_be_enabled()
        # update qty
        click(gate, page.locator('#cart-list .cart-qty-btn[data-cart-qty-delta="1"]').first, "cart +")
        assert money(page.locator("#cart-grand-total").inner_text()) == 3 * 1200
        assert money(page.locator("#cart-subtotal").inner_text()) == 3 * 1200
        click(gate, page.locator('#cart-list .cart-qty-btn[data-cart-qty-delta="-1"]').first, "cart -")
        dom_total = money(page.locator("#cart-grand-total").inner_text())
        assert dom_total == 2 * 1200

        # submit -> cart cleared, context cleared, table card turns occupied, all without reload
        with page.expect_response(lambda r: r.url.endswith("/api/orders/submit")) as resp:
            click(gate, page.locator("#submit-order"), "Submit")
        assert resp.value.status == 200
        expect(page.locator("#cart-list")).to_contain_text("empty", ignore_case=True)
        expect(page.locator("#cart-context-title")).to_contain_text("No Active Order")
        expect(page.locator("#submit-order")).to_be_disabled()
        expect_table_occupied(page, tbl["id"])
        # DB parity
        orders = srv.active_orders(tbl["id"])
        assert len(orders) == 1
        details = srv.order_details(orders[0]["id"])
        assert details["breakdown_grand_total"] == dom_total
        assert [(i["menu_item_id"], i["quantity"]) for i in details["items"]] == [(dish, 2)]
        assert srv.table_status(tbl["id"]) == "occupied"

        # occupied table -> details show the same lines/total
        click(gate, card, "occupied table")
        content = page.locator("#waiter-table-details-content")
        expect(content).to_contain_text("Demo Dish")
        expect(content).to_contain_text(re.compile(r"2,?400"))
        # the cashier voids the only line elsewhere -> this open modal closes and the table
        # turns Free on its own (no reload), and the DB agrees
        res = srv.api("PUT", f"/api/orders/{orders[0]['id']}/items/{details['items'][0]['id']}/status",
                      json={"status": "cancelled"})
        assert res.status_code == 200, res.text
        expect(page.locator("#active-order-modal")).to_be_hidden(timeout=3000)
        expect_table_free(page, tbl["id"], timeout=3000)
        assert srv.table_status(tbl["id"]) == "available"
        assert srv.order_details(orders[0]["id"])["status"] == "cancelled"

        # reload -> identical state
        page.reload(wait_until="domcontentloaded")
        wait_waiter_ready(page)
        expect_table_free(page, tbl["id"])
        expect(page.locator("#cart-list")).to_contain_text("empty", ignore_case=True)


@VP
def test_04_waiter_stock_badge_updates_live_and_survives_reload(browser_module, ui_server, vp):
    srv = ui_server
    tbl = srv.fresh_table()
    item = srv.fresh_item(srv.uid("Stock"), 300, stock=3)
    card = lambda page: page.locator(f'#menu-grid [data-menu-card-id="{item["id"]}"]')  # noqa: E731

    with session(browser_module, srv, vp, "waiter", "/waiter") as (page, gate):
        wait_waiter_ready(page)
        select_table(page, gate, tbl["id"])
        expect(card(page)).to_contain_text("Stock left: 3")
        waiter_add_item(page, gate, item["id"], extra_plus=1)  # qty 2
        with page.expect_response(lambda r: r.url.endswith("/api/orders/submit")) as resp:
            click(gate, page.locator("#submit-order"), "Submit")
        assert resp.value.status == 200
        expect(card(page)).to_contain_text("Stock left: 1", timeout=3000)
        assert srv.item(item["id"])["stock_qty"] == 1

        # second order uses the last unit -> card flips to Out of stock, '+' disabled, no reload
        tbl2 = srv.fresh_table()
        expect(page.locator(f'#table-cards .table-card[data-table-id="{tbl2["id"]}"]')).to_be_visible(timeout=4000)
        select_table(page, gate, tbl2["id"])
        waiter_add_item(page, gate, item["id"])
        click(gate, page.locator("#submit-order"), "Submit last unit")
        expect(card(page)).to_contain_text("Out of stock", timeout=3000)
        expect(page.locator(f'#menu-grid .add-to-cart-btn[data-id="{item["id"]}"]')).to_be_disabled()
        assert srv.item(item["id"])["stock_qty"] == 0
        assert srv.item(item["id"])["is_available"] is False

        page.reload(wait_until="domcontentloaded")
        wait_waiter_ready(page)
        expect(card(page)).to_contain_text("Out of stock")
        expect(page.locator(f'#menu-grid .add-to-cart-btn[data-id="{item["id"]}"]')).to_be_disabled()


@VP
def test_04_cashier_pay_bill_no_reload_and_db_parity(browser_module, ui_server, vp):
    srv = ui_server
    seed = srv.seed
    tbl = srv.fresh_table()
    first = srv.submit(tbl["id"], [(seed["items"]["dish"], 1)])
    second = srv.submit(tbl["id"], [(seed["items"]["drink"], 2)])
    expected_total = 1000 + 2 * 500

    with session(browser_module, srv, vp, "cashier", "/counter?tab=cashier") as (page, gate):
        wait_cashier_ready(page)
        expect_table_occupied(page, tbl["id"], cashier=True)
        open_cashier_bill(page, gate, tbl["id"])
        expect(page.locator("#receipt-content")).to_contain_text("Demo Dish")
        expect(page.locator("#receipt-content")).to_contain_text("Demo Drink")
        dom_total = money(page.locator("#receipt-grand-total").inner_text())
        assert dom_total == expected_total

        page.fill("#amount-tendered", "10000")
        expect(page.locator("#change-amount")).to_have_text(re.compile(r"8,?000"))
        with page.expect_response(lambda r: "/checkout-by-table/" in r.url) as resp:
            click(gate, page.locator("#btn-process-payment"), "Confirm Payment")
        assert resp.value.status == 200
        expect_table_free(page, tbl["id"], cashier=True, timeout=4000)
        expect(page.locator("#receipt-placeholder")).to_be_visible()
        expect(page.locator("#receipt-container")).to_be_hidden()

        # DB parity: both orders paid under one voucher, totals equal the DOM total
        order_ids = [first.get("order_id") or first.get("id"), second.get("order_id") or second.get("id")]
        paid = [srv.order_details(i) for i in order_ids]
        assert {p["status"] for p in paid} == {"paid"}
        assert len({p["voucher_no"] for p in paid}) == 1 and paid[0]["voucher_no"]
        assert sum(p["breakdown_grand_total"] for p in paid) == dom_total
        assert srv.table_status(tbl["id"]) == "available"

        page.reload(wait_until="domcontentloaded")  # ?tab=cashier is consumed -> default tab
        click(gate, page.locator("#tab-cashier"), "cashier tab after reload")
        wait_cashier_ready(page)
        expect_table_free(page, tbl["id"], cashier=True)
        expect(page.locator("#receipt-placeholder")).to_be_visible()


@VP
def test_04_admin_stock_toggle_reflects_immediately_and_after_reload(browser_module, ui_server, vp):
    srv = ui_server
    item = srv.fresh_item(srv.uid("Tog"), 520, stock=3)

    def row(page):
        return page.locator(f'#menu-items-list tr:has([data-save-stock-qty-id="{item["id"]}"])')

    with session(browser_module, srv, vp, "admin", "/counter") as (page, gate):
        click(gate, page.locator("#tab-menu"), "menu tab")
        wait_menu_rows(page)
        expect(row(page)).to_contain_text("Available")

        # stock -> 0 flips the row to Sold Out in place
        row(page).locator("[data-stock-qty-input]").fill("0")
        click(gate, row(page).locator("[data-save-stock-qty-id]"), "Save stock 0")
        expect(row(page)).to_contain_text("Sold Out", timeout=4000)
        expect(row(page).locator("[data-toggle-availability-id]")).to_have_text("Enable")
        expect(row(page).locator("[data-stock-qty-input]")).to_have_value("0")
        got = srv.item(item["id"])
        assert got["stock_qty"] == 0 and got["is_available"] is False

        # restock + Enable -> Available in place
        row(page).locator("[data-stock-qty-input]").fill("5")
        click(gate, row(page).locator("[data-save-stock-qty-id]"), "Save stock 5")
        expect(row(page).locator("[data-stock-qty-input]")).to_have_value("5", timeout=4000)
        if "Sold Out" in row(page).inner_text():
            click(gate, row(page).locator("[data-toggle-availability-id]"), "Enable")
        expect(row(page)).to_contain_text("Available", timeout=4000)
        got = srv.item(item["id"])
        assert got["stock_qty"] == 5 and got["is_available"] is True

        # Disable -> Sold Out (qty untouched)
        click(gate, row(page).locator("[data-toggle-availability-id]"), "Disable")
        expect(row(page)).to_contain_text("Sold Out", timeout=4000)
        assert srv.item(item["id"])["is_available"] is False

        page.reload(wait_until="domcontentloaded")
        click(gate, page.locator("#tab-menu"), "menu tab")
        wait_menu_rows(page)
        expect(row(page)).to_contain_text("Sold Out")
        expect(row(page).locator("[data-stock-qty-input]")).to_have_value("5")


# ======================================================================================
# 5. Two clients, live WebSocket sync (A = waiter on a phone, B = admin on a desktop)
# ======================================================================================


def test_05_two_client_live_sync(browser_module, ui_server):
    srv = ui_server
    seed = srv.seed
    tbl = srv.fresh_table()
    limited = srv.fresh_item(srv.uid("Sync"), 350, stock=2)
    dish = seed["items"]["dish"]

    ctx_a = browser_module.new_context(**VIEWPORTS["mobile"])
    ctx_b = browser_module.new_context(**VIEWPORTS["desktop"])
    ctx_a.set_default_timeout(8000)
    ctx_b.set_default_timeout(8000)
    try:
        for ctx, who in ((ctx_a, "waiter"), (ctx_b, "admin")):
            token, user = srv.login(who)
            ctx.add_init_script(
                f"localStorage.setItem('pos_token', {json.dumps(token)});"
                f"localStorage.setItem('pos_user', {json.dumps(json.dumps(user))});"
            )
        a, b = ctx_a.new_page(), ctx_b.new_page()
        ga, gb = Gate(a), Gate(b)
        a.goto(f"{srv.base}/waiter", wait_until="domcontentloaded")
        b.goto(f"{srv.base}/counter", wait_until="domcontentloaded")
        wait_waiter_ready(a)
        click(gb, b.locator("#tab-cashier"), "B cashier tab")
        wait_cashier_ready(b)
        expect_table_free(a, tbl["id"])
        expect_table_free(b, tbl["id"], cashier=True)

        # 1) A submits an order -> B's cashier grid shows the table occupied within 3 s
        select_table(a, ga, tbl["id"])
        waiter_add_item(a, ga, dish)
        waiter_add_item(a, ga, limited["id"])
        click(ga, a.locator("#submit-order"), "A submit")
        expect_table_occupied(a, tbl["id"])
        expect_table_occupied(b, tbl["id"], cashier=True, timeout=3000)

        # 2) A's submit decremented stock -> B's Menu tab shows the new stock without refresh
        click(gb, b.locator("#tab-menu"), "B menu tab")
        wait_menu_rows(b)
        brow = b.locator(f'#menu-items-list tr:has([data-save-stock-qty-id="{limited["id"]}"])')
        expect(brow.locator("[data-stock-qty-input]")).to_have_value("1", timeout=3000)

        # 3) B drops the stock to 0 -> A's menu card flips to Out of stock, '+' disabled (<= 3 s)
        brow.locator("[data-stock-qty-input]").fill("0")
        click(gb, brow.locator("[data-save-stock-qty-id]"), "B save stock 0")
        acard = a.locator(f'#menu-grid [data-menu-card-id="{limited["id"]}"]')
        expect(acard).to_contain_text("Out of stock", timeout=3000)
        expect(a.locator(f'#menu-grid .add-to-cart-btn[data-id="{limited["id"]}"]')).to_be_disabled(timeout=3000)

        # 4) B disables / re-enables the dish -> A's '+' follows within 3 s
        drow = b.locator(f'#menu-items-list tr:has([data-toggle-availability-id="{dish}"])')
        click(gb, drow.locator("[data-toggle-availability-id]"), "B Disable dish")
        expect(a.locator(f'#menu-grid .add-to-cart-btn[data-id="{dish}"]')).to_be_disabled(timeout=3000)
        click(gb, drow.locator("[data-toggle-availability-id]"), "B Enable dish")
        expect(a.locator(f'#menu-grid .add-to-cart-btn[data-id="{dish}"]')).to_be_enabled(timeout=3000)

        # 5) A opens the table details; B settles the bill -> A's modal closes and the card is Free
        click(ga, a.locator(f'#table-cards .table-card[data-table-id="{tbl["id"]}"]'), "A occupied table")
        expect(a.locator("#active-order-modal")).to_be_visible()
        click(gb, b.locator("#tab-cashier"), "B cashier tab")
        wait_cashier_ready(b)
        open_cashier_bill(b, gb, tbl["id"])
        b.fill("#amount-tendered", "100000")
        click(gb, b.locator("#btn-process-payment"), "B Confirm Payment")
        expect_table_free(b, tbl["id"], cashier=True, timeout=3000)
        expect(a.locator("#active-order-modal")).to_be_hidden(timeout=3000)
        expect_table_free(a, tbl["id"], timeout=3000)
        assert srv.table_status(tbl["id"]) == "available"

        # 6) A reloads: identical to what the live view already showed
        a.reload(wait_until="domcontentloaded")
        wait_waiter_ready(a)
        expect_table_free(a, tbl["id"])
        expect(a.locator(f'#menu-grid [data-menu-card-id="{limited["id"]}"]')).to_contain_text("Out of stock")
        ga.check("A end")
        gb.check("B end")
    finally:
        ctx_a.close()
        ctx_b.close()
