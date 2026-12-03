"""UI for specs/feature-history-access: cashier + account history, per-cashier filter."""

from __future__ import annotations

import uuid

import httpx

from test_live_refresh_e2e import _checkout_new_bill, _login_context
from test_pos_ui_e2e import browser_module, e2e_server  # noqa: F401  (fixtures)

CASHIER2 = {"username": "e2e-cashier-two", "pin": "7342"}
ACCOUNT = {"username": "e2e-account", "pin": "6158"}


def _ensure_user(e2e_server, username: str, role: str, pin: str) -> None:
    base, seed = e2e_server["base"], e2e_server["seed"]
    with httpx.Client(base_url=base, timeout=15.0) as client:
        client.post(  # already-exists on a re-run is fine
            "/api/admin/users",
            headers={"Authorization": f"Bearer {seed['root_token']}"},
            json={"username": username, "role": role, "pin_code": pin},
        )


def _checkout_by_second_cashier(e2e_server) -> int:
    """Open a fresh bill, then let cashier #2 (not cashier1) settle it."""
    oid = _checkout_new_bill(e2e_server, pay=False)
    with httpx.Client(base_url=e2e_server["base"], timeout=15.0) as client:
        c = client.post(
            "/api/auth/login-pin",
            json={"pin_code": CASHIER2["pin"], "device_id": f"ha-c2-{uuid.uuid4().hex[:6]}"},
        )
        assert c.status_code == 200, c.text
        res = client.post(
            f"/api/orders/{oid}/checkout",
            headers={"Authorization": f"Bearer {c.json()['access_token']}"},
            json={"payment_method": "cash", "amount_tendered": 1000},
        )
        assert res.status_code == 200, res.text
    return oid


def _cashier_cells(page) -> list[str]:
    return [
        t.strip()
        for t in page.locator("#history-orders-body tr td:nth-child(5)").all_inner_texts()
    ]


def _wait_only_cashier(page, name: str):
    """At least one row, and every row belongs to `name` (not vacuously true)."""
    page.wait_for_function(
        "(n) => { const c=[...document.querySelectorAll('#history-orders-body tr td:nth-child(5)')];"
        " return c.length>0 && c.every(td => td.innerText.trim() === n); }",
        arg=name,
    )


def _wait_rows(page):
    page.wait_for_function(
        "() => document.querySelectorAll('#history-orders-body tr').length > 0"
        " && !document.querySelector('#history-orders-body').innerText.includes('Loading')"
    )


def test_cashier_filters_history_per_cashier_and_sees_cancelled(e2e_server, browser_module):
    _ensure_user(e2e_server, CASHIER2["username"], "cashier", CASHIER2["pin"])
    _checkout_new_bill(e2e_server)  # cashier1 checkout
    _checkout_by_second_cashier(e2e_server)

    context = _login_context(browser_module, e2e_server["base"], {"pin": "2222"}, pin=True)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{e2e_server['base']}/order-history", wait_until="domcontentloaded")
    _wait_rows(page)

    # Cashier now sees the Status filter (cancelled history) and a Cashier dropdown.
    assert page.locator("#history-status-wrap").is_visible()
    options = page.locator("#history-cashier-filter option").all_inner_texts()
    assert "All cashiers" in options
    assert CASHIER2["username"] in options and "cashier1" in options
    assert {"cashier1", CASHIER2["username"]} <= set(_cashier_cells(page))

    page.select_option("#history-cashier-filter", label=CASHIER2["username"])
    _wait_only_cashier(page, CASHIER2["username"])
    assert set(_cashier_cells(page)) == {CASHIER2["username"]}

    # Vouchers view honours the same filter.
    page.select_option("#history-view-mode", "vouchers")
    page.wait_for_function(
        "(n) => { const r=[...document.querySelectorAll('#history-vouchers-body tr td:nth-child(4)')];"
        " return r.length>0 && r.every(td => td.innerText.trim() === n); }",
        arg=CASHIER2["username"],
    )
    page.select_option("#history-view-mode", "orders")

    # Cancelled / all status loads for a cashier instead of a 403 error row.
    page.select_option("#history-cashier-filter", "")
    for status in ("cancelled", "all"):
        page.select_option("#history-status-filter", status)
        page.click("#btn-load-history")
        page.wait_for_timeout(600)
        body = page.locator("#history-orders-body").inner_text()
        assert "Only admin" not in body and "Failed" not in body, (status, body)
    assert errors == []
    context.close()


def test_voucher_view_details_after_search_filter(e2e_server, browser_module):
    """Vouchers view keeps View Details after the Order # / voucher search filter."""
    _checkout_new_bill(e2e_server)
    context = _login_context(browser_module, e2e_server["base"], {"pin": "2222"}, pin=True)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(f"{e2e_server['base']}/order-history", wait_until="domcontentloaded")
    page.select_option("#history-view-mode", "vouchers")
    page.wait_for_selector("#history-vouchers-body [data-view-voucher]", timeout=15000)
    voucher = page.locator("#history-vouchers-body [data-view-voucher]").first.get_attribute(
        "data-view-voucher"
    )
    assert voucher
    page.fill("#history-order-search", voucher)
    page.wait_for_function(
        "() => document.querySelectorAll('#history-vouchers-body [data-view-voucher]').length === 1"
    )
    page.click("#history-vouchers-body [data-view-voucher]")
    page.wait_for_function(
        "() => { const b = document.getElementById('history-detail-body');"
        " const m = document.getElementById('history-detail-modal');"
        " return m && !m.classList.contains('hidden') && b && !b.innerText.includes('Loading'); }",
        timeout=10000,
    )
    body = page.locator("#history-detail-body").inner_text()
    assert "Demo Dish" in body
    assert voucher in page.locator("#history-detail-title").inner_text()
    # Changing a filter before clicking Load must not break details on the currently loaded list.
    page.click("#btn-close-history-detail")
    page.wait_for_selector("#history-detail-modal", state="hidden")
    page.select_option("#history-discount-filter", "order")
    page.click("#history-vouchers-body [data-view-voucher]")
    page.wait_for_function(
        "() => { const b = document.getElementById('history-detail-body');"
        " const m = document.getElementById('history-detail-modal');"
        " return m && !m.classList.contains('hidden') && b && !b.innerText.includes('Loading'); }",
        timeout=10000,
    )
    assert "Demo Dish" in page.locator("#history-detail-body").inner_text()
    page.click("#btn-close-history-detail")
    page.wait_for_selector("#history-detail-modal", state="hidden")
    assert errors == []
    context.close()


def test_account_opens_history_with_90_day_limit(e2e_server, browser_module):
    _ensure_user(e2e_server, CASHIER2["username"], "cashier", CASHIER2["pin"])
    _ensure_user(e2e_server, ACCOUNT["username"], "account", ACCOUNT["pin"])
    _checkout_by_second_cashier(e2e_server)

    context = _login_context(browser_module, e2e_server["base"], {"pin": ACCOUNT["pin"]}, pin=True)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    # Reachable from the Account page nav.
    page.goto(f"{e2e_server['base']}/account", wait_until="domcontentloaded")
    link = page.locator("#pos-order-history-link")
    link.wait_for(state="visible")
    link.click()
    page.wait_for_url("**/order-history")
    _wait_rows(page)

    # Account is not bounced away and gets the cashier filter + status filter.
    assert page.locator("#history-status-wrap").is_visible()
    page.select_option("#history-cashier-filter", label=CASHIER2["username"])
    _wait_only_cashier(page, CASHIER2["username"])

    # Date picker enforces the 90-day lookback; an older day is rejected by the API.
    mn = page.eval_on_selector("#history-date", "el => el.min")
    expected = page.evaluate(
        "() => window.myanmarDay.addDaysIso(window.myanmarDay.todayIso(), -89)"
    )
    assert mn == expected
    page.evaluate(
        "() => { document.getElementById('history-date').value ="
        " window.myanmarDay.addDaysIso(window.myanmarDay.todayIso(), -120); }"
    )
    page.click("#btn-load-history")
    page.wait_for_function(
        "() => document.querySelector('#history-orders-body').innerText.includes('90 days')"
    )

    # Home goes back to the Account page, not the counter.
    page.click("#btn-history-home")
    page.wait_for_url("**/account")
    assert errors == []
    context.close()
