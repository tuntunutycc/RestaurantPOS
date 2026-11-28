#!/usr/bin/env python3
"""Concurrent waiter load test for Restaurant POS (httpx + asyncio).

Modes:
  --isolated   Spin FastAPI on ephemeral port + temp SQLite, mock printers, seed, run, cleanup.
  --url URL    Hit an already-running server.

Example:
  python scripts/load_test_waiters.py --isolated
  python scripts/load_test_waiters.py --url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import statistics
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# —— defaults ——
NUM_WAITERS = 10
CYCLES_PER_WAITER = 3
JITTER_MS = (50, 250)


@dataclass
class Metrics:
    latencies_ms: list[float] = field(default_factory=list)
    ok_2xx: int = 0
    err_4xx: int = 0
    err_5xx: int = 0
    errors: list[str] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def record(self, status: int, latency_ms: float, err_sample: str | None = None) -> None:
        async with self.lock:
            self.latencies_ms.append(latency_ms)
            if 200 <= status < 300:
                self.ok_2xx += 1
            elif 400 <= status < 500:
                self.err_4xx += 1
                if err_sample and len(self.errors) < 12:
                    self.errors.append(err_sample)
            elif status >= 500:
                self.err_5xx += 1
                if err_sample and len(self.errors) < 12:
                    self.errors.append(err_sample)


async def _jitter() -> None:
    lo, hi = JITTER_MS
    await asyncio.sleep(random.uniform(lo, hi) / 1000.0)


async def api(
    client: Any,
    metrics: Metrics,
    method: str,
    path: str,
    *,
    token: str | None = None,
    json_body: dict | None = None,
) -> tuple[int, Any]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    t0 = time.perf_counter()
    try:
        resp = await client.request(method, path, headers=headers, json=json_body)
        body: Any
        try:
            body = resp.json()
        except Exception:
            body = resp.text
        ms = (time.perf_counter() - t0) * 1000.0
        sample = None
        if resp.status_code >= 400:
            detail = body.get("detail") if isinstance(body, dict) else body
            sample = f"{method} {path} → {resp.status_code}: {detail!s}"[:240]
        await metrics.record(resp.status_code, ms, sample)
        return resp.status_code, body
    except Exception as exc:
        ms = (time.perf_counter() - t0) * 1000.0
        await metrics.record(599, ms, f"{method} {path} → EXC: {exc}"[:240])
        return 599, {"detail": str(exc)}


async def login_pin(client: Any, metrics: Metrics, pin: str, device: str) -> str:
    st, body = await api(
        client,
        metrics,
        "POST",
        "/api/auth/login-pin",
        json_body={"pin_code": pin, "device_id": device},
    )
    if st != 200 or not isinstance(body, dict) or "access_token" not in body:
        raise RuntimeError(f"PIN login failed pin={pin}: {st} {body}")
    return body["access_token"]


async def waiter_lifecycle(
    client: Any,
    metrics: Metrics,
    *,
    waiter_pin: str,
    cashier_pin: str,
    waiter_idx: int,
    cycle: int,
    table_ids: list[int],
    menu_item_id: int,
    item_price: float,
) -> None:
    """One full path: login → menu/tables → dine-in submit → addition → pay."""
    device = f"load-w{waiter_idx}-c{cycle}"
    await _jitter()
    w_token = await login_pin(client, metrics, waiter_pin, device)

    await _jitter()
    st, menu = await api(client, metrics, "GET", "/api/menu-items/?sort=asc", token=w_token)
    if st != 200 or not isinstance(menu, list) or not menu:
        raise RuntimeError(f"menu fetch failed: {st}")

    await _jitter()
    st, _zones = await api(client, metrics, "GET", "/api/tables/status", token=w_token)
    if st != 200:
        st, _zones = await api(client, metrics, "GET", "/api/tables/grid", token=w_token)
        if st != 200:
            raise RuntimeError(f"tables fetch failed: {st}")

    table_id = table_ids[waiter_idx % len(table_ids)]
    line = {
        "menu_item_id": menu_item_id,
        "quantity": 1,
        "selected_modifiers": [],
        "is_takeaway": False,
    }

    # 1) New dine-in order
    await _jitter()
    st, first = await api(
        client,
        metrics,
        "POST",
        "/api/orders/submit",
        token=w_token,
        json_body={
            "table_id": table_id,
            "order_type": "dine_in",
            "items": [line],
        },
    )
    if st != 200 or not isinstance(first, dict):
        raise RuntimeError(f"dine_in submit failed: {st} {first}")
    order_a = int(first["id"])

    # 2) "Addition": dine-in always creates a new Order ID on the same table
    await _jitter()
    st, second = await api(
        client,
        metrics,
        "POST",
        "/api/orders/submit",
        token=w_token,
        json_body={
            "table_id": table_id,
            "order_type": "dine_in",
            "items": [line],
        },
    )
    if st != 200 or not isinstance(second, dict):
        raise RuntimeError(f"dine_in addition failed: {st} {second}")
    order_b = int(second["id"])

    # 3) Takeaway create + append (true order_id addition path)
    await _jitter()
    cust = f"LoadGuest-w{waiter_idx}-c{cycle}"
    st, tw = await api(
        client,
        metrics,
        "POST",
        "/api/orders/submit",
        token=w_token,
        json_body={
            "table_id": None,
            "order_type": "takeaway",
            "customer_name": cust,
            "items": [line],
        },
    )
    if st != 200 or not isinstance(tw, dict):
        raise RuntimeError(f"takeaway create failed: {st} {tw}")
    tw_id = int(tw["id"])
    await _jitter()
    st, tw2 = await api(
        client,
        metrics,
        "POST",
        "/api/orders/submit",
        token=w_token,
        json_body={
            "order_id": tw_id,
            "table_id": None,
            "order_type": "takeaway",
            "customer_name": cust,
            "items": [line],
        },
    )
    if st != 200 or not isinstance(tw2, dict) or int(tw2.get("id", -1)) != tw_id:
        raise RuntimeError(f"takeaway append failed: {st} {tw2}")

    # 4) Dedicated cashier per waiter settles (CHECKOUT_ROLES). Unique PINs avoid
    # single-device session revoke races under concurrency.
    await _jitter()
    c_token = await login_pin(
        client, metrics, cashier_pin, f"load-cash-{waiter_idx}-c{cycle}"
    )
    methods = ("cash", "kpay", "mmqr")
    method = methods[cycle % 3]

    for oid, qty_lines in ((order_a, 1), (order_b, 1), (tw_id, 2)):
        await _jitter()
        total = item_price * qty_lines
        payload: dict[str, Any] = {
            "payment_method": method,
            "amount_tendered": total + 100.0 if method == "cash" else total,
            "issue_receipt": True,
            "cashier_name": f"Cashier{waiter_idx}",
        }
        st, paid = await api(
            client,
            metrics,
            "PUT",
            f"/api/orders/{oid}/checkout",
            token=c_token,
            json_body=payload,
        )
        if st != 200:
            raise RuntimeError(f"checkout {oid} {method} failed: {st} {paid}")


async def run_load(base_url: str) -> Metrics:
    import httpx

    metrics = Metrics()
    # Waiters 1100–1109, paired cashiers 2200–2209 (isolated seed; staging may override)
    waiter_pins = [f"{1100 + i:04d}" for i in range(NUM_WAITERS)]
    cashier_pins = [f"{2200 + i:04d}" for i in range(NUM_WAITERS)]

    timeout = httpx.Timeout(30.0, connect=5.0)
    async with httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout) as client:
        # Bootstrap with PIN role (cashier/waiter); admin/root require password login.
        boot_pin = os.environ.get("LOAD_TEST_BOOT_PIN", "1099")
        try:
            boot = await login_pin(client, metrics, boot_pin, "load-boot")
        except RuntimeError:
            boot = await login_pin(client, metrics, waiter_pins[0], "load-boot")
        st, menu = await api(client, metrics, "GET", "/api/menu-items/?sort=asc", token=boot)
        if st != 200 or not isinstance(menu, list) or not menu:
            raise SystemExit(f"Cannot load menu from {base_url}: {st} {menu}")
        item = next((m for m in menu if m.get("is_available") is not False), menu[0])
        menu_item_id = int(item["id"])
        item_price = float(item.get("price") or 1000.0)

        st, zones_body = await api(client, metrics, "GET", "/api/tables/status", token=boot)
        table_ids: list[int] = []
        if st == 200 and isinstance(zones_body, list):
            for zone in zones_body:
                for t in zone.get("tables") or []:
                    if t.get("id") is not None:
                        table_ids.append(int(t["id"]))
        if not table_ids:
            raise SystemExit(f"No tables available: {st} {zones_body}")

        async def one_waiter(i: int) -> None:
            pin = waiter_pins[i]
            cash_pin = cashier_pins[i]
            for c in range(CYCLES_PER_WAITER):
                try:
                    await waiter_lifecycle(
                        client,
                        metrics,
                        waiter_pin=pin,
                        cashier_pin=cash_pin,
                        waiter_idx=i,
                        cycle=c,
                        table_ids=table_ids,
                        menu_item_id=menu_item_id,
                        item_price=item_price,
                    )
                except Exception as exc:
                    async with metrics.lock:
                        if len(metrics.errors) < 12:
                            metrics.errors.append(f"waiter{i} cycle{c}: {exc}"[:240])

        t0 = time.perf_counter()
        await asyncio.gather(*[one_waiter(i) for i in range(NUM_WAITERS)])
        wall = time.perf_counter() - t0
        metrics.wall_s = wall  # type: ignore[attr-defined]
    return metrics


def print_report(metrics: Metrics) -> None:
    wall = getattr(metrics, "wall_s", 0.0)
    n = len(metrics.latencies_ms)
    total_req = metrics.ok_2xx + metrics.err_4xx + metrics.err_5xx
    avg = statistics.mean(metrics.latencies_ms) if metrics.latencies_ms else 0.0
    if metrics.latencies_ms:
        ordered = sorted(metrics.latencies_ms)
        p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
        mx = ordered[-1]
    else:
        p95 = mx = 0.0
    rps = (total_req / wall) if wall > 0 else 0.0
    print()
    print("=== Load test report ===")
    print(f"Waiters × cycles     : {NUM_WAITERS} × {CYCLES_PER_WAITER}")
    print(f"Total wall time      : {wall:.3f}s")
    print(f"Requests recorded    : {total_req} (samples={n})")
    print(f"Requests/sec         : {rps:.1f}")
    print(f"2xx success          : {metrics.ok_2xx}")
    print(f"4xx client errors    : {metrics.err_4xx}")
    print(f"5xx / transport      : {metrics.err_5xx}")
    print(f"Avg latency (ms)     : {avg:.1f}")
    print(f"P95 latency (ms)     : {p95:.1f}")
    print(f"Max latency (ms)     : {mx:.1f}")
    if metrics.errors:
        print("Sample errors:")
        for e in metrics.errors:
            print(f"  - {e}")
    else:
        print("Sample errors         : (none)")
    print("========================")


def _mock_printers() -> None:
    """Prevent ESC/POS USB/LAN/win32 from hanging under load."""

    async def _ok(*_a, **_k):
        return None

    def _noop(*_a, **_k):
        return None

    import services.printing.print_jobs as print_jobs
    import services.printing.service as print_service

    print_jobs.dispatch_kitchen_ticket = _ok  # type: ignore[assignment]
    print_jobs.dispatch_cashier_receipt = _ok  # type: ignore[assignment]
    print_service.send_network_ticket = _noop  # type: ignore[assignment]
    print_service.print_image_to_network = _noop  # type: ignore[assignment]


def _seed_isolated_db() -> None:
    from auth import hash_password
    from database import SessionLocal
    from models import Category, MenuItem, Table, TableStatus, User, Zone

    db = SessionLocal()
    try:
        users = [
            User(username="root", role="root", password_hash=hash_password("root123")),
            User(username="admin", role="admin", password_hash=hash_password("admin123")),
            # PIN-capable bootstrap identity (not used as a concurrent device)
            User(
                username="boot",
                role="cashier",
                password_hash="x",
                pin_code="1099",
            ),
        ]
        for i in range(NUM_WAITERS):
            users.append(
                User(
                    username=f"waiter{i}",
                    role="waiter",
                    password_hash="x",
                    pin_code=f"{1100 + i:04d}",
                )
            )
            users.append(
                User(
                    username=f"cashier{i}",
                    role="cashier",
                    password_hash="x",
                    pin_code=f"{2200 + i:04d}",
                )
            )
        db.add_all(users)
        zone = Zone(name="LoadZone")
        db.add(zone)
        db.flush()
        for i in range(NUM_WAITERS):
            db.add(Table(name=f"L{i+1}", zone_id=zone.id, status=TableStatus.available))
        cat = Category(name="LoadCat", printer_route="food")
        db.add(cat)
        db.flush()
        db.add(
            MenuItem(
                name="Load Tea",
                price=1000.0,
                category_id=cat.id,
                is_available=True,
                track_stock=False,
                stock_qty=0,
                modifiers_config=[],
            )
        )
        db.commit()
    finally:
        db.close()


def run_isolated() -> int:
    tmp = tempfile.mkdtemp(prefix="pos-load-")
    db_path = os.path.join(tmp, "load.db")
    print_dir = os.path.join(tmp, "print-out")
    os.makedirs(print_dir, exist_ok=True)
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["KITCHEN_PRINT_OUTPUT_DIR"] = print_dir
    # Force re-import of database/main with new URL
    for mod in list(sys.modules):
        if mod == "database" or mod.startswith("database.") or mod == "main":
            del sys.modules[mod]

    from sqlalchemy import event

    import database as database_mod

    @event.listens_for(database_mod.engine, "connect")
    def _pragma(dbapi_conn, _connection_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=8000")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

    _mock_printers()

    import uvicorn
    from database import Base, engine

    Base.metadata.create_all(bind=engine)
    _seed_isolated_db()

    # Import app after DB + mocks ready
    import main as main_mod

    _mock_printers()  # again in case print_jobs was rebound during import

    port = random.randint(18000, 19000)
    config = uvicorn.Config(
        main_mod.app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="on",
    )
    server = uvicorn.Server(config)

    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    print(f"Isolated server: {base}  db={db_path}")

    # Wait until accepting
    import httpx

    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base}/api/categories/", timeout=1.0)
            if r.status_code in (200, 401, 403):
                break
        except Exception:
            time.sleep(0.15)
    else:
        print("Server failed to start", file=sys.stderr)
        server.should_exit = True
        return 2

    try:
        metrics = asyncio.run(run_load(base))
        print_report(metrics)
        return 1 if metrics.err_5xx else 0
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        try:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="POS concurrent waiter load test")
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="Boot temp SQLite + ephemeral FastAPI (default if --url omitted)",
    )
    parser.add_argument(
        "--url",
        type=str,
        default=None,
        help="Base URL of a running server, e.g. http://127.0.0.1:8000",
    )
    args = parser.parse_args()

    try:
        import httpx  # noqa: F401
    except ImportError:
        print("Installing httpx …")
        import subprocess

        subprocess.check_call([sys.executable, "-m", "pip", "install", "httpx"])

    if args.url:
        print(f"Load test against {args.url}")
        metrics = asyncio.run(run_load(args.url))
        print_report(metrics)
        return 1 if metrics.err_5xx else 0

    # Default: isolated
    return run_isolated()


if __name__ == "__main__":
    raise SystemExit(main())
