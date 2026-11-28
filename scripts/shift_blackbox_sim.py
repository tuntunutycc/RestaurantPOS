#!/usr/bin/env python3
"""Black-box restaurant-shift simulation (NOT the pytest suite).

Boots against a live HTTP server + real SQLite file. Walks roles through a
full mini-shift, then adversarial checks. Printers stay on file backend.
Exit 0 = all checks passed.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

BASE = os.environ.get("SHIFT_BASE", "http://127.0.0.1:8766")
DEVICE = "shift-blackbox"


class Fail(Exception):
    pass


def req(method: str, path: str, data=None, token: str | None = None, timeout: float = 20):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None if data is None else json.dumps(data).encode()
    request = urllib.request.Request(BASE + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            parsed = json.loads(raw) if raw else raw
        except Exception:
            parsed = raw
        return exc.code, parsed


def must(cond, msg):
    if not cond:
        raise Fail(msg)


def login_password(username: str, password: str) -> str:
    st, body = req(
        "POST",
        "/api/auth/login",
        {"username": username, "password": password, "device_id": DEVICE},
    )
    must(st == 200, f"login {username}: {st} {body}")
    return body["access_token"]


def login_pin(pin: str) -> str:
    st, body = req("POST", "/api/auth/login-pin", {"pin_code": pin, "device_id": DEVICE + pin})
    must(st == 200, f"login-pin {pin}: {st} {body}")
    return body["access_token"]


def wait_ready(seconds: float = 30.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            st, _ = req("GET", "/api/health", timeout=2)
            if st < 500:
                return
        except Exception:
            pass
        # health may not exist — try categories unauth → 401
        try:
            st, _ = req("GET", "/api/categories/", timeout=2)
            if st in (200, 401, 403):
                return
        except Exception:
            time.sleep(0.25)
    raise Fail("server not ready")


def main() -> int:
    print(f"=== Shift black-box vs {BASE} ===")
    wait_ready()
    results: list[tuple[str, str]] = []

    def ok(name: str):
        results.append((name, "PASS"))
        print(f"  PASS  {name}")

    def check(name: str, fn):
        try:
            fn()
            ok(name)
        except Fail as exc:
            results.append((name, f"FAIL: {exc}"))
            print(f"  FAIL  {name}: {exc}")
        except Exception as exc:
            results.append((name, f"ERROR: {exc}"))
            print(f"  ERROR {name}: {exc}")

    admin = login_password("admin", "admin123")
    waiter = login_pin("1111")
    cashier = login_pin("2222")
    today = date.today().isoformat()

    # --- Happy path: open shift inventory ---
    def phase_menu_and_tables():
        st, cats = req("GET", "/api/categories/", token=admin)
        must(st == 200 and cats, f"categories {st}")
        st, items = req("GET", "/api/menu-items/?sort=asc", token=waiter)
        must(st == 200 and len(items) >= 3, f"menu {st} n={len(items) if items else 0}")
        orders = [i["sort_order"] for i in items]
        must(orders == sorted(orders), f"sort_order not asc: {orders}")
        st, grid = req("GET", "/api/tables/status", token=waiter)
        must(st == 200 and grid, f"tables status {st}")
        # pick first table id
        table_id = None
        for zone in grid:
            for t in zone.get("tables") or []:
                table_id = t.get("id")
                if table_id:
                    break
            if table_id:
                break
        must(table_id, "no table")
        phase_menu_and_tables.table_id = table_id
        phase_menu_and_tables.items = items

    check("A1 menu + tables + sort_order asc", phase_menu_and_tables)
    table_id = getattr(phase_menu_and_tables, "table_id", None)
    items = getattr(phase_menu_and_tables, "items", [])

    # --- Dine-in: 3 items, cancel 1, pay remainder ---
    order_id = None
    void_name = None

    def phase_partial_bill():
        nonlocal order_id, void_name
        pick = items[:3]
        st, order = req(
            "POST",
            "/api/orders/submit",
            {
                "table_id": table_id,
                "order_type": "dine_in",
                "items": [
                    {"menu_item_id": m["id"], "quantity": 1, "selected_modifiers": []}
                    for m in pick
                ],
            },
            token=waiter,
        )
        must(st in (200, 201), f"submit {st} {order}")
        order_id = order["id"]
        st, details = req("GET", f"/api/orders/{order_id}/details", token=cashier)
        must(st == 200, f"details {st}")
        lines = details["items"]
        must(len(lines) == 3, f"expected 3 lines got {len(lines)}")
        void_line = lines[0]
        void_name = void_line.get("menu_item_name")
        st, _ = req(
            "PUT",
            f"/api/orders/{order_id}/items/{void_line['id']}/status",
            {"status": "cancelled"},
            token=cashier,
        )
        must(st == 200, f"cancel {st}")
        st, details2 = req("GET", f"/api/orders/{order_id}/details", token=cashier)
        total = float(details2.get("total_amount") or 0)
        if total <= 0:
            total = sum(
                float(i.get("subtotal") or 0)
                for i in details2["items"]
                if i.get("item_status") != "cancelled"
            )
        st, paid = req(
            "PUT",
            f"/api/orders/{order_id}/checkout",
            {
                "payment_method": "cash",
                "amount_tendered": total + 500,
                "issue_receipt": False,
            },
            token=cashier,
        )
        must(st == 200 and paid.get("status") == "paid", f"checkout {st} {paid}")
        must(paid.get("voucher_no"), "missing voucher")

    check("A2 dine-in partial cancel + checkout", phase_partial_bill)

    def phase_history_both_filters():
        for status, token in (("paid", cashier), ("cancelled", admin)):
            st, hist = req(
                "GET",
                f"/api/orders/daily-history?date={today}&status={status}",
                token=token,
            )
            must(st == 200, f"history {status} {st} {hist}")
            rows = [o for o in hist["orders"] if o["id"] == order_id]
            must(rows, f"order {order_id} missing from {status}")
            row = rows[0]
            must(row.get("cancel_scope") == "partial", f"{status} scope={row.get('cancel_scope')}")
            must(len(row["items"]) == 3, f"{status} items={len(row['items'])}")
            voids = [i for i in row["items"] if i.get("item_status") == "cancelled"]
            must(len(voids) == 1, f"{status} voids={len(voids)}")
            must(voids[0].get("cancelled_by_name"), f"{status} missing cancelled_by")
            if void_name:
                must(voids[0]["menu_item_name"] == void_name, f"{status} wrong void name")

    check("A3 history Paid+Cancelled show kept+voided", phase_history_both_filters)

    # --- Takeaway happy path ---
    def phase_takeaway():
        m = items[0]
        st, order = req(
            "POST",
            "/api/orders/submit",
            {
                "order_type": "takeaway",
                "customer_name": "Shift Walk-in",
                "items": [{"menu_item_id": m["id"], "quantity": 2, "selected_modifiers": []}],
            },
            token=waiter,
        )
        must(st in (200, 201), f"takeaway submit {st} {order}")
        oid = order["id"]
        st, details = req("GET", f"/api/orders/{oid}/details", token=cashier)
        total = float(details.get("total_amount") or 0) or sum(
            float(i.get("subtotal") or 0) for i in details["items"]
        )
        st, paid = req(
            "PUT",
            f"/api/orders/{oid}/checkout",
            {
                "payment_method": "kpay",
                "amount_tendered": total,
                "kpay_amount": total,
                "issue_receipt": False,
            },
            token=cashier,
        )
        must(st == 200 and paid.get("status") == "paid", f"takeaway pay {st} {paid}")

    check("A4 takeaway KPay checkout", phase_takeaway)

    # --- Admin menu serial reorder ---
    def phase_sort_reorder():
        st, menu = req("GET", "/api/menu-items/?sort=asc", token=admin)
        must(st == 200 and len(menu) >= 2, "menu for reorder")
        a, b = menu[0], menu[-1]
        st, _ = req(
            "PUT",
            f"/api/menu-items/{b['id']}",
            {"sort_order": 0},
            token=admin,
        )
        must(st == 200, f"pin serial {st}")
        st, asc = req("GET", "/api/menu-items/?sort=asc", token=waiter)
        must(st == 200 and asc[0]["id"] == b["id"], f"asc first={asc[0]['id']} want {b['id']}")
        st, desc = req("GET", "/api/menu-items/?sort=desc", token=admin)
        must(st == 200 and desc[-1]["id"] == b["id"], "desc last should be pinned")
        # restore roughly
        req("PUT", f"/api/menu-items/{b['id']}", {"sort_order": b["sort_order"]}, token=admin)
        req("PUT", f"/api/menu-items/{a['id']}", {"sort_order": a["sort_order"]}, token=admin)

    check("A5 admin sort_order pin + waiter sees it", phase_sort_reorder)

    # --- Adversarial / negative (different from happy pytest green-path focus) ---
    def phase_rbac_waiter_checkout():
        m = items[1]
        st, order = req(
            "POST",
            "/api/orders/submit",
            {
                "order_type": "takeaway",
                "customer_name": "RBAC Trap",
                "items": [{"menu_item_id": m["id"], "quantity": 1, "selected_modifiers": []}],
            },
            token=waiter,
        )
        must(st in (200, 201), f"trap submit {st}")
        oid = order["id"]
        st, body = req(
            "PUT",
            f"/api/orders/{oid}/checkout",
            {"payment_method": "cash", "amount_tendered": 99999, "issue_receipt": False},
            token=waiter,
        )
        must(st == 403, f"waiter checkout should 403 got {st} {body}")
        # cleanup pay as cashier
        st, details = req("GET", f"/api/orders/{oid}/details", token=cashier)
        total = float(details.get("total_amount") or 0) or 1000
        req(
            "PUT",
            f"/api/orders/{oid}/checkout",
            {"payment_method": "cash", "amount_tendered": total + 100, "issue_receipt": False},
            token=cashier,
        )

    check("B1 waiter cannot checkout (403)", phase_rbac_waiter_checkout)

    def phase_double_checkout():
        m = items[2]
        st, order = req(
            "POST",
            "/api/orders/submit",
            {
                "order_type": "takeaway",
                "customer_name": "Double Pay",
                "items": [{"menu_item_id": m["id"], "quantity": 1, "selected_modifiers": []}],
            },
            token=waiter,
        )
        must(st in (200, 201), f"double submit {st}")
        oid = order["id"]
        st, details = req("GET", f"/api/orders/{oid}/details", token=cashier)
        total = float(details.get("total_amount") or 0) or 1000
        payload = {
            "payment_method": "cash",
            "amount_tendered": total + 100,
            "issue_receipt": False,
        }
        st1, _ = req("PUT", f"/api/orders/{oid}/checkout", payload, token=cashier)
        must(st1 == 200, f"first pay {st1}")
        st2, body2 = req("PUT", f"/api/orders/{oid}/checkout", payload, token=cashier)
        must(st2 == 400, f"second pay should 400 got {st2} {body2}")

    check("B2 double checkout rejected", phase_double_checkout)

    def phase_sold_out_main():
        # create temp item unavailable
        st, cats = req("GET", "/api/categories/", token=admin)
        cat_id = cats[0]["id"]
        st, created = req(
            "POST",
            "/api/menu-items/",
            {
                "name": "SoldOut Shift Item",
                "price": 777,
                "category_id": cat_id,
                "is_available": False,
            },
            token=admin,
        )
        must(st in (200, 201), f"create soldout {st} {created}")
        mid = created["id"]
        st, body = req(
            "POST",
            "/api/orders/submit",
            {
                "order_type": "takeaway",
                "customer_name": "SoldOut",
                "items": [{"menu_item_id": mid, "quantity": 1, "selected_modifiers": []}],
            },
            token=waiter,
        )
        must(st == 400, f"sold-out submit should 400 got {st} {body}")
        req("DELETE", f"/api/menu-items/{mid}", token=admin)

    check("B3 sold-out main refused on API", phase_sold_out_main)

    def phase_concurrent_double_pay():
        m = items[0]
        st, order = req(
            "POST",
            "/api/orders/submit",
            {
                "order_type": "takeaway",
                "customer_name": "Race",
                "items": [{"menu_item_id": m["id"], "quantity": 1, "selected_modifiers": []}],
            },
            token=waiter,
        )
        must(st in (200, 201), f"race submit {st}")
        oid = order["id"]
        st, details = req("GET", f"/api/orders/{oid}/details", token=cashier)
        total = float(details.get("total_amount") or 0) or 1000
        payload = {
            "payment_method": "cash",
            "amount_tendered": total + 50,
            "issue_receipt": False,
        }
        barrier = threading.Barrier(2)
        outcomes: list[int] = []

        def one():
            barrier.wait(timeout=5)
            st_c, _ = req("PUT", f"/api/orders/{oid}/checkout", payload, token=cashier)
            outcomes.append(st_c)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(one), pool.submit(one)]
            for f in as_completed(futs):
                f.result()
        must(sorted(outcomes).count(200) == 1, f"race outcomes {outcomes}")
        must(400 in outcomes or 409 in outcomes or outcomes.count(200) == 1, f"race {outcomes}")
        # Exactly one success
        must(outcomes.count(200) == 1, f"need exactly one 200 got {outcomes}")

    check("B4 concurrent double-pay (live HTTP race)", phase_concurrent_double_pay)

    def phase_cashier_blocked_from_cancelled_history():
        st, body = req(
            "GET",
            f"/api/orders/daily-history?date={today}&status=cancelled",
            token=cashier,
        )
        must(st == 403, f"cashier cancelled history should 403 got {st} {body}")

    check("B5 cashier blocked from cancelled history", phase_cashier_blocked_from_cancelled_history)

    def phase_print_jobs_file_backend():
        # After submits, print jobs may be pending/printed/failed — must not 500
        st, body = req("GET", "/api/print-jobs/failed?hours=24", token=admin)
        must(st == 200, f"failed print jobs {st} {body}")
        must(isinstance(body, (list, dict)), "unexpected print-jobs shape")

    check("B6 print-jobs API healthy (no hardware)", phase_print_jobs_file_backend)

    failed = [r for r in results if not r[1].startswith("PASS")]
    print("\n=== Summary ===")
    print(f"Passed {len(results) - len(failed)} / {len(results)}")
    for name, status in results:
        print(f"  {status:4}  {name}" if status == "PASS" else f"  {status}  — {name}")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Fail as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        sys.exit(2)
