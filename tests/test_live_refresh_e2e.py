"""Live refresh of Order History + Account (FR-H-LIVE / FR-A5b).

Real browser against an ephemeral server. Another client settles a bill (or the
Myanmar clock rolls over) and the open page must update with no click/reload.
"""

from __future__ import annotations

import json
import time
import uuid

import httpx
import pytest

from test_pos_ui_e2e import browser_module, e2e_server  # noqa: F401  (fixtures)


def _checkout_new_bill(e2e_server, *, pay: bool = True) -> int:
    """Create a one-dish bill on a fresh table via the HTTP API; returns order id."""
    base, seed = e2e_server["base"], e2e_server["seed"]
    with httpx.Client(base_url=base, timeout=15.0) as client:
        root_h = {"Authorization": f"Bearer {seed['root_token']}"}
        zone = client.post("/api/zones", headers=root_h, json={"name": f"LR-Z-{uuid.uuid4().hex[:6]}"})
        table = client.post(
            "/api/tables",
            headers=root_h,
            json={"name": f"LR-{uuid.uuid4().hex[:4]}", "zone_id": zone.json()["id"]},
        )
        w = client.post(
            "/api/auth/login-pin",
            json={"pin_code": "1111", "device_id": f"lr-w-{uuid.uuid4().hex[:6]}"},
        )
        sub = client.post(
            "/api/orders/submit",
            headers={"Authorization": f"Bearer {w.json()['access_token']}"},
            json={
                "table_id": table.json()["id"],
                "order_type": "dine_in",
                "items": [{"menu_item_id": seed["food_id"], "quantity": 1, "selected_modifiers": []}],
            },
        )
        assert sub.status_code == 200, sub.text
        oid = sub.json()["id"]
        if pay:
            c = client.post(
                "/api/auth/login-pin",
                json={"pin_code": "2222", "device_id": f"lr-c-{uuid.uuid4().hex[:6]}"},
            )
            res = client.post(
                f"/api/orders/{oid}/checkout",
                headers={"Authorization": f"Bearer {c.json()['access_token']}"},
                json={"payment_method": "cash", "amount_tendered": 1000},
            )
            assert res.status_code == 200, res.text
        return oid


def _login_context(browser, base: str, creds: dict, *, pin: bool = False):
    with httpx.Client(base_url=base, timeout=15.0) as client:
        if pin:
            res = client.post(
                "/api/auth/login-pin",
                json={"pin_code": creds["pin"], "device_id": f"lr-{uuid.uuid4().hex[:6]}"},
            )
        else:
            res = client.post(
                "/api/auth/login",
                json={**creds, "device_id": f"lr-{uuid.uuid4().hex[:6]}"},
            )
        assert res.status_code == 200, res.text
        data = res.json()
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_init_script(
        "localStorage.setItem('pos_token', %r); localStorage.setItem('pos_user', %r);"
        % (data["access_token"], json.dumps(data["user"]))
    )
    return context


def _root_ctx(e2e_server, browser):
    return _login_context(browser, e2e_server["base"], {"username": "root", "password": "root123"})


def _history_count(page) -> int:
    return int(page.locator("#history-order-count").inner_text().strip().split("/")[0])


def _wait_history_count(page, expected_min: int, timeout: float = 10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _history_count(page) >= expected_min:
            return
        page.wait_for_timeout(200)
    raise AssertionError(f"history count stayed {_history_count(page)} < {expected_min}")


# —— Order History ——


def test_history_adds_new_paid_bill_without_click(e2e_server, browser_module):
    _checkout_new_bill(e2e_server)  # at least one row exists before opening
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    page.goto(f"{e2e_server['base']}/order-history", wait_until="domcontentloaded")
    page.wait_for_function("() => document.querySelectorAll('#history-orders-body tr').length > 0")
    page.wait_for_timeout(500)
    before = _history_count(page)
    assert before >= 1

    _checkout_new_bill(e2e_server)
    _wait_history_count(page, before + 1)
    total = page.locator("#history-grand-total").inner_text()
    assert total.strip() not in ("", "0", "0.00")
    context.close()


def test_history_refresh_keeps_search_and_open_modal(e2e_server, browser_module):
    oid = _checkout_new_bill(e2e_server)
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    page.goto(f"{e2e_server['base']}/order-history", wait_until="domcontentloaded")
    page.wait_for_function("() => document.querySelectorAll('#history-orders-body tr').length > 0")
    page.wait_for_timeout(500)

    page.locator("#history-order-search").fill(f"#{oid}")
    page.locator(f'[data-view-order-id="{oid}"]').click()
    assert not page.locator("#history-detail-modal").evaluate("el => el.classList.contains('hidden')")

    calls: list[str] = []
    page.on("request", lambda r: calls.append(r.url) if "/api/orders/daily-history" in r.url else None)
    _checkout_new_bill(e2e_server)
    deadline = time.time() + 8
    while time.time() < deadline and not calls:
        page.wait_for_timeout(200)
    assert calls, "no silent reload happened"
    page.wait_for_timeout(500)

    assert page.locator("#history-order-search").input_value() == f"#{oid}"
    assert not page.locator("#history-detail-modal").evaluate("el => el.classList.contains('hidden')")
    # Search still narrows the list to the one matching order.
    assert page.locator("#history-orders-body tr").count() == 1
    context.close()


def test_history_failed_silent_refresh_keeps_old_rows_without_toast(e2e_server, browser_module):
    _checkout_new_bill(e2e_server)
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    page.goto(f"{e2e_server['base']}/order-history", wait_until="domcontentloaded")
    page.wait_for_function("() => document.querySelectorAll('#history-orders-body tr').length > 0")
    page.wait_for_timeout(500)
    rows_before = page.locator("#history-orders-body tr").count()
    count_before = _history_count(page)

    hits: list[str] = []

    def _fail(route):
        hits.append(route.request.url)
        route.fulfill(status=500, body='{"detail":"boom"}', content_type="application/json")

    page.route("**/api/orders/daily-history*", _fail)
    _checkout_new_bill(e2e_server)
    deadline = time.time() + 8
    while time.time() < deadline and not hits:
        page.wait_for_timeout(200)
    assert hits, "refresh request was not attempted"
    page.wait_for_timeout(500)

    assert page.locator("#history-orders-body tr").count() == rows_before
    assert _history_count(page) == count_before
    assert "Failed to load" not in page.locator("body").inner_text()
    assert page.locator("#toast-container").count() == 0 or "Failed" not in page.locator(
        "#toast-container"
    ).inner_text()
    context.close()


def test_history_date_follows_myanmar_midnight_only_if_on_previous_day(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    page.clock.install()
    page.goto(f"{e2e_server['base']}/order-history", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('history-date').value !== ''")
    day0 = page.locator("#history-date").input_value()
    assert day0 == page.evaluate("window.myanmarDay.todayIso()")

    page.clock.fast_forward(25 * 60 * 60 * 1000)
    page.wait_for_function(
        "(d) => document.getElementById('history-date').value !== d", arg=day0, timeout=10000
    )
    day1 = page.locator("#history-date").input_value()
    assert day1 == page.evaluate("window.myanmarDay.todayIso()")
    assert day1 > day0
    context.close()


def test_history_custom_older_date_untouched_at_midnight(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    page.clock.install()
    page.goto(f"{e2e_server['base']}/order-history", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('history-date').value !== ''")
    page.locator("#history-date").fill("2026-01-05")

    calls: list[str] = []
    page.on("request", lambda r: calls.append(r.url) if "/api/orders/daily-history" in r.url else None)
    page.clock.fast_forward(25 * 60 * 60 * 1000)
    deadline = time.time() + 8
    while time.time() < deadline and not calls:
        page.wait_for_timeout(200)
    assert calls, "rollover should still refresh the view"
    assert "date=2026-01-05" in calls[0]
    assert page.locator("#history-date").input_value() == "2026-01-05"
    context.close()


# —— Account ——


@pytest.fixture()
def account_creds(e2e_server):
    base, seed = e2e_server["base"], e2e_server["seed"]
    pin = "3579"
    with httpx.Client(base_url=base, timeout=15.0) as client:
        res = client.post(
            "/api/admin/users",
            headers={"Authorization": f"Bearer {seed['root_token']}"},
            json={"username": f"acct{uuid.uuid4().hex[:4]}", "role": "account", "pin_code": pin},
        )
        if res.status_code not in (200, 201):
            # Already created by an earlier test in this module — PIN is unique, reuse it.
            assert "pin" in res.text.lower() or "exist" in res.text.lower(), res.text
    return {"pin": pin}


def test_account_overview_updates_after_checkout(e2e_server, browser_module, account_creds):
    context = _login_context(browser_module, e2e_server["base"], account_creds, pin=True)
    page = context.new_page()
    page.goto(f"{e2e_server['base']}/account", wait_until="domcontentloaded")
    page.wait_for_timeout(1000)
    before = int(page.locator("#kpi-total-orders").inner_text().strip())

    _checkout_new_bill(e2e_server)
    deadline = time.time() + 10
    while time.time() < deadline:
        if int(page.locator("#kpi-total-orders").inner_text().strip()) > before:
            break
        page.wait_for_timeout(200)
    assert int(page.locator("#kpi-total-orders").inner_text().strip()) == before + 1
    context.close()


def test_account_defaults_advance_at_myanmar_midnight(e2e_server, browser_module, account_creds):
    context = _login_context(browser_module, e2e_server["base"], account_creds, pin=True)
    page = context.new_page()
    page.clock.install()
    page.goto(f"{e2e_server['base']}/account", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('account-end-date').value !== ''")
    day0 = page.locator("#account-end-date").input_value()
    start0 = page.locator("#account-start-date").input_value()
    assert page.locator("#account-end-date").get_attribute("max") == day0

    page.clock.fast_forward(25 * 60 * 60 * 1000)
    page.wait_for_function(
        "(d) => document.getElementById('account-end-date').value !== d", arg=day0, timeout=10000
    )
    day1 = page.evaluate("window.myanmarDay.todayIso()")
    assert page.locator("#account-end-date").input_value() == day1
    assert page.locator("#account-end-date").get_attribute("max") == day1
    assert page.locator("#account-start-date").input_value() == page.evaluate(
        "(d) => window.myanmarDay.addDaysIso(d, -29)", day1
    )
    assert page.locator("#account-start-date").input_value() > start0
    context.close()
