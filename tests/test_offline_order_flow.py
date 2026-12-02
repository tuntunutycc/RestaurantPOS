"""A full order with the internet blocked (spec: feature-offline-assets, flow check).

The shop sometimes has LAN only. This drives the real screens — waiter takes an order,
cashier checks it out — while every request that is not the POS server is aborted, and
checks the order is paid and a receipt file was produced by the file printer backend.
"""

from __future__ import annotations

import httpx

from test_live_refresh_e2e import _login_context
from test_pos_ui_e2e import browser_module, e2e_server  # noqa: F401  (fixtures)


def _block_internet(context, base: str, seen: list[str]) -> None:
    def guard(route, request):
        if request.url.startswith(base) or request.url.startswith(base.replace("http", "ws", 1)):
            route.continue_()
        else:
            seen.append(request.url)
            route.abort()

    context.route("**/*", guard)


def test_waiter_order_and_cashier_checkout_work_with_internet_blocked(e2e_server, browser_module):
    base, seed = e2e_server["base"], e2e_server["seed"]
    table_id, drink_id = seed["table_id"], seed["drink_id"]
    external: list[str] = []

    # —— waiter takes the order through the real screen ——
    waiter = _login_context(browser_module, base, {"pin": "1111"}, pin=True)
    _block_internet(waiter, base, external)
    page = waiter.new_page()
    page.on("dialog", lambda d: d.accept())
    page.goto(f"{base}/waiter", wait_until="domcontentloaded")
    page.wait_for_selector(f"[data-table-id='{table_id}']", timeout=15000)
    page.click(f"[data-table-id='{table_id}']")
    page.click(f"[data-menu-card-id='{drink_id}']")
    page.wait_for_selector("#modifier-modal-add", state="visible", timeout=10000)
    page.click("#modifier-modal-add")
    page.wait_for_selector("#submit-order:not([disabled])", timeout=10000)
    page.click("#submit-order")
    page.wait_for_timeout(1500)
    waiter.close()

    with httpx.Client(base_url=base, timeout=15.0) as client:
        w = client.post("/api/auth/login-pin", json={"pin_code": "1111", "device_id": "off-w"})
        assert w.status_code == 200, w.text
        active = client.get(
            f"/api/orders/active-by-table/{table_id}",
            headers={"Authorization": f"Bearer {w.json()['access_token']}"},
        )
        assert active.status_code == 200, active.text
        orders = active.json()
        assert orders, "the waiter submit did not create an order"
        order_id = orders[0]["id"]

    # —— cashier checks it out through the real screen ——
    cashier = _login_context(browser_module, base, {"pin": "2222"}, pin=True)
    _block_internet(cashier, base, external)
    page = cashier.new_page()
    page.on("dialog", lambda d: d.accept())
    page.goto(f"{base}/counter", wait_until="domcontentloaded")
    page.click("#tab-cashier")
    page.wait_for_selector(f"[data-cashier-table-id='{table_id}']", state="visible", timeout=15000)
    page.click(f"[data-cashier-table-id='{table_id}']")
    page.wait_for_selector("#amount-tendered", state="visible", timeout=10000)
    page.fill("#amount-tendered", "1000")
    page.click("#btn-process-payment")
    page.wait_for_timeout(2500)
    cashier.close()

    with httpx.Client(base_url=base, timeout=15.0) as client:
        root = client.post("/api/auth/login", json={"username": "root", "password": "root123"})
        detail = client.get(
            f"/api/orders/{order_id}/details",
            headers={"Authorization": f"Bearer {root.json()['access_token']}"},
        )
        assert detail.status_code == 200, detail.text
        body = detail.json()
        assert body["status"] == "paid", body["status"]
        assert body["voucher_no"], "a paid order must get a voucher number"

    receipts = list(e2e_server["print_dir"].rglob("*"))
    assert receipts, "the file printer backend produced no receipt"
    assert external == [], f"the flow tried to reach the internet: {sorted(set(external))}"
