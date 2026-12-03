"""Phase 5 - Load, Concurrency, WebSocket Fan-Out & SQLite Durability QA.

Spins up an isolated ephemeral Uvicorn/FastAPI server backed by a fresh
``tmp_path`` SQLite database (NEVER touches repo ``*.db`` files). Physical
USB/LAN printers are mocked (``PRINTER_BACKEND=file``, ``PRINT_QUEUE_DELAY_SECONDS=0``,
``win32print`` and port ``9100`` stubbed prior to app import).

Test coverage:
1. Rush-hour concurrent shift simulation (20 concurrent clients: 15 waiters,
   3 cashiers, 2 report pollers) with latency percentiles (p50/p95/p99) and
   500 ms p95 flag/gate.
2. Limited-stock race condition (stock=2, 10 simultaneous waiter sessions at
   an asyncio barrier -> 2 succeed, 8 fail cleanly, stock=0, auto-disabled).
3. Concurrent WebSocket fan-out (10 WS clients, 30 rapid submit+checkout pairs,
   3 mid-burst disconnects, slow-client isolation / non-blocking broadcast).
4. Post-load SQLite integrity (`PRAGMA integrity_check`, `PRAGMA foreign_key_check`)
   and cent-exact financial reconciliation across paid orders, payments minus
   change, `/api/reports/sales`, and `/api/reports/daily-sales`.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
import uuid
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import websockets

REPO = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = REPO / "test_artifacts"

ROOT_USER, ROOT_PASS = "root", "root123"
ADMIN_USER, ADMIN_PASS = "admin-load", "admin-pass-1"
ACCOUNT_PIN = "3355"
WAITER_PINS = [f"11{i:02d}" for i in range(1, 16)]   # 15 unique waiter PINs
CASHIER_PINS = [f"21{i:02d}" for i in range(1, 4)]   # 3 unique cashier PINs

P95_BUDGET_MS = 500.0
D = Decimal


def _r2(val: Any) -> Decimal:
    return D(str(val)).quantize(D("0.01"), rounding=ROUND_HALF_UP)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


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


LAUNCHER = textwrap.dedent(
    '''
    """Ephemeral server launcher: mock USB/LAN printers BEFORE importing main."""
    import socket
    import sys
    import types

    fake = types.ModuleType("win32print")
    for _name in (
        "OpenPrinter",
        "StartDocPrinter",
        "StartPagePrinter",
        "EndPagePrinter",
        "EndDocPrinter",
        "ClosePrinter",
    ):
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
        if int(address[1]) == 9100:
            return _Conn()
        return _real_create_connection(address, *args, **kwargs)

    socket.create_connection = _guarded

    import uvicorn

    uvicorn.run(
        "main:app",
        host="127.0.0.1",
        port=int(sys.argv[1]),
        log_level="warning",
    )
    '''
)


class LoadServer:
    def __init__(
        self,
        *,
        base_url: str,
        ws_url: str,
        db_path: Path,
        log_path: Path,
        root_token: str,
        admin_token: str,
        account_token: str,
        waiter_tokens: list[str],
        cashier_tokens: list[str],
        seed: dict[str, Any],
    ) -> None:
        self.base_url = base_url
        self.ws_url = ws_url
        self.db_path = db_path
        self.log_path = log_path
        self.root_token = root_token
        self.admin_token = admin_token
        self.account_token = account_token
        self.waiter_tokens = waiter_tokens
        self.cashier_tokens = cashier_tokens
        self.seed = seed
        self.metrics: dict[str, Any] = {}

    def read_log(self) -> str:
        return self.log_path.read_text(encoding="utf-8", errors="replace")


def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_server(base_url: str) -> tuple[str, str, str, list[str], list[str], dict[str, Any]]:
    with httpx.Client(base_url=base_url, timeout=20.0) as c:
        st = c.get("/api/setup/status")
        assert st.status_code == 200 and st.json().get("needs_setup") is True

        r = c.post("/api/setup/root", json={"username": ROOT_USER, "password": ROOT_PASS})
        assert r.status_code == 200, r.text
        root_token = r.json()["access_token"]
        H = _auth_header(root_token)

        r = c.post(
            "/api/root/admins",
            headers=H,
            json={"username": ADMIN_USER, "password": ADMIN_PASS},
        )
        assert r.status_code == 200, r.text

        r = c.post(
            "/api/auth/login",
            json={"username": ADMIN_USER, "password": ADMIN_PASS, "device_id": "load-admin"},
        )
        assert r.status_code == 200, r.text
        admin_token = r.json()["access_token"]

        r = c.post(
            "/api/admin/users",
            headers=H,
            json={"username": "acct-load", "role": "account", "pin_code": ACCOUNT_PIN},
        )
        assert r.status_code in (200, 201), r.text
        r = c.post(
            "/api/auth/login-pin",
            json={"pin_code": ACCOUNT_PIN, "device_id": "load-acct"},
        )
        assert r.status_code == 200, r.text
        account_token = r.json()["access_token"]

        waiter_tokens: list[str] = []
        for idx, pin in enumerate(WAITER_PINS, start=1):
            ur = c.post(
                "/api/admin/users",
                headers=H,
                json={"username": f"waiter-{idx:02d}", "role": "waiter", "pin_code": pin},
            )
            assert ur.status_code in (200, 201), ur.text
            lr = c.post(
                "/api/auth/login-pin",
                json={"pin_code": pin, "device_id": f"load-w-{idx:02d}"},
            )
            assert lr.status_code == 200, lr.text
            waiter_tokens.append(lr.json()["access_token"])

        cashier_tokens: list[str] = []
        for idx, pin in enumerate(CASHIER_PINS, start=1):
            ur = c.post(
                "/api/admin/users",
                headers=H,
                json={"username": f"cashier-{idx:02d}", "role": "cashier", "pin_code": pin},
            )
            assert ur.status_code in (200, 201), ur.text
            lr = c.post(
                "/api/auth/login-pin",
                json={"pin_code": pin, "device_id": f"load-c-{idx:02d}"},
            )
            assert lr.status_code == 200, lr.text
            cashier_tokens.append(lr.json()["access_token"])

        # Configure file printer mode explicitly + ensure default printers exist
        pr = c.put(
            "/api/admin/kitchen-printers",
            headers=H,
            json={
                "backend": "file",
                "render_mode": "text",
                "paper_width_px": 576,
                "routes": [],
            },
        )
        assert pr.status_code == 200, pr.text

        # Zones & 15 tables
        tables: list[int] = []
        for zname, count in (("Main Hall", 10), ("Patio", 5)):
            zr = c.post("/api/zones", headers=H, json={"name": zname})
            assert zr.status_code == 200, zr.text
            zid = zr.json()["id"]
            for i in range(1, count + 1):
                tr = c.post("/api/tables", headers=H, json={"name": f"{zname[:1]}{i:02d}", "zone_id": zid})
                assert tr.status_code == 200, tr.text
                tables.append(tr.json()["id"])

        # Categories & items
        cat_food = c.post("/api/categories/", headers=H, json={"name": "Mains", "printer_route": "food"}).json()["id"]
        cat_drink = c.post("/api/categories/", headers=H, json={"name": "Drinks", "printer_route": "drinks"}).json()["id"]

        food_id = c.post(
            "/api/menu-items/",
            headers=H,
            json={
                "name": "Mohinga Special",
                "price": 3500.0,
                "category_id": cat_food,
                "is_available": True,
                "tax_type": "percentage",
                "tax_value": 5.0,
                "modifiers_config": [
                    {
                        "group": "Add-ons",
                        "is_required": False,
                        "options": [{"name": "Fritter", "price": 500.0}],
                    }
                ],
            },
        ).json()["id"]

        drink_id = c.post(
            "/api/menu-items/",
            headers=H,
            json={
                "name": "Iced Tea",
                "price": 1200.0,
                "category_id": cat_drink,
                "is_available": True,
                "discount_type": "percentage",
                "discount_value": 10.0,
                "modifiers_config": [],
            },
        ).json()["id"]

        race_id = c.post(
            "/api/menu-items/",
            headers=H,
            json={
                "name": "Limited Wagyu Bowl",
                "price": 12000.0,
                "category_id": cat_food,
                "is_available": True,
                "track_stock": True,
                "stock_qty": 2,
                "modifiers_config": [],
            },
        ).json()["id"]

        seed = {
            "tables": tables,
            "food_id": food_id,
            "drink_id": drink_id,
            "race_id": race_id,
        }
        return root_token, admin_token, account_token, waiter_tokens, cashier_tokens, seed


@pytest.fixture(scope="module")
def load_server(tmp_path_factory):
    root = tmp_path_factory.mktemp("phase5-load")
    db_path = root / "phase5_load.db"
    print_dir = root / "print"
    print_dir.mkdir()
    log_path = root / "uvicorn.log"
    launcher = root / "launch_load_server.py"
    launcher.write_text(LAUNCHER, encoding="utf-8")

    port = _free_port()
    env = os.environ.copy()
    env.update(
        DATABASE_URL=f"sqlite:///{db_path}",
        KITCHEN_PRINT_OUTPUT_DIR=str(print_dir),
        PRINTER_BACKEND="file",
        PRINTER_RENDER_MODE="text",
        PRINT_QUEUE_DELAY_SECONDS="0",
        PYTHONPATH=str(REPO),
    )
    for route in ("FOOD", "DRINKS", "CASHIER", "BAR"):
        env.pop(f"PRINTER_{route}_HOST", None)
    env.pop("PORT", None)

    before = _repo_db_snapshot()
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(launcher), str(port)],
        cwd=str(REPO),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    ws_url = f"ws://127.0.0.1:{port}/ws"

    deadline = time.time() + 40.0
    last_err = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            log_file.flush()
            raise RuntimeError(f"Load server exited early:\n{log_path.read_text()}")
        try:
            if httpx.get(f"{base_url}/api/setup/status", timeout=1.0).status_code == 200:
                break
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            time.sleep(0.15)
    else:
        proc.kill()
        log_file.close()
        raise RuntimeError(f"Load server failed to start: {last_err}")

    root_tok, admin_tok, acct_tok, w_toks, c_toks, seed = _seed_server(base_url)
    srv = LoadServer(
        base_url=base_url,
        ws_url=ws_url,
        db_path=db_path,
        log_path=log_path,
        root_token=root_tok,
        admin_token=admin_tok,
        account_token=acct_tok,
        waiter_tokens=w_toks,
        cashier_tokens=c_toks,
        seed=seed,
    )
    yield srv

    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    log_file.flush()
    log_file.close()

    assert _repo_db_snapshot() == before, "Repo *.db file was touched during Phase 5!"
    assert db_path.exists()


def _assert_no_lock_or_500(status_code: int, text: str, context: str) -> None:
    lowered = (text or "").lower()
    assert "database is locked" not in lowered, f"SQLite lock in {context}: {text}"
    assert "operationalerror" not in lowered, f"OperationalError in {context}: {text}"
    assert status_code < 500, f"5xx ({status_code}) in {context}: {text}"


# ======================================================================================
# 1. RUSH-HOUR CONCURRENT SHIFT SIMULATION (20 CONCURRENT CLIENTS)
# ======================================================================================


def test_01_rush_hour_20_concurrent_clients(load_server: LoadServer):
    asyncio.run(_run_rush_hour_20_concurrent_clients(load_server))


async def _run_rush_hour_20_concurrent_clients(load_server: LoadServer):
    from services.myanmar_time import myanmar_calendar_date

    today_str = myanmar_calendar_date().isoformat()
    food_id = load_server.seed["food_id"]
    drink_id = load_server.seed["drink_id"]
    tables = load_server.seed["tables"]

    # Pre-seed 6 open orders so the 3 cashiers immediately begin settling at t=0.
    open_queue: asyncio.Queue[tuple[int, float] | None] = asyncio.Queue()
    with httpx.Client(base_url=load_server.base_url, timeout=20.0) as sync_c:
        for i in range(6):
            res = sync_c.post(
                "/api/orders/submit",
                headers=_auth_header(load_server.waiter_tokens[i]),
                json={
                    "table_id": tables[i % len(tables)],
                    "order_type": "dine_in",
                    "items": [
                        {"menu_item_id": food_id, "quantity": 1, "selected_modifiers": []},
                    ],
                },
            )
            assert res.status_code == 200, res.text
            open_queue.put_nowait((res.json()["id"], float(res.json()["total_amount"])))

    submit_lat_ms: list[float] = []
    checkout_lat_ms: list[float] = []
    sales_lat_ms: list[float] = []
    daily_lat_ms: list[float] = []
    failures: list[str] = []
    waiters_done = asyncio.Event()
    start_barrier = asyncio.Barrier(20)

    async def waiter_worker(idx: int, token: str) -> None:
        headers = _auth_header(token)
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=4)
        async with httpx.AsyncClient(
            base_url=load_server.base_url, timeout=30.0, limits=limits
        ) as client:
            await start_barrier.wait()
            for r_idx in range(6):
                table_id = tables[(idx + r_idx) % len(tables)]
                is_takeaway_pair = (r_idx % 3 == 1)
                if is_takeaway_pair:
                    # Takeaway create + immediate takeaway append round -> then queue for checkout
                    t0 = time.perf_counter()
                    r1 = await client.post(
                        "/api/orders/submit",
                        headers=headers,
                        json={
                            "table_id": None,
                            "order_type": "takeaway",
                            "customer_name": f"Rush-{idx}-{r_idx}",
                            "items": [
                                {"menu_item_id": food_id, "quantity": 1, "selected_modifiers": [{"group": "Add-ons", "name": "Fritter", "price": 500.0}], "is_takeaway": True},
                            ],
                        },
                    )
                    submit_lat_ms.append((time.perf_counter() - t0) * 1000.0)
                    _assert_no_lock_or_500(r1.status_code, r1.text, f"waiter-{idx} takeaway create")
                    if r1.status_code != 200:
                        failures.append(f"waiter-{idx} r1 {r1.status_code}: {r1.text}")
                        continue
                    oid = r1.json()["id"]

                    t1 = time.perf_counter()
                    r2 = await client.post(
                        "/api/orders/submit",
                        headers=headers,
                        json={
                            "table_id": None,
                            "order_type": "takeaway",
                            "order_id": oid,
                            "items": [
                                {"menu_item_id": drink_id, "quantity": 2, "selected_modifiers": [], "is_takeaway": True},
                            ],
                        },
                    )
                    submit_lat_ms.append((time.perf_counter() - t1) * 1000.0)
                    _assert_no_lock_or_500(r2.status_code, r2.text, f"waiter-{idx} takeaway append")
                    if r2.status_code != 200:
                        failures.append(f"waiter-{idx} r2 {r2.status_code}: {r2.text}")
                        continue
                    await open_queue.put((oid, float(r2.json()["total_amount"])))
                else:
                    t0 = time.perf_counter()
                    r = await client.post(
                        "/api/orders/submit",
                        headers=headers,
                        json={
                            "table_id": table_id,
                            "order_type": "dine_in",
                            "items": [
                                {"menu_item_id": food_id, "quantity": 1, "selected_modifiers": []},
                                {"menu_item_id": drink_id, "quantity": 1, "selected_modifiers": []},
                            ],
                        },
                    )
                    submit_lat_ms.append((time.perf_counter() - t0) * 1000.0)
                    _assert_no_lock_or_500(r.status_code, r.text, f"waiter-{idx} dine-in")
                    if r.status_code != 200:
                        failures.append(f"waiter-{idx} dine-in {r.status_code}: {r.text}")
                        continue
                    await open_queue.put((r.json()["id"], float(r.json()["total_amount"])))

    async def cashier_worker(idx: int, token: str) -> None:
        headers = _auth_header(token)
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=4)
        settled = 0
        async with httpx.AsyncClient(
            base_url=load_server.base_url, timeout=30.0, limits=limits
        ) as client:
            await start_barrier.wait()
            while True:
                item = await open_queue.get()
                if item is None:
                    open_queue.task_done()
                    break
                oid, total_amt = item
                mode = (settled + idx) % 4
                if mode == 0:
                    payload = {
                        "payment_method": "cash",
                        "amount_tendered": total_amt + 500.0,
                        "issue_receipt": True,
                    }
                elif mode == 1:
                    payload = {
                        "payment_method": "kpay",
                        "amount_tendered": total_amt,
                        "issue_receipt": True,
                    }
                elif mode == 2:
                    payload = {
                        "payment_method": "mmqr",
                        "amount_tendered": total_amt,
                        "issue_receipt": True,
                    }
                else:
                    from services.money import round_kyat, subtract_kyat

                    half = round_kyat(total_amt / 2.0)
                    rest = subtract_kyat(total_amt, half, floor_zero=True)
                    payload = {
                        "payment_method": "split",
                        "cash_amount": half,
                        "kpay_amount": rest,
                        "mmqr_amount": 0.0,
                        "amount_tendered": total_amt,
                        "discount_type": "amount",
                        "discount_value": 100.0 if total_amt > 500 else 0.0,
                        "issue_receipt": True,
                    }
                    if payload["discount_value"]:
                        new_tot = subtract_kyat(total_amt, 100.0, floor_zero=True)
                        half = round_kyat(new_tot / 2.0)
                        rest = subtract_kyat(new_tot, half, floor_zero=True)
                        payload["cash_amount"] = half
                        payload["kpay_amount"] = rest
                        payload["amount_tendered"] = new_tot

                t0 = time.perf_counter()
                res = await client.put(
                    f"/api/orders/{oid}/checkout",
                    headers=headers,
                    json=payload,
                )
                checkout_lat_ms.append((time.perf_counter() - t0) * 1000.0)
                _assert_no_lock_or_500(res.status_code, res.text, f"cashier-{idx} order {oid}")
                if res.status_code != 200:
                    failures.append(f"cashier-{idx} oid={oid} {res.status_code}: {res.text}")
                settled += 1
                open_queue.task_done()

    async def report_worker(idx: int, token: str) -> None:
        headers = _auth_header(token)
        limits = httpx.Limits(max_connections=4, max_keepalive_connections=4)
        async with httpx.AsyncClient(
            base_url=load_server.base_url, timeout=30.0, limits=limits
        ) as client:
            await start_barrier.wait()
            while not waiters_done.is_set() or not open_queue.empty():
                if idx == 0:
                    t0 = time.perf_counter()
                    r = await client.get(
                        "/api/reports/sales",
                        headers=headers,
                        params={"period": "daily", "date": today_str},
                    )
                    sales_lat_ms.append((time.perf_counter() - t0) * 1000.0)
                else:
                    t0 = time.perf_counter()
                    r = await client.get(
                        "/api/reports/daily-sales",
                        headers=headers,
                    )
                    daily_lat_ms.append((time.perf_counter() - t0) * 1000.0)
                _assert_no_lock_or_500(r.status_code, r.text, f"report-{idx}")
                if r.status_code != 200:
                    failures.append(f"report-{idx} {r.status_code}: {r.text}")
                await asyncio.sleep(0.01)

    t_start = time.perf_counter()
    waiter_tasks = [
        asyncio.create_task(waiter_worker(i, tok))
        for i, tok in enumerate(load_server.waiter_tokens)
    ]
    cashier_tasks = [
        asyncio.create_task(cashier_worker(i, tok))
        for i, tok in enumerate(load_server.cashier_tokens)
    ]
    report_tasks = [
        asyncio.create_task(report_worker(0, load_server.admin_token)),
        asyncio.create_task(report_worker(1, load_server.account_token)),
    ]

    await asyncio.gather(*waiter_tasks)
    await open_queue.join()
    waiters_done.set()
    for _ in cashier_tasks:
        await open_queue.put(None)
    await asyncio.gather(*cashier_tasks)
    await asyncio.gather(*report_tasks)
    elapsed_s = time.perf_counter() - t_start

    assert not failures, f"Rush-hour errors encountered: {failures[:10]}"

    stats = {
        "order_submit": {
            "count": len(submit_lat_ms),
            "p50_ms": _percentile(submit_lat_ms, 50),
            "p95_ms": _percentile(submit_lat_ms, 95),
            "p99_ms": _percentile(submit_lat_ms, 99),
        },
        "order_checkout": {
            "count": len(checkout_lat_ms),
            "p50_ms": _percentile(checkout_lat_ms, 50),
            "p95_ms": _percentile(checkout_lat_ms, 95),
            "p99_ms": _percentile(checkout_lat_ms, 99),
        },
        "reports_sales": {
            "count": len(sales_lat_ms),
            "p50_ms": _percentile(sales_lat_ms, 50),
            "p95_ms": _percentile(sales_lat_ms, 95),
            "p99_ms": _percentile(sales_lat_ms, 99),
        },
        "reports_daily_sales": {
            "count": len(daily_lat_ms),
            "p50_ms": _percentile(daily_lat_ms, 50),
            "p95_ms": _percentile(daily_lat_ms, 95),
            "p99_ms": _percentile(daily_lat_ms, 99),
        },
    }
    total_reqs = sum(s["count"] for s in stats.values())
    flagged = [name for name, s in stats.items() if s["p95_ms"] > P95_BUDGET_MS]

    load_server.metrics["rush_hour"] = {
        "elapsed_s": round(elapsed_s, 3),
        "total_requests": total_reqs,
        "error_count": len(failures),
        "endpoints": stats,
        "p95_flagged": flagged,
    }

    print(f"\n[Phase 5 Rush-Hour] total_requests={total_reqs} elapsed={elapsed_s:.2f}s errors=0")
    for name, s in stats.items():
        flag = " [FLAG >500ms]" if name in flagged else ""
        print(
            f"  - {name:20s}: count={s['count']:3d} "
            f"p50={s['p50_ms']:6.1f}ms p95={s['p95_ms']:6.1f}ms p99={s['p99_ms']:6.1f}ms{flag}"
        )

    assert not flagged, f"Endpoints exceeded p95 {P95_BUDGET_MS}ms budget: {flagged} -> {stats}"


# ======================================================================================
# 2. LIMITED-STOCK RACE CONDITION TEST (STOCK=2, 10 SIMULTANEOUS WAITERS)
# ======================================================================================


def test_02_limited_stock_race_10_waiters_stock_2(load_server: LoadServer):
    asyncio.run(_run_limited_stock_race_10_waiters_stock_2(load_server))


async def _run_limited_stock_race_10_waiters_stock_2(load_server: LoadServer):
    race_id = load_server.seed["race_id"]
    tokens = load_server.waiter_tokens[:10]
    barrier = asyncio.Barrier(len(tokens))
    clients: list[httpx.AsyncClient] = [
        httpx.AsyncClient(base_url=load_server.base_url, timeout=20.0)
        for _ in tokens
    ]
    try:
        # Warm TCP + TLS/auth connections before releasing the millisecond barrier.
        await asyncio.gather(
            *(
                c.get("/api/auth/me", headers=_auth_header(tok))
                for c, tok in zip(clients, tokens, strict=True)
            )
        )

        async def fire_one(idx: int, client: httpx.AsyncClient, tok: str) -> httpx.Response:
            await barrier.wait()
            return await client.post(
                "/api/orders/submit",
                headers=_auth_header(tok),
                json={
                    "table_id": None,
                    "order_type": "takeaway",
                    "customer_name": f"Race-{idx}",
                    "items": [
                        {"menu_item_id": race_id, "quantity": 1, "selected_modifiers": []},
                    ],
                },
            )

        responses = await asyncio.gather(
            *(
                fire_one(i, c, tok)
                for i, (c, tok) in enumerate(zip(clients, tokens, strict=True))
            )
        )
    finally:
        await asyncio.gather(*(c.aclose() for c in clients))

    for i, r in enumerate(responses):
        _assert_no_lock_or_500(r.status_code, r.text, f"stock-race-{i}")

    ok = [r for r in responses if r.status_code == 200]
    rejected = [r for r in responses if r.status_code in (400, 409)]
    other = [r for r in responses if r.status_code not in (200, 400, 409)]

    assert not other, [(r.status_code, r.text) for r in other]
    assert len(ok) == 2, f"Expected 2 wins, got {len(ok)}: {[(r.status_code, r.text) for r in responses]}"
    assert len(rejected) == 8, f"Expected 8 rejections, got {len(rejected)}"

    # Verify via API + direct SQLite row that stock=0 and auto-disabled.
    with httpx.Client(base_url=load_server.base_url, timeout=10.0) as c:
        menu_res = c.get("/api/menu-items/", headers=_auth_header(load_server.admin_token))
        assert menu_res.status_code == 200, menu_res.text
        race_item = next(m for m in menu_res.json() if m["id"] == race_id)
        assert race_item["stock_qty"] == 0, race_item
        assert race_item["is_available"] is False, race_item

    con = sqlite3.connect(load_server.db_path)
    try:
        row = con.execute(
            "SELECT stock_qty, is_available FROM menu_items WHERE id = ?",
            (race_id,),
        ).fetchone()
        assert row is not None
        assert int(row[0]) == 0, f"Final stock_qty={row[0]}"
        assert int(row[1]) == 0, f"Final is_available={row[1]}"
        sold_qty = con.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM order_items WHERE menu_item_id = ?",
            (race_id,),
        ).fetchone()[0]
        assert int(sold_qty) == 2, f"Total ordered qty for race item={sold_qty}"
    finally:
        con.close()

    # Settle the 2 winning race orders so post-load reports include all completed orders.
    with httpx.Client(base_url=load_server.base_url, timeout=10.0) as c:
        for r in ok:
            oid = r.json()["id"]
            tot = float(r.json()["total_amount"])
            pay = c.put(
                f"/api/orders/{oid}/checkout",
                headers=_auth_header(load_server.cashier_tokens[0]),
                json={"payment_method": "cash", "amount_tendered": tot, "issue_receipt": False},
            )
            assert pay.status_code == 200, pay.text

    load_server.metrics["stock_race"] = {
        "concurrent_attempts": len(tokens),
        "wins": len(ok),
        "clean_rejections": len(rejected),
        "final_stock_qty": 0,
        "auto_disabled": True,
    }
    print(
        f"\n[Phase 5 Stock Race] attempts={len(tokens)} wins={len(ok)} "
        f"rejected={len(rejected)} final_stock=0 auto_disabled=True"
    )


# ======================================================================================
# 3. CONCURRENT WEBSOCKET FAN-OUT & SLOW-CLIENT RESILIENCE
# ======================================================================================


def test_03_websocket_fanout_disconnect_and_slow_client(load_server: LoadServer):
    asyncio.run(_run_websocket_fanout_disconnect_and_slow_client(load_server))


async def _run_websocket_fanout_disconnect_and_slow_client(load_server: LoadServer):
    food_id = load_server.seed["food_id"]
    tables = load_server.seed["tables"]

    # Connect 10 concurrent WebSocket listeners:
    # - ws_0, ws_1, ws_2: deliberately disconnected mid-burst
    # - ws_3..ws_8: healthy listeners actively receiving all broadcasts
    # - ws_9: slow consumer that pauses reading mid-burst
    ws_clients = await asyncio.gather(
        *(websockets.connect(load_server.ws_url) for _ in range(10))
    )
    received: dict[int, list[dict[str, Any]]] = {i: [] for i in range(10)}
    stop_readers = asyncio.Event()
    slow_pause = asyncio.Event()

    async def reader_loop(idx: int, ws) -> None:
        try:
            while not stop_readers.is_set():
                if idx == 9 and slow_pause.is_set():
                    await asyncio.sleep(0.05)
                    continue
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.25)
                    received[idx].append(json.loads(raw))
                except asyncio.TimeoutError:
                    continue
        except Exception:
            return

    reader_tasks = [
        asyncio.create_task(reader_loop(i, ws))
        for i, ws in enumerate(ws_clients)
    ]

    slow_pause.set()
    created_ids_after_drop: list[int] = []
    paid_ids_after_drop: list[int] = []
    http_lat_ms: list[float] = []

    try:
        async with httpx.AsyncClient(base_url=load_server.base_url, timeout=20.0) as client:
            w_headers = _auth_header(load_server.waiter_tokens[0])
            c_headers = _auth_header(load_server.cashier_tokens[0])

            for step in range(30):
                if step == 10:
                    # Deliberately disconnect 3 WS clients mid-burst (2 clean, 1 abrupt TCP drop).
                    await ws_clients[0].close()
                    await ws_clients[1].close()
                    if ws_clients[2].transport is not None:
                        ws_clients[2].transport.abort()
                    else:
                        await ws_clients[2].close()

                t0 = time.perf_counter()
                sub = await client.post(
                    "/api/orders/submit",
                    headers=w_headers,
                    json={
                        "table_id": tables[step % len(tables)],
                        "order_type": "dine_in",
                        "items": [
                            {"menu_item_id": food_id, "quantity": 1, "selected_modifiers": []},
                        ],
                    },
                )
                http_lat_ms.append((time.perf_counter() - t0) * 1000.0)
                _assert_no_lock_or_500(sub.status_code, sub.text, f"ws-burst submit {step}")
                assert sub.status_code == 200, sub.text
                oid = sub.json()["id"]
                tot = float(sub.json()["total_amount"])

                t1 = time.perf_counter()
                pay = await client.put(
                    f"/api/orders/{oid}/checkout",
                    headers=c_headers,
                    json={"payment_method": "cash", "amount_tendered": tot, "issue_receipt": False},
                )
                http_lat_ms.append((time.perf_counter() - t1) * 1000.0)
                _assert_no_lock_or_500(pay.status_code, pay.text, f"ws-burst pay {step}")
                assert pay.status_code == 200, pay.text

                if step >= 10:
                    created_ids_after_drop.append(oid)
                    paid_ids_after_drop.append(oid)

            # Give remaining listeners up to 2.0s to drain final frames.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                all_ready = True
                for idx in range(3, 9):
                    batches = {
                        ev["data"]["order_id"]
                        for ev in received[idx]
                        if ev.get("event") == "new_order_batch"
                    }
                    comps = {
                        ev["data"]["order_id"]
                        for ev in received[idx]
                        if ev.get("event") == "order_completed"
                    }
                    if not (set(created_ids_after_drop) <= batches and set(paid_ids_after_drop) <= comps):
                        all_ready = False
                        break
                if all_ready:
                    break
                await asyncio.sleep(0.05)

            # Resume slow reader briefly, then close remaining sockets cleanly.
            slow_pause.clear()
            await asyncio.sleep(0.1)
    finally:
        stop_readers.set()
        await asyncio.gather(*reader_tasks, return_exceptions=True)
        for ws in ws_clients:
            try:
                await ws.close()
            except Exception:
                pass

    for idx in range(3, 9):
        batches = {
            ev["data"]["order_id"]
            for ev in received[idx]
            if ev.get("event") == "new_order_batch"
        }
        comps = {
            ev["data"]["order_id"]
            for ev in received[idx]
            if ev.get("event") == "order_completed"
        }
        assert set(created_ids_after_drop) <= batches, (
            f"WS client {idx} missed post-disconnect new_order_batch events"
        )
        assert set(paid_ids_after_drop) <= comps, (
            f"WS client {idx} missed post-disconnect order_completed events"
        )

    ws_p95 = _percentile(http_lat_ms, 95)
    assert ws_p95 <= P95_BUDGET_MS, f"WS burst HTTP p95 stalled at {ws_p95}ms"

    load_server.metrics["ws_fanout"] = {
        "connected": 10,
        "disconnected_mid_burst": 3,
        "healthy_active_checked": 6,
        "slow_consumer": 1,
        "rapid_orders": 30,
        "http_p95_ms": ws_p95,
    }
    print(
        f"\n[Phase 5 WS Fan-Out] 10 clients -> 3 dropped mid-burst, "
        f"healthy clients received all {len(created_ids_after_drop)} post-drop orders+checkouts, "
        f"HTTP p95={ws_p95:.1f}ms"
    )


def test_03b_slow_ws_client_cannot_stall_broadcast_lock():
    """A stalled WebSocket client must be evicted/timed out without stalling healthy listeners."""
    asyncio.run(_run_slow_ws_client_cannot_stall_broadcast_lock())


async def _run_slow_ws_client_cannot_stall_broadcast_lock():
    from websocket_manager import ConnectionManager

    mgr = ConnectionManager()

    class _HealthyWS:
        def __init__(self) -> None:
            self.messages: list[str] = []

        async def accept(self) -> None:
            return None

        async def send_text(self, text: str) -> None:
            self.messages.append(text)

        async def close(self) -> None:
            return None

    class _StalledWS:
        async def accept(self) -> None:
            return None

        async def send_text(self, text: str) -> None:
            await asyncio.sleep(5.0)

        async def close(self) -> None:
            return None

    stalled = _StalledWS()
    healthy = _HealthyWS()
    await mgr.connect(stalled)  # type: ignore[arg-type]
    await mgr.connect(healthy)  # type: ignore[arg-type]

    t0 = time.perf_counter()
    await mgr.broadcast("order_updated", {"id": 1})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(healthy.messages) == 1
    assert elapsed_ms < 1000.0, f"Stalled WS client blocked broadcast for {elapsed_ms:.1f}ms"


# ======================================================================================
# 4. POST-LOAD DATABASE & FINANCIAL INTEGRITY CHECK
# ======================================================================================


def test_04_post_load_db_and_financial_integrity(load_server: LoadServer):
    from services.myanmar_time import myanmar_calendar_date

    # Wait briefly for any async file print jobs to finish before DB audit.
    deadline = time.time() + 10.0
    con = sqlite3.connect(load_server.db_path)
    try:
        while time.time() < deadline:
            pending = con.execute(
                "SELECT COUNT(*) FROM print_jobs WHERE print_status = 'pending'"
            ).fetchone()[0]
            if int(pending) == 0:
                break
            time.sleep(0.05)

        integrity_rows = con.execute("PRAGMA integrity_check;").fetchall()
        assert integrity_rows == [("ok",)], f"integrity_check failed: {integrity_rows}"

        fk_rows = con.execute("PRAGMA foreign_key_check;").fetchall()
        assert fk_rows == [], f"foreign_key_check violations: {fk_rows}"

        neg_stock = con.execute(
            "SELECT id, name, stock_qty FROM menu_items WHERE track_stock = 1 AND stock_qty < 0"
        ).fetchall()
        assert neg_stock == [], f"Negative stock detected: {neg_stock}"

        orphan_items = con.execute(
            "SELECT id FROM order_items WHERE order_id NOT IN (SELECT id FROM orders)"
        ).fetchall()
        assert orphan_items == [], f"Orphan order_items: {orphan_items}"

        paid_rows = con.execute(
            """
            SELECT
                id,
                total_amount,
                amount_tendered,
                change_amount,
                cash_amount,
                kpay_amount,
                mmqr_amount,
                payment_method,
                voucher_date,
                voucher_seq
            FROM orders
            WHERE status = 'paid'
            """
        ).fetchall()
    finally:
        con.close()

    paid_count = len(paid_rows)
    assert paid_count >= 120, f"Expected >=120 paid orders across Phases, got {paid_count}"

    sum_order_totals = sum((_r2(r[1]) for r in paid_rows), D("0.00"))
    sum_net_payments = D("0.00")
    for r in paid_rows:
        method = str(r[7] or "").lower()
        cash_handed = _r2(r[2] or 0) if method in ("cash", "split") else D("0.00")
        sum_net_payments += cash_handed + _r2(r[5] or 0) + _r2(r[6] or 0) - _r2(r[3] or 0)
    sum_split_columns = sum(
        (_r2(r[4] or 0) + _r2(r[5] or 0) + _r2(r[6] or 0) for r in paid_rows),
        D("0.00"),
    )
    by_day: dict[str, set[int]] = {}
    for r in paid_rows:
        assert r[8] and r[9] is not None, f"Paid order {r[0]} missing voucher!"
        by_day.setdefault(str(r[8]), set()).add(int(r[9]))
    for vday, seqs in by_day.items():
        assert seqs == set(range(1, len(seqs) + 1)), f"Voucher gap for {vday}: {sorted(seqs)}"

    today_str = myanmar_calendar_date().isoformat()
    with httpx.Client(base_url=load_server.base_url, timeout=15.0) as c:
        sales_res = c.get(
            "/api/reports/sales",
            headers=_auth_header(load_server.admin_token),
            params={"period": "daily", "date": today_str},
        )
        assert sales_res.status_code == 200, sales_res.text
        sales_json = sales_res.json()

        daily_res = c.get(
            "/api/reports/daily-sales",
            headers=_auth_header(load_server.admin_token),
            params={"start_date": today_str, "end_date": today_str},
        )
        assert daily_res.status_code == 200, daily_res.text
        daily_json = daily_res.json()

    report_sales_total = _r2(sales_json["grand_total_revenue"])
    report_sales_count = int(sales_json["total_orders"])
    daily_day_total = _r2(daily_json[0]["total"]) if daily_json else D("0.00")

    assert sum_order_totals == sum_net_payments, (
        f"Drift orders vs (tendered - change): {sum_order_totals} != {sum_net_payments}"
    )
    assert sum_order_totals == sum_split_columns, (
        f"Drift orders vs split columns: {sum_order_totals} != {sum_split_columns}"
    )
    assert sum_order_totals == report_sales_total, (
        f"Drift orders vs /reports/sales: {sum_order_totals} != {report_sales_total}"
    )
    assert sum_order_totals == daily_day_total, (
        f"Drift orders vs /reports/daily-sales: {sum_order_totals} != {daily_day_total}"
    )
    assert paid_count == report_sales_count

    server_log = load_server.read_log()
    lowered_log = server_log.lower()
    assert "database is locked" not in lowered_log, f"Server log had SQLite lock:\n{server_log}"
    assert "operationalerror" not in lowered_log, f"Server log had OperationalError:\n{server_log}"
    assert "traceback" not in lowered_log, f"Server log had unhandled traceback:\n{server_log}"

    load_server.metrics["reconciliation"] = {
        "paid_orders": paid_count,
        "sum_paid_order_totals": str(sum_order_totals),
        "sum_payments_minus_change": str(sum_net_payments),
        "sum_split_columns": str(sum_split_columns),
        "report_sales_total": str(report_sales_total),
        "report_daily_sales_total": str(daily_day_total),
        "drift": "0.00",
        "integrity_check": "ok",
        "foreign_key_violations": 0,
    }

    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    report_file = ARTIFACT_DIR / "phase5_load_report.json"
    report_file.write_text(json.dumps(load_server.metrics, indent=2), encoding="utf-8")

    print(
        f"\n[Phase 5 Reconciliation] paid_orders={paid_count} "
        f"total={sum_order_totals} drift=0.00 integrity=ok fk_violations=0"
    )
