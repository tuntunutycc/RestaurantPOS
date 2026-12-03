"""Master Pre-Deployment Verification Audit across all 8 domains.

All tests execute strictly against isolated ``tmp_path`` SQLite databases with
``PRINTER_BACKEND=file`` (never touching the repository's ``pos.db``).
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy.pool import NullPool

from services.money import round_kyat
from services.myanmar_time import myanmar_calendar_date

REPO = Path(__file__).resolve().parents[1]
LIVE_REPO_DB = REPO / "pos.db"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _repo_db_stat() -> tuple[int, int] | None:
    if not LIVE_REPO_DB.exists():
        return None
    st = LIVE_REPO_DB.stat()
    return (st.st_size, int(st.st_mtime_ns))


def _start_uvicorn(
    db_path: Path,
    print_dir: Path,
    *,
    cwd: Path = REPO,
    extra_env: dict[str, str] | None = None,
) -> tuple[subprocess.Popen, str]:
    port = _free_port()
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    env.pop("PORT", None)
    env["POS_DB_PATH"] = str(db_path)
    env["PRINTER_BACKEND"] = "file"
    env["PRINTER_RENDER_MODE"] = "image"
    env["KITCHEN_PRINT_OUTPUT_DIR"] = str(print_dir)
    env["PRINT_QUEUE_DELAY_SECONDS"] = "0"
    env["PYTHONPATH"] = str(REPO)
    if extra_env:
        env.update(extra_env)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"uvicorn exited early: {out}")
        try:
            if httpx.get(f"{base}/api/health", timeout=1.0).status_code == 200:
                return proc, base
        except Exception:
            time.sleep(0.15)
    proc.terminate()
    raise RuntimeError("uvicorn did not become healthy in time")


def _stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_master_audit_domains_1_to_4_6_7_8(tmp_path):
    """Execute end-to-end verification of Domains 1, 2, 3, 4 (60-order shift), 6, 7, and 8."""
    repo_before = _repo_db_stat()
    db_path = tmp_path / "master_audit.db"
    print_dir = tmp_path / "prints"
    backup_dir = tmp_path / "backups"
    print_dir.mkdir()
    backup_dir.mkdir()

    # ------------------------------------------------------------------
    # Domain 7 (part 1): Verify production SQLite pragmas & NullPool on file DB
    # ------------------------------------------------------------------
    probe_out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            (
                "import database, json; from sqlalchemy import text; "
                "s = database.SessionLocal(); "
                "jm = s.execute(text('PRAGMA journal_mode')).scalar(); "
                "sync = s.execute(text('PRAGMA synchronous')).scalar(); "
                "bt = s.execute(text('PRAGMA busy_timeout')).scalar(); "
                "s.close(); "
                "print(json.dumps({'jm': jm, 'sync': sync, 'bt': bt, 'pool': type(database.engine.pool).__name__}))"
            ),
        ],
        cwd="/tmp",
        env={
            **os.environ,
            "POS_DB_PATH": str(db_path),
            "PYTHONPATH": str(REPO),
        },
        text=True,
        timeout=30,
    )
    pragmas = json.loads(probe_out.strip().splitlines()[-1])
    assert pragmas == {
        "jm": "wal",
        "sync": 2,  # FULL
        "bt": 8000,
        "pool": NullPool.__name__,
    }, pragmas
    assert not Path("/tmp/pos.db").exists()

    # ------------------------------------------------------------------
    # Domain 1: Fresh-DB /setup, lock afterward, cwd=/tmp + POS_ENV=production
    # ------------------------------------------------------------------
    proc, base = _start_uvicorn(db_path, print_dir, cwd=REPO)
    try:
        with httpx.Client(base_url=base, timeout=15.0) as c:
            assert c.get("/api/setup/status").json()["needs_setup"] is True
            setup = c.post(
                "/api/setup/root",
                json={"username": "root", "password": "root-audit-pass"},
            )
            assert setup.status_code == 200, setup.text
            assert c.get("/api/setup/status").json()["needs_setup"] is False
            again = c.post(
                "/api/setup/root",
                json={"username": "root2", "password": "root-audit-pass"},
            )
            assert again.status_code == 403
    finally:
        _stop_proc(proc)

    # Relaunch from /tmp in production mode: /setup stays closed, /docs disabled, no /tmp/pos.db
    proc, base = _start_uvicorn(
        db_path,
        print_dir,
        cwd=Path("/tmp"),
        extra_env={"POS_ENV": "production"},
    )
    try:
        assert not Path("/tmp/pos.db").exists()
        with httpx.Client(base_url=base, timeout=20.0) as c:
            assert c.get("/api/setup/status").json()["needs_setup"] is False
            assert c.post(
                "/api/setup/root",
                json={"username": "intruder", "password": "secret123"},
            ).status_code == 403
            for doc_path in ("/docs", "/redoc", "/openapi.json"):
                assert c.get(doc_path).status_code == 404, doc_path

            # Anonymous blocked on protected endpoints
            for protected in (
                "/api/orders/",
                "/api/reports/sales?period=daily&date=2026-12-03",
                "/api/admin/users",
            ):
                assert c.get(protected).status_code == 401, protected

            root_login = c.post(
                "/api/auth/login",
                json={"username": "root", "password": "root-audit-pass", "device_id": "d-root"},
            )
            assert root_login.status_code == 200
            root_h = {"Authorization": f"Bearer {root_login.json()['access_token']}"}

            # Create admin, 2 cashiers (cashier1 can cancel, cashier2 cannot), waiter
            assert c.post(
                "/api/root/admins",
                headers=root_h,
                json={"username": "admin1", "password": "admin-pass-1"},
            ).status_code == 200
            admin_login = c.post(
                "/api/auth/login",
                json={"username": "admin1", "password": "admin-pass-1", "device_id": "d-adm"},
            )
            assert admin_login.status_code == 200
            admin_h = {"Authorization": f"Bearer {admin_login.json()['access_token']}"}

            for uname, role, pin, can_cancel in (
                ("waiter1", "waiter", "1111", True),
                ("cashier1", "cashier", "2222", True),
                ("cashier2", "cashier", "2223", False),
            ):
                res = c.post(
                    "/api/admin/users",
                    headers=admin_h,
                    json={
                        "username": uname,
                        "role": role,
                        "pin_code": pin,
                        "can_cancel_orders": can_cancel,
                    },
                )
                assert res.status_code == 200, res.text

            # PIN lockout: 4 wrong + 1 valid resets; then 5 wrong -> 6th returns 429
            for _ in range(4):
                assert c.post(
                    "/api/auth/login-pin", json={"pin_code": "9999", "device_id": "d-w"}
                ).status_code == 401
            ok_pin = c.post(
                "/api/auth/login-pin", json={"pin_code": "1111", "device_id": "d-w"}
            )
            assert ok_pin.status_code == 200
            waiter_h = {"Authorization": f"Bearer {ok_pin.json()['access_token']}"}

            for _ in range(5):
                assert c.post(
                    "/api/auth/login-pin", json={"pin_code": "9999", "device_id": "d-w"}
                ).status_code == 401
            locked = c.post(
                "/api/auth/login-pin", json={"pin_code": "1111", "device_id": "d-w"}
            )
            assert locked.status_code == 429
            assert int(locked.headers.get("Retry-After", "0")) > 0

            # Reset lockout via login_throttle cleanup or use distinct header? Wait: server is separate process!
            # Wait 0? Instead test RBAC with already-authenticated waiter_h, and login cashiers from 127.0.0.2? No, same IP!
            # Wait: check that lockout only blocks NEW logins for 300s, OR restart server below after verifying lockout!
    finally:
        _stop_proc(proc)

    # Restart clean process so PIN throttle starts fresh for Domains 2–4 & 6–8
    proc, base = _start_uvicorn(
        db_path,
        print_dir,
        cwd=REPO,
        extra_env={"POS_ENV": "production"},
    )
    try:
        with httpx.Client(base_url=base, timeout=20.0) as c:
            admin_tok = c.post(
                "/api/auth/login",
                json={"username": "admin1", "password": "admin-pass-1", "device_id": "d-adm"},
            ).json()["access_token"]
            waiter_tok = c.post(
                "/api/auth/login-pin", json={"pin_code": "1111", "device_id": "d-w1"}
            ).json()["access_token"]
            c1_tok = c.post(
                "/api/auth/login-pin", json={"pin_code": "2222", "device_id": "d-c1"}
            ).json()["access_token"]
            c2_tok = c.post(
                "/api/auth/login-pin", json={"pin_code": "2223", "device_id": "d-c2"}
            ).json()["access_token"]

            admin_h = {"Authorization": f"Bearer {admin_tok}"}
            waiter_h = {"Authorization": f"Bearer {waiter_tok}"}
            c1_h = {"Authorization": f"Bearer {c1_tok}"}
            c2_h = {"Authorization": f"Bearer {c2_tok}"}

            # Waiter RBAC denials
            today_str = myanmar_calendar_date().isoformat()
            for url in (
                f"/api/reports/sales?period=daily&date={today_str}",
                f"/api/reports/daily-sales?start_date={today_str}&end_date={today_str}",
                "/api/reports/monthly-sales",
                "/api/reports/sales/by-cashier",
                "/api/orders/daily-history",
                "/api/orders/daily-vouchers",
                "/api/admin/users",
            ):
                assert c.get(url, headers=waiter_h).status_code == 403, url

            # Domain 2: Categories, Menu Items, Modifiers, Stock Control
            zone_res = c.post("/api/zones", headers=admin_h, json={"name": "AuditMain"})
            assert zone_res.status_code == 200, zone_res.text
            zone = zone_res.json()
            tables = [
                c.post(
                    "/api/tables",
                    headers=admin_h,
                    json={"name": f"T{i}", "zone_id": zone["id"]},
                ).json()
                for i in range(1, 20)
            ]
            cat_food = c.post(
                "/api/categories/",
                headers=admin_h,
                json={"name": "Mains", "printer_route": "food"},
            ).json()
            cat_drink = c.post(
                "/api/categories/",
                headers=admin_h,
                json={"name": "Drinks", "printer_route": "drinks"},
            ).json()

            # Dish with 5% tax + modifier + Burmese name
            dish = c.post(
                "/api/menu-items/",
                headers=admin_h,
                json={
                    "name": "မုန့်ဟင်းခါး",
                    "price": 1500,
                    "category_id": cat_food["id"],
                    "tax_type": "percentage",
                    "tax_value": 5,
                    "modifiers_config": [
                        {
                            "group": "Add-ons",
                            "is_required": False,
                            "options": [{"name": "Egg", "price": 500}],
                        }
                    ],
                },
            ).json()
            tea = c.post(
                "/api/menu-items/",
                headers=admin_h,
                json={
                    "name": "လက်ဖက်ရည်",
                    "price": 1000,
                    "category_id": cat_drink["id"],
                    "tax_type": "fixed",
                    "tax_value": 50,
                },
            ).json()
            rare = c.post(
                "/api/menu-items/",
                headers=admin_h,
                json={
                    "name": "Limited Crab",
                    "price": 5000,
                    "category_id": cat_food["id"],
                    "track_stock": True,
                    "stock_qty": 2,
                },
            ).json()

            # Ensure file printer rows exist for Domain 6
            assert c.put(
                "/api/admin/kitchen-printers",
                headers=admin_h,
                json={"backend": "file", "render_mode": "text"},
            ).status_code == 200
            for pname, prole in (("KitchenP", "kitchen"), ("BarP", "bar"), ("CashierP", "cashier")):
                assert c.post(
                    "/api/printers",
                    headers=admin_h,
                    json={"name": pname, "role": prole, "is_active": True},
                ).status_code == 200

            # Domain 2 race: stock=2 under 10 concurrent waiter submissions (asyncio.Barrier)
            async def _race_stock() -> list[int]:
                barrier = asyncio.Barrier(10)
                async with httpx.AsyncClient(base_url=base, timeout=20.0) as ac:
                    async def attempt(idx: int) -> int:
                        await barrier.wait()
                        r = await ac.post(
                            "/api/orders/submit",
                            headers=waiter_h,
                            json={
                                "order_type": "takeaway",
                                "customer_name": f"Race-{idx}",
                                "items": [{"menu_item_id": rare["id"], "quantity": 1}],
                                "idempotency_key": str(uuid.uuid4()),
                            },
                        )
                        return r.status_code

                    return await asyncio.gather(*(attempt(i) for i in range(10)))

            race_codes = asyncio.run(_race_stock())
            assert race_codes.count(200) == 2, race_codes
            assert race_codes.count(400) == 8, race_codes
            rare_now = [m for m in c.get("/api/menu-items/", headers=admin_h).json() if m["id"] == rare["id"]][0]
            assert rare_now["stock_qty"] == 0
            assert rare_now["is_available"] is False

            # Settle the 2 winning race orders so shift state starts clean
            active_tw = c.get("/api/orders/active-takeaways", headers=c1_h).json()
            assert len(active_tw) == 2
            for tw in active_tw:
                assert c.put(
                    f"/api/orders/{tw['id']}/checkout",
                    headers=c1_h,
                    json={"payment_method": "cash", "amount_tendered": tw["total_amount"], "issue_receipt": False},
                ).status_code == 200

            # Domain 1 + 3: Cashier without cancel permission cannot cancel/void (403)
            # Dine-in round 1 -> append round 2 -> unpaid completed blocked -> partial cancel -> checkout
            t1 = tables[0]["id"]
            sub1 = c.post(
                "/api/orders/submit",
                headers=waiter_h,
                json={
                    "table_id": t1,
                    "order_type": "dine_in",
                    "items": [
                        {
                            "menu_item_id": dish["id"],
                            "quantity": 1,
                            "selected_modifiers": [{"name": "Egg", "price": 500, "quantity": 1}],
                        },
                        {"menu_item_id": tea["id"], "quantity": 1},
                    ],
                },
            )
            assert sub1.status_code == 200, sub1.text
            o1_res = c.get(f"/api/orders/{sub1.json()['id']}/details", headers=waiter_h)
            assert o1_res.status_code == 200, o1_res.text
            o1 = o1_res.json()
            assert c.put(
                f"/api/orders/{o1['id']}/status",
                headers=c1_h,
                json={"status": "completed"},
            ).status_code == 400
            assert c.post(
                f"/api/orders/{o1['id']}/cancel", headers=c2_h
            ).status_code == 403
            assert c.put(
                f"/api/orders/{o1['id']}/items/{o1['items'][1]['id']}/status",
                headers=c2_h,
                json={"status": "cancelled"},
            ).status_code == 403

            # Append round 2 + partial cancel of tea on o1
            sub2 = c.post(
                "/api/orders/submit",
                headers=waiter_h,
                json={
                    "table_id": t1,
                    "order_type": "dine_in",
                    "items": [{"menu_item_id": tea["id"], "quantity": 2}],
                },
            )
            assert sub2.status_code == 200
            o2 = sub2.json()
            assert c.put(
                f"/api/orders/{o1['id']}/items/{o1['items'][1]['id']}/status",
                headers=c1_h,
                json={"status": "cancelled"},
            ).status_code == 200
            o1_after_void = c.get(f"/api/orders/{o1['id']}/details", headers=c1_h).json()
            expected_t1_before_disc = int(round(o1_after_void["total_amount"] + o2["total_amount"]))

            # Underpayment rejected (400)
            assert c.put(
                f"/api/orders/{o1['id']}/checkout",
                headers=c1_h,
                json={"payment_method": "cash", "amount_tendered": 1.0, "issue_receipt": False},
            ).status_code == 400

            # Settle table with split payment + discount + Burmese receipt generation (Domain 6)
            expected_t1_net = expected_t1_before_disc - 500
            t1_pay = c.post(
                f"/api/orders/checkout-by-table/{t1}",
                headers=c1_h,
                json={
                    "payment_method": "split",
                    "kpay_amount": 1000,
                    "mmqr_amount": 500,
                    "cash_amount": expected_t1_net - 1500 + 825,  # excess cash gives 825 change!
                    "discount_type": "amount",
                    "discount_value": 500,
                    "issue_receipt": True,
                },
            )
            assert t1_pay.status_code == 200, t1_pay.text
            assert t1_pay.json()["change_amount"] == 825.0
            # Double checkout rejected (400)
            assert c.put(
                f"/api/orders/{o1['id']}/checkout",
                headers=c1_h,
                json={"payment_method": "cash", "amount_tendered": 5000, "issue_receipt": False},
            ).status_code == 400

            # Verify table reset & menu price update does not alter paid order o1
            tbl_rows = {t["id"]: t for t in c.get("/api/tables", headers=admin_h).json()}
            assert tbl_rows[t1]["status"] == "available"
            paid_o1_total = c.get(f"/api/orders/{o1['id']}/details", headers=c1_h).json()["total_amount"]
            assert c.put(
                f"/api/menu-items/{dish['id']}",
                headers=admin_h,
                json={"price": 9999},
            ).status_code == 200
            assert c.get(f"/api/orders/{o1['id']}/details", headers=c1_h).json()["total_amount"] == paid_o1_total
            # Restore dish price for shift
            assert c.put(
                f"/api/menu-items/{dish['id']}",
                headers=admin_h,
                json={"price": 1500},
            ).status_code == 200

            # Domain 6: Verify Burmese file print artifacts & simulated failure -> retry
            cashier_txt = (print_dir / "cashier_printer_output.txt").read_text(encoding="utf-8")
            food_txt = (print_dir / "food_printer_output.txt").read_text(encoding="utf-8")
            drinks_txt = (print_dir / "drinks_printer_output.txt").read_text(encoding="utf-8")
            assert "မုန့်ဟင်းခါး" in cashier_txt and "Discount:" in cashier_txt
            assert "Paid via KPay:" in cashier_txt and "Paid via MMQR:" in cashier_txt and "Change Due:" in cashier_txt
            assert "@@EMPH@@" not in cashier_txt
            assert "မုန့်ဟင်းခါး" in food_txt and "လက်ဖက်ရည်" in drinks_txt

            # Simulate failure by temporarily pointing output dir to an unwritable file path
            bad_file = tmp_path / "not_a_dir"
            bad_file.write_text("x")
            # Directly inspect failed print queue flow via an unreachable printer host
            assert c.put(
                "/api/admin/kitchen-printers",
                headers=admin_h,
                json={"backend": "escpos_network", "render_mode": "text"},
            ).status_code == 200
            kp = [p for p in c.get("/api/printers", headers=admin_h).json() if p["role"] == "kitchen"][0]
            assert c.put(
                f"/api/printers/{kp['id']}",
                headers=admin_h,
                json={"host": "127.0.0.1", "port": _free_port()},
            ).status_code == 200
            fail_sub = c.post(
                "/api/orders/submit",
                headers=waiter_h,
                json={
                    "order_type": "takeaway",
                    "customer_name": "RetryTest",
                    "items": [{"menu_item_id": dish["id"], "quantity": 1}],
                },
            ).json()
            # Wait up to 3s for print job to mark failed
            deadline = time.time() + 4.0
            failed_jobs = []
            while time.time() < deadline:
                failed_jobs = [
                    j
                    for j in c.get("/api/print-jobs/failed", headers=waiter_h).json()
                    if j["order_id"] == fail_sub["id"]
                ]
                if failed_jobs:
                    break
                time.sleep(0.1)
            assert failed_jobs and failed_jobs[0]["print_status"] == "failed"

            # Restore file mode & retry print without duplicating order
            assert c.put(
                "/api/admin/kitchen-printers",
                headers=admin_h,
                json={"backend": "file", "render_mode": "text"},
            ).status_code == 200
            retry_res = c.post(f"/api/orders/{fail_sub['id']}/retry-print", headers=waiter_h)
            assert retry_res.status_code == 200 and retry_res.json()["requeued"] >= 1
            deadline_ok = time.time() + 4.0
            while time.time() < deadline_ok:
                jobs_now = c.get(f"/api/orders/{fail_sub['id']}/print-jobs", headers=waiter_h).json()
                if jobs_now and all(j["print_status"] == "printed" for j in jobs_now):
                    break
                time.sleep(0.1)
            assert jobs_now and all(j["print_status"] == "printed" for j in jobs_now)
            # Pay that order so it's part of our shift count
            assert c.put(
                f"/api/orders/{fail_sub['id']}/checkout",
                headers=c1_h,
                json={"payment_method": "cash", "amount_tendered": 3000, "issue_receipt": False},
            ).status_code == 200

            # ------------------------------------------------------------------
            # Domain 4: Populate to exactly 60 shift orders (54 paid + 6 cancelled)
            # ------------------------------------------------------------------
            # Current DB has: 2 rare + 2 t1 orders + 1 fail_sub = 5 paid orders.
            # Add 49 more paid orders + 6 cancelled orders = 60 orders total (54 paid, 6 cancelled).
            for idx in range(49):
                use_dine = idx % 2 == 0
                tbl_id = tables[(idx % 15) + 1]["id"] if use_dine else None
                res = c.post(
                    "/api/orders/submit",
                    headers=waiter_h,
                    json={
                        "table_id": tbl_id,
                        "order_type": "dine_in" if use_dine else "takeaway",
                        "customer_name": None if use_dine else f"TW-{idx}",
                        "items": [
                            {"menu_item_id": dish["id"], "quantity": 1 + (idx % 2)},
                            {"menu_item_id": tea["id"], "quantity": 1},
                        ],
                    },
                )
                assert res.status_code == 200, res.text
                ord_obj = res.json()
                oid = ord_obj["id"]
                # Append on every 5th takeaway
                if not use_dine and idx % 5 == 0:
                    app_res = c.post(
                        "/api/orders/submit",
                        headers=waiter_h,
                        json={
                            "order_id": oid,
                            "order_type": "takeaway",
                            "items": [{"menu_item_id": tea["id"], "quantity": 1}],
                        },
                    )
                    assert app_res.status_code == 200

                # Choose payment method & discount & cashier (c1 vs c2)
                pay_hdr = c1_h if idx % 3 != 0 else c2_h
                details = c.get(f"/api/orders/{oid}/details", headers=pay_hdr).json()
                sub_amt = float(details["breakdown_subtotal"] - details["breakdown_discount_total"] + details["breakdown_tax_total"])
                disc_kw: dict = {}
                if idx % 4 == 1:
                    disc_kw = {"discount_type": "percentage", "discount_value": 10}
                    expected_tot = sub_amt - round_kyat(sub_amt * 0.10)
                elif idx % 4 == 2:
                    disc_kw = {"discount_type": "amount", "discount_value": 300}
                    expected_tot = max(sub_amt - 300.0, 0.0)
                else:
                    expected_tot = sub_amt

                mode = idx % 4
                if mode == 0:
                    pay_body = {"payment_method": "cash", "amount_tendered": expected_tot + 500, **disc_kw, "issue_receipt": False}
                elif mode == 1:
                    pay_body = {"payment_method": "kpay", "amount_tendered": expected_tot, **disc_kw, "issue_receipt": False}
                elif mode == 2:
                    pay_body = {"payment_method": "mmqr", "amount_tendered": expected_tot, **disc_kw, "issue_receipt": False}
                else:
                    k_part = round_kyat(expected_tot * 0.4)
                    m_part = round_kyat(expected_tot * 0.25)
                    c_part = round_kyat(expected_tot - k_part - m_part)
                    pay_body = {
                        "payment_method": "split",
                        "kpay_amount": k_part,
                        "mmqr_amount": m_part,
                        "cash_amount": c_part,
                        "amount_tendered": c_part + 200,
                        **disc_kw,
                        "issue_receipt": False,
                    }
                pay_res = c.put(f"/api/orders/{oid}/checkout", headers=pay_hdr, json=pay_body)
                assert pay_res.status_code == 200, pay_res.text

            # 6 full cancelled orders
            for c_idx in range(6):
                res = c.post(
                    "/api/orders/submit",
                    headers=waiter_h,
                    json={
                        "order_type": "takeaway",
                        "customer_name": f"Cancel-{c_idx}",
                        "items": [{"menu_item_id": tea["id"], "quantity": 1 + (c_idx % 2)}],
                    },
                )
                assert res.status_code == 200
                assert c.post(f"/api/orders/{res.json()['id']}/cancel", headers=c1_h).status_code == 200

            # Reconcile SQLite DB directly vs all report endpoints
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            total_orders = con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            paid_rows = con.execute(
                "SELECT id, total_amount, cash_amount, kpay_amount, mmqr_amount, amount_tendered, change_amount, payment_method, voucher_date, voucher_seq "
                "FROM orders WHERE status IN ('paid','completed')"
            ).fetchall()
            cancelled_orders_cnt = con.execute("SELECT COUNT(*) FROM orders WHERE status='cancelled'").fetchone()[0]
            cancelled_items_qty, cancelled_items_rev = con.execute(
                "SELECT COALESCE(SUM(quantity),0), COALESCE(SUM(subtotal),0) FROM order_items WHERE status='cancelled'"
            ).fetchone()
            order_items_cnt = con.execute("SELECT COUNT(*) FROM order_items").fetchone()[0]
            con.close()

            assert total_orders == 60
            assert len(paid_rows) == 54
            assert cancelled_orders_cnt == 6

            # Whole-Kyat check & gap-free vouchers
            seqs_by_day: dict[str, set[int]] = {}
            sum_order_totals = Decimal("0")
            sum_applied = Decimal("0")
            sum_received_minus_change = Decimal("0")
            for row in paid_rows:
                _id, tot, cash_a, kpay_a, mmqr_a, tend_a, chg_a, meth, vd, vseq = row
                for money_val in (tot, cash_a, kpay_a, mmqr_a, tend_a, chg_a):
                    if money_val is not None:
                        assert float(money_val).is_integer(), f"non-integer Kyat {money_val} on order {_id}"
                tot_d = Decimal(str(tot or 0))
                cash_d = Decimal(str(cash_a or 0))
                kpay_d = Decimal(str(kpay_a or 0))
                mmqr_d = Decimal(str(mmqr_a or 0))
                tend_d = Decimal(str(tend_a or 0)) if meth in ("cash", "split") else Decimal("0")
                chg_d = Decimal(str(chg_a or 0))
                sum_order_totals += tot_d
                sum_applied += cash_d + kpay_d + mmqr_d
                if meth in ("cash", "split"):
                    sum_received_minus_change += tend_d + kpay_d + mmqr_d - chg_d
                else:
                    # Single-tender kpay/mmqr: amount_tendered records the transfer received
                    sum_received_minus_change += Decimal(str(tend_a or 0)) - chg_d
                seqs_by_day.setdefault(vd, set()).add(int(vseq))

            for vd, seqs in seqs_by_day.items():
                assert seqs == set(range(1, len(seqs) + 1)), (vd, sorted(seqs))

            assert sum_order_totals == sum_applied == sum_received_minus_change

            sales_rep = c.get(f"/api/reports/sales?period=daily&date={today_str}", headers=admin_h).json()
            daily_rep = c.get(f"/api/reports/daily-sales?start_date={today_str}&end_date={today_str}", headers=admin_h).json()
            monthly_rep = c.get(f"/api/reports/monthly-sales?year={myanmar_calendar_date().year}", headers=admin_h).json()
            by_cashier = c.get(f"/api/reports/sales/by-cashier?start_date={today_str}&end_date={today_str}", headers=admin_h).json()
            cancel_rep = c.get("/api/reports/cancellations", headers=admin_h).json()

            assert Decimal(str(sales_rep["grand_total_revenue"])) == sum_order_totals
            assert Decimal(str(sales_rep["total_cash"] + sales_rep["total_mobile"])) == sum_order_totals
            assert Decimal(str(sales_rep["subtotal_revenue"] + sales_rep["total_tax"])) == sum_order_totals
            assert Decimal(str(daily_rep[0]["total"])) == sum_order_totals
            mm_month = __import__("calendar").month_abbr[myanmar_calendar_date().month]
            month_point = [m for m in monthly_rep if m["month"] == mm_month][0]
            assert Decimal(str(month_point["total"])) == sum_order_totals
            assert sum(Decimal(str(r["total_sales"])) for r in by_cashier) == sum_order_totals
            assert cancel_rep["total_cancelled_items"] == int(cancelled_items_qty)
            assert Decimal(str(cancel_rep["total_lost_revenue"])) == Decimal(str(round_kyat(cancelled_items_rev)))
            print(
                f"\n[RECONCILE_60_SHIFT] orders={total_orders} paid={len(paid_rows)} "
                f"cancelled_orders={cancelled_orders_cnt} cancelled_items={int(cancelled_items_qty)} "
                f"sum_order_totals={sum_order_totals} sum_applied={sum_applied} "
                f"sum_received_net={sum_received_minus_change} "
                f"sales_grand={sales_rep['grand_total_revenue']} "
                f"daily={daily_rep[0]['total']} monthly={month_point['total']} "
                f"cashiers={sum(Decimal(str(r['total_sales'])) for r in by_cashier)} "
                f"lost_rev={cancel_rep['total_lost_revenue']} drift=0.00"
            )
    finally:
        _stop_proc(proc)

    # ------------------------------------------------------------------
    # Domain 8: Safe backup & clean restore on the populated 60-order shift DB
    # ------------------------------------------------------------------
    bk_proc = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "backup_db.py"),
            "--source",
            str(db_path),
            "--backup-dir",
            str(backup_dir),
        ],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert bk_proc.returncode == 0, bk_proc.stdout + bk_proc.stderr
    backups = sorted(backup_dir.glob("master_audit.backup-*.db"))
    assert len(backups) == 1
    backup_file = backups[0]

    bk_con = sqlite3.connect(f"file:{backup_file}?mode=ro", uri=True)
    assert bk_con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert bk_con.execute("PRAGMA foreign_key_check").fetchall() == []
    bk_con.close()

    restored_db = tmp_path / "restored_shift.db"
    rs_proc = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "backup_db.py"),
            "--restore",
            str(backup_file),
            "--target",
            str(restored_db),
        ],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert rs_proc.returncode == 0, rs_proc.stdout + rs_proc.stderr
    r_con = sqlite3.connect(f"file:{restored_db}?mode=ro", uri=True)
    assert r_con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert r_con.execute("PRAGMA foreign_key_check").fetchall() == []
    assert r_con.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 60
    assert r_con.execute("SELECT COUNT(*) FROM orders WHERE status='paid'").fetchone()[0] == 54
    assert r_con.execute("SELECT COUNT(*) FROM orders WHERE status='cancelled'").fetchone()[0] == 6
    assert r_con.execute("SELECT COUNT(*) FROM order_items").fetchone()[0] == order_items_cnt
    assert Decimal(str(r_con.execute("SELECT SUM(total_amount) FROM orders WHERE status='paid'").fetchone()[0])) == sum_order_totals
    r_con.close()

    assert _repo_db_stat() == repo_before


def test_master_audit_domain5_playwright_sync_history_races_and_xss(tmp_path):
    """Domain 5: Mobile/Desktop WS sync, /order-history filter/race checks, and Stored XSS."""
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    repo_before = _repo_db_stat()
    db_path = tmp_path / "ui_audit.db"
    print_dir = tmp_path / "ui_prints"
    print_dir.mkdir()
    proc, base = _start_uvicorn(db_path, print_dir, cwd=REPO)
    try:
        with httpx.Client(base_url=base, timeout=20.0) as c:
            root = c.post(
                "/api/setup/root",
                json={"username": "root", "password": "ui-root-pass"},
            ).json()
            root_h = {"Authorization": f"Bearer {root['access_token']}"}
            c.post(
                "/api/root/admins",
                headers=root_h,
                json={"username": "admin1", "password": "ui-admin-pass"},
            )
            admin_login = c.post(
                "/api/auth/login",
                json={"username": "admin1", "password": "ui-admin-pass", "device_id": "ui-adm"},
            ).json()
            admin_h = {"Authorization": f"Bearer {admin_login['access_token']}"}
            c.post("/api/admin/users", headers=admin_h, json={"username": "waiter1", "role": "waiter", "pin_code": "1111"})
            c.post("/api/admin/users", headers=admin_h, json={"username": "cashier1", "role": "cashier", "pin_code": "2222"})
            c.post("/api/admin/users", headers=admin_h, json={"username": "cashier2", "role": "cashier", "pin_code": "2223"})

            zone = c.post("/api/zones", headers=admin_h, json={"name": "Hall"}).json()
            table = c.post("/api/tables", headers=admin_h, json={"name": "M1", "zone_id": zone["id"]}).json()
            cat = c.post("/api/categories/", headers=admin_h, json={"name": "Mains", "printer_route": "food"}).json()
            dish = c.post(
                "/api/menu-items/",
                headers=admin_h,
                json={"name": "Mohinga", "price": 1500, "category_id": cat["id"]},
            ).json()
            xss_name = '<img src=x onerror="window.__xss=(window.__xss||0)+1">'
            xss_dish = c.post(
                "/api/menu-items/",
                headers=admin_h,
                json={"name": f"Safe{xss_name}", "price": 1200, "category_id": cat["id"]},
            ).json()

            w_login = c.post("/api/auth/login-pin", json={"pin_code": "1111", "device_id": "mob-w"}).json()
            c1_login = c.post("/api/auth/login-pin", json={"pin_code": "2222", "device_id": "dsk-c1"}).json()
            c2_login = c.post("/api/auth/login-pin", json={"pin_code": "2223", "device_id": "api-c2"}).json()
            w_h = {"Authorization": f"Bearer {w_login['access_token']}"}
            c2_h = {"Authorization": f"Bearer {c2_login['access_token']}"}

            # Seed two historical paid bills (one discounted by cashier2, one XSS note by cashier1)
            o_c2 = c.post(
                "/api/orders/submit",
                headers=w_h,
                json={"order_type": "takeaway", "customer_name": "C2-Guest", "items": [{"menu_item_id": dish["id"], "quantity": 1}]},
            ).json()
            v_c2 = c.put(
                f"/api/orders/{o_c2['id']}/checkout",
                headers=c2_h,
                json={"payment_method": "cash", "amount_tendered": 2000, "discount_type": "amount", "discount_value": 200, "issue_receipt": False},
            ).json()["voucher_no"]

            o_xss = c.post(
                "/api/orders/submit",
                headers=w_h,
                json={
                    "order_type": "takeaway",
                    "customer_name": xss_name,
                    "items": [{"menu_item_id": xss_dish["id"], "quantity": 1, "note": xss_name}],
                },
            ).json()
            c1_h = {"Authorization": f"Bearer {c1_login['access_token']}"}
            v_xss = c.put(
                f"/api/orders/{o_xss['id']}/checkout",
                headers=c1_h,
                json={"payment_method": "cash", "amount_tendered": 2000, "issue_receipt": False},
            ).json()["voucher_no"]

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                guard = "window.__xss = 0; window.alert = () => { window.__xss++; };"
                w_ctx = browser.new_context(viewport={"width": 390, "height": 844})
                w_ctx.add_init_script(
                    guard
                    + f"localStorage.setItem('pos_token', {json.dumps(w_login['access_token'])});"
                    + f"localStorage.setItem('pos_user', {json.dumps(json.dumps(w_login['user']))});"
                )
                c_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                c_ctx.add_init_script(
                    guard
                    + f"localStorage.setItem('pos_token', {json.dumps(c1_login['access_token'])});"
                    + f"localStorage.setItem('pos_user', {json.dumps(json.dumps(c1_login['user']))});"
                )
                a_ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                a_ctx.add_init_script(
                    guard
                    + f"localStorage.setItem('pos_token', {json.dumps(admin_login['access_token'])});"
                    + f"localStorage.setItem('pos_user', {json.dumps(json.dumps(admin_login['user']))});"
                )

                w_page = w_ctx.new_page()
                c_page = c_ctx.new_page()
                a_page = a_ctx.new_page()
                errors: list[str] = []
                for pg in (w_page, c_page, a_page):
                    pg.on("pageerror", lambda e: errors.append(str(e)))

                w_page.goto(f"{base}/waiter", wait_until="domcontentloaded")
                c_page.goto(f"{base}/counter?tab=cashier", wait_until="domcontentloaded")
                w_page.wait_for_selector(f'#table-cards .table-card[data-table-id="{table["id"]}"]', timeout=15000)
                c_page.wait_for_selector("#cashier-tables-grid", timeout=15000)
                w_page.wait_for_timeout(400)
                c_page.wait_for_timeout(400)

                # Mobile waiter submits order -> Desktop cashier receives via WebSocket without reload
                w_page.click(f'#table-cards .table-card[data-table-id="{table["id"]}"]')
                w_page.click(f'#menu-grid .add-to-cart-btn[data-id="{dish["id"]}"]')
                w_page.wait_for_selector("#modifier-modal", state="visible")
                w_page.click("#modifier-modal-add")
                w_page.wait_for_selector("#modifier-modal", state="hidden")
                w_page.click("#submit-order")
                c_page.wait_for_function(
                    f"() => (document.querySelector('#cashier-tables-grid .cashier-table-card[data-cashier-table-id=\"{table['id']}\"]')?.className || '').includes('bg-red-')",
                    timeout=10000,
                )
                w_page.wait_for_function(
                    f"() => (document.querySelector('#table-cards .table-card[data-table-id=\"{table['id']}\"]')?.className || '').includes('bg-red-')",
                    timeout=10000,
                )

                # Desktop cashier pays -> Mobile waiter sees table become available without reload
                c_page.click(
                    f'#cashier-tables-grid .cashier-table-card[data-cashier-table-id="{table["id"]}"]'
                )
                c_page.wait_for_selector("#receipt-container", state="visible", timeout=10000)
                c_page.fill("#amount-tendered", "2000")
                c_page.click("#btn-process-payment")
                c_page.wait_for_function(
                    f"() => (document.querySelector('#cashier-tables-grid .cashier-table-card[data-cashier-table-id=\"{table['id']}\"]')?.className || '').includes('bg-green-')",
                    timeout=10000,
                )
                w_page.wait_for_function(
                    f"() => (document.querySelector('#table-cards .table-card[data-table-id=\"{table['id']}\"]')?.className || '').includes('bg-green-')",
                    timeout=10000,
                )

                # /order-history: Orders <-> Vouchers, Cashier/Discount filters, un-submitted filters, rapid switching/modals
                a_page.goto(f"{base}/order-history", wait_until="domcontentloaded")
                a_page.wait_for_selector("#history-orders-body [data-view-order-id]", timeout=15000)
                a_page.select_option("#history-view-mode", "vouchers")
                a_page.wait_for_selector(f'#history-vouchers-body [data-view-voucher="{v_c2}"]', timeout=15000)

                # Apply cashier2 + discount=order filter
                a_page.select_option("#history-cashier-filter", label="cashier2")
                a_page.select_option("#history-discount-filter", "order")
                a_page.click("#btn-load-history")
                a_page.wait_for_function(
                    f"() => [...document.querySelectorAll('#history-vouchers-body [data-view-voucher]')]"
                    f".map(b => b.getAttribute('data-view-voucher')).join(',') === '{v_c2}'",
                    timeout=10000,
                )

                # View Details before and after changing un-submitted filter
                a_page.click(f'#history-vouchers-body [data-view-voucher="{v_c2}"]')
                a_page.wait_for_function(
                    "() => !document.getElementById('history-detail-modal').classList.contains('hidden')"
                    " && !document.getElementById('history-detail-body').innerText.includes('Loading')",
                    timeout=10000,
                )
                assert "C2-Guest" in a_page.locator("#history-detail-body").inner_text()
                a_page.click("#btn-close-history-detail")
                a_page.select_option("#history-discount-filter", "item")  # un-submitted!
                a_page.click(f'#history-vouchers-body [data-view-voucher="{v_c2}"]')
                a_page.wait_for_function(
                    "() => !document.getElementById('history-detail-modal').classList.contains('hidden')"
                    " && !document.getElementById('history-detail-body').innerText.includes('Loading')",
                    timeout=10000,
                )
                assert "C2-Guest" in a_page.locator("#history-detail-body").inner_text()
                a_page.click("#btn-close-history-detail")

                # Reset filters & test rapid async race: delay daily-vouchers first response while toggling back to orders
                a_page.select_option("#history-cashier-filter", "")
                a_page.select_option("#history-discount-filter", "all")
                a_page.click("#btn-load-history")
                a_page.wait_for_selector(f'#history-vouchers-body [data-view-voucher="{v_xss}"]', timeout=10000)

                # Rapidly toggle Vouchers -> Orders while daily-vouchers is delayed (async race test)
                delay_vouchers = {"hit": False}

                def slow_vouchers(route):
                    if "daily-vouchers" in route.request.url and not delay_vouchers["hit"]:
                        delay_vouchers["hit"] = True
                        time.sleep(0.35)
                    route.continue_()

                a_page.route("**/api/orders/daily-vouchers**", slow_vouchers)
                a_page.select_option("#history-view-mode", "vouchers")
                a_page.select_option("#history-view-mode", "orders")
                a_page.wait_for_timeout(500)
                assert a_page.locator("#history-orders-body [data-view-order-id]").count() >= 1
                assert a_page.locator("#history-vouchers-wrap").is_hidden()
                a_page.unroute("**/api/orders/daily-vouchers**")
                a_page.select_option("#history-view-mode", "vouchers")
                a_page.wait_for_selector(f'#history-vouchers-body [data-view-voucher="{v_xss}"]', timeout=10000)

                # Rapidly open & close modal 5x across delayed voucher detail fetch
                delay_first = {"hit": False}

                def slow_detail(route):
                    if "daily-history" in route.request.url and not delay_first["hit"]:
                        delay_first["hit"] = True
                        time.sleep(0.35)
                    route.continue_()

                a_page.route("**/api/orders/daily-history**", slow_detail)
                a_page.click(f'#history-vouchers-body [data-view-voucher="{v_xss}"]')
                a_page.click("#btn-close-history-detail")
                a_page.click(f'#history-vouchers-body [data-view-voucher="{v_c2}"]')
                a_page.click("#btn-close-history-detail")
                a_page.wait_for_timeout(500)
                assert a_page.locator("#history-detail-modal").is_hidden()
                a_page.unroute("**/api/orders/daily-history**")

                # Stored XSS check in Order History detail modal, Waiter modal, Counter receipt, Table Dashboard
                a_page.click(f'#history-vouchers-body [data-view-voucher="{v_xss}"]')
                a_page.wait_for_function(
                    "() => !document.getElementById('history-detail-modal').classList.contains('hidden')"
                    " && !document.getElementById('history-detail-body').innerText.includes('Loading')",
                    timeout=10000,
                )
                modal_text = a_page.locator("#history-detail-body").inner_text()
                assert "<img src=x" in modal_text

                # Submit an active dine-in order containing stored XSS special_instructions/note
                with httpx.Client(base_url=base, timeout=15) as hc:
                    xss_tbl_order = hc.post(
                        "/api/orders/submit",
                        headers={"Authorization": f"Bearer {w_login['access_token']}"},
                        json={
                            "table_id": table["id"],
                            "order_type": "dine_in",
                            "customer_name": "<img src=x onerror='window.__xss++'>",
                            "items": [
                                {
                                    "menu_item_id": dish["id"],
                                    "quantity": 1,
                                    "special_instructions": "<script>window.__xss++</script>",
                                }
                            ],
                        },
                    )
                    assert xss_tbl_order.status_code == 200, xss_tbl_order.text

                # Waiter active modal + Counter receipt + Table Dashboard render escaped XSS safely
                w_page.wait_for_function(
                    f"() => (document.querySelector('#table-cards .table-card[data-table-id=\"{table['id']}\"]')?.className || '').includes('bg-red-')",
                    timeout=10000,
                )
                w_page.click(f'#table-cards .table-card[data-table-id="{table["id"]}"]')
                w_page.wait_for_selector("#active-order-modal", state="visible", timeout=5000)
                assert "<img src=x" in w_page.locator("#active-order-modal").inner_text() or "<script>" in w_page.locator("#active-order-modal").inner_text()

                c_page.wait_for_function(
                    f"() => (document.querySelector('#cashier-tables-grid .cashier-table-card[data-cashier-table-id=\"{table['id']}\"]')?.className || '').includes('bg-red-')",
                    timeout=10000,
                )
                c_page.click(f'#cashier-tables-grid .cashier-table-card[data-cashier-table-id="{table["id"]}"]')
                c_page.wait_for_selector("#receipt-container", state="visible", timeout=5000)
                assert "<img src=x" in c_page.locator("#receipt-content").inner_text() or "<script>" in c_page.locator("#receipt-content").inner_text()

                a_page.goto(f"{base}/table-dashboard", wait_until="domcontentloaded")
                a_page.wait_for_selector("#tables-grid .table-card", timeout=10000)
                a_page.wait_for_timeout(400)

                for name, pg in (("waiter", w_page), ("counter", c_page), ("admin", a_page)):
                    assert pg.evaluate("window.__xss || 0") == 0, name
                    assert pg.evaluate("document.querySelectorAll('img[src=\"x\"]').length") == 0, name

                assert errors == [], errors
            finally:
                browser.close()
    finally:
        _stop_proc(proc)

    assert _repo_db_stat() == repo_before
