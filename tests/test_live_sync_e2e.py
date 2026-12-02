"""Live sync (spec: feature-live-sync LS-1/LS-3/LS-4) in a real browser.

The WebSocket is replaced by a *silent mock* (open, but never delivers events) so
"the device missed the event" is reproduced exactly — then the page must still catch up
via reconnect / foreground resync / stale-flag logic.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta

import httpx
import pytest

from test_live_refresh_e2e import _checkout_new_bill, _login_context, _root_ctx
from test_pos_ui_e2e import browser_module, e2e_server  # noqa: F401  (fixtures)


def _new_open_order(e2e_server) -> dict:
    """Open (unpaid) one-dish order on a fresh table. Returns ids."""
    base, seed = e2e_server["base"], e2e_server["seed"]
    with httpx.Client(base_url=base, timeout=15.0) as client:
        h = {"Authorization": f"Bearer {seed['root_token']}"}
        zone = client.post("/api/zones", headers=h, json={"name": f"LS-Z-{uuid.uuid4().hex[:6]}"})
        table = client.post(
            "/api/tables", headers=h, json={"name": f"LS-{uuid.uuid4().hex[:4]}", "zone_id": zone.json()["id"]}
        )
        w = client.post(
            "/api/auth/login-pin", json={"pin_code": "1111", "device_id": f"ls-w-{uuid.uuid4().hex[:6]}"}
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
        return {"table_id": table.json()["id"], "order_id": sub.json()["id"]}


def _silent_ws(page) -> list:
    """Mock /ws: the page sees an open socket that never receives an event."""
    sockets: list = []
    page.route_web_socket("**/ws", lambda ws: sockets.append(ws))
    return sockets


def _set_visibility(page, state: str):
    page.evaluate(
        """(state) => {
          if (!window.__visPatched) {
            Object.defineProperty(document, 'visibilityState', {configurable: true, get: () => window.__vis || 'visible'});
            window.__visPatched = true;
          }
          window.__vis = state;
          document.dispatchEvent(new Event('visibilitychange'));
        }""",
        state,
    )


def _wait_for(predicate, timeout: float, page, msg: str):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        page.wait_for_timeout(250)
    raise AssertionError(msg)


WAITER_TABLE_STATUS = """(id) => {
  const t = zones.flatMap((z) => z.tables || []).find((t) => t.id === id);
  return t ? String(t.status) : null;
}"""


# —— LS-3: resync after missed events ——


def test_waiter_resyncs_tables_after_ws_reconnect(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    sockets = _silent_ws(page)
    page.goto(f"{e2e_server['base']}/waiter", wait_until="domcontentloaded")
    page.wait_for_function("() => typeof zones !== 'undefined'")
    page.wait_for_timeout(1500)
    assert sockets, "waiter never opened the websocket"

    info = _new_open_order(e2e_server)  # happens while the socket is deaf
    page.wait_for_timeout(1200)
    assert page.evaluate(WAITER_TABLE_STATUS, info["table_id"]) is None, "event unexpectedly delivered"

    sockets[0].close()  # server drops the connection → page reconnects after ~3 s
    _wait_for(
        lambda: page.evaluate(WAITER_TABLE_STATUS, info["table_id"]) == "occupied",
        15,
        page,
        "waiter did not resync tables after reconnect",
    )
    assert len(sockets) >= 2, "no reconnect happened"
    context.close()


def test_waiter_resyncs_after_returning_to_foreground(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    _silent_ws(page)
    page.goto(f"{e2e_server['base']}/waiter", wait_until="domcontentloaded")
    page.wait_for_function("() => typeof zones !== 'undefined'")
    page.wait_for_timeout(1500)

    _set_visibility(page, "hidden")  # phone locked
    info = _new_open_order(e2e_server)
    page.wait_for_timeout(5600)  # ≥ 5 s hidden
    assert page.evaluate(WAITER_TABLE_STATUS, info["table_id"]) is None

    _set_visibility(page, "visible")
    _wait_for(
        lambda: page.evaluate(WAITER_TABLE_STATUS, info["table_id"]) == "occupied",
        8,
        page,
        "waiter did not resync when the tab became visible",
    )
    context.close()


def test_short_background_blip_does_not_resync(e2e_server, browser_module):
    """Hidden < 5 s (app switch) must not trigger a reload storm."""
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    _silent_ws(page)
    calls: list[str] = []
    page.on("request", lambda r: calls.append(r.url) if "/api/tables/status" in r.url else None)
    page.goto(f"{e2e_server['base']}/waiter", wait_until="domcontentloaded")
    page.wait_for_function("() => typeof zones !== 'undefined'")
    page.wait_for_timeout(1500)
    before = len(calls)
    _set_visibility(page, "hidden")
    page.wait_for_timeout(500)
    _set_visibility(page, "visible")
    page.wait_for_timeout(2000)
    assert len(calls) == before
    context.close()


def test_counter_cashier_list_resyncs_after_ws_reconnect(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    sockets = _silent_ws(page)
    grid_calls: list[str] = []
    page.on("request", lambda r: grid_calls.append(r.url) if "/api/tables/grid" in r.url else None)
    page.goto(f"{e2e_server['base']}/counter", wait_until="domcontentloaded")
    page.wait_for_function("() => typeof cashierZones !== 'undefined'")
    page.wait_for_timeout(1500)
    assert sockets
    before = len(grid_calls)

    info = _new_open_order(e2e_server)  # missed by the deaf socket
    sockets[0].close()
    _wait_for(lambda: len(grid_calls) > before, 15, page, "counter did not reload the table grid after reconnect")
    found = page.evaluate(
        "(id) => cashierZones.flatMap((z) => z.tables || []).some((t) => t.id === id)", info["table_id"]
    )
    assert found, "new table missing from cashier grid after resync"
    context.close()


@pytest.fixture()
def admin_creds(e2e_server):
    base, seed = e2e_server["base"], e2e_server["seed"]
    creds = {"username": "ls_admin", "password": "admin12345"}
    with httpx.Client(base_url=base, timeout=15.0) as client:
        res = client.post(
            "/api/root/admins",
            headers={"Authorization": f"Bearer {seed['root_token']}"},
            json=creds,
        )
        assert res.status_code in (200, 201, 400, 409), res.text  # 4xx = created by an earlier test
    return creds


def test_table_dashboard_resyncs_after_ws_reconnect(e2e_server, browser_module, admin_creds):
    context = _login_context(browser_module, e2e_server["base"], admin_creds)
    page = context.new_page()
    sockets = _silent_ws(page)
    page.goto(f"{e2e_server['base']}/table-dashboard", wait_until="domcontentloaded")
    page.wait_for_function("() => typeof zones !== 'undefined'")
    page.wait_for_timeout(1500)
    info = _new_open_order(e2e_server)
    page.wait_for_timeout(1000)
    assert not page.evaluate("(id) => zones.flatMap((z) => z.tables || []).some((t) => t.id === id)", info["table_id"])

    sockets[0].close()
    _wait_for(
        lambda: page.evaluate(
            "(id) => zones.flatMap((z) => z.tables || []).some((t) => t.id === id)", info["table_id"]
        ),
        15,
        page,
        "table dashboard did not resync after reconnect",
    )
    context.close()


# —— LS-4: Dashboard sub-tabs ——


def _open_dashboard_tab(page, base: str, tab: str):
    page.goto(f"{base}/counter", wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    page.locator("#tab-dashboard").click()
    page.locator(f'[data-dashboard-tab-btn="{tab}"]').click()


def _sales_orders(page):
    return page.evaluate("() => (salesPeriodReportCache ? salesPeriodReportCache.total_orders : null)")


def test_reports_subtab_updates_after_checkout(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    _open_dashboard_tab(page, e2e_server["base"], "reports")
    _wait_for(lambda: _sales_orders(page) is not None, 10, page, "reports never loaded")
    before = _sales_orders(page)

    _checkout_new_bill(e2e_server)
    _wait_for(lambda: _sales_orders(page) == before + 1, 10, page, "reports tab stayed stale after checkout")
    context.close()


def test_closed_reports_subtab_is_fresh_when_opened_later(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    _open_dashboard_tab(page, e2e_server["base"], "reports")
    _wait_for(lambda: _sales_orders(page) is not None, 10, page, "reports never loaded")
    before = _sales_orders(page)
    page.locator('[data-dashboard-tab-btn="overview"]').click()

    _checkout_new_bill(e2e_server)
    page.wait_for_timeout(2500)  # overview refresh runs; reports tab is marked stale
    page.locator('[data-dashboard-tab-btn="reports"]').click()
    _wait_for(lambda: _sales_orders(page) == before + 1, 10, page, "reports opened later showed old data")
    context.close()


def test_staff_subtab_refresh_keeps_user_date_range(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    urls: list[str] = []
    page.on("request", lambda r: urls.append(r.url) if "/api/reports/sales/by-cashier" in r.url else None)
    _open_dashboard_tab(page, e2e_server["base"], "staff")
    page.wait_for_selector("#staff-filter-start-date")
    page.locator("#staff-filter-start-date").fill("2026-01-02")
    page.locator("#staff-filter-end-date").fill("2026-01-09")
    before = len(urls)

    _checkout_new_bill(e2e_server)
    _wait_for(lambda: len(urls) > before, 10, page, "staff tab did not refresh after checkout")
    assert page.locator("#staff-filter-start-date").input_value() == "2026-01-02"
    assert page.locator("#staff-filter-end-date").input_value() == "2026-01-09"
    assert "start_date=2026-01-02" in urls[-1] and "end_date=2026-01-09" in urls[-1]
    context.close()


def test_dashboard_date_inputs_follow_myanmar_midnight_but_custom_stay(e2e_server, browser_module):
    context = _root_ctx(e2e_server, browser_module)
    page = context.new_page()
    page.clock.install()
    page.goto(f"{e2e_server['base']}/counter", wait_until="domcontentloaded")
    page.wait_for_timeout(1000)
    page.locator("#tab-dashboard").click()
    day0 = page.evaluate("window.myanmarDay.todayIso()")
    page.locator('[data-dashboard-tab-btn="reports"]').click()
    page.wait_for_function("() => document.getElementById('sales-report-date').value !== ''")
    assert page.locator("#sales-report-date").input_value() == day0
    # deliberate custom value on a sub-tab that isn't open (hidden inputs can't be .fill()ed)
    page.evaluate("document.getElementById('filter-start-date').value = '2026-01-05'")

    page.clock.fast_forward(25 * 60 * 60 * 1000)
    day1 = page.evaluate("window.myanmarDay.todayIso()")
    assert day1 > day0
    page.wait_for_function(
        "(d) => document.getElementById('sales-report-date').value === d", arg=day1, timeout=10000
    )
    assert page.locator("#filter-end-date").input_value() == day1
    assert page.locator("#filter-start-date").input_value() == "2026-01-05"
    context.close()


# —— LS-1: times are Myanmar wall-clock on any device ——


@pytest.mark.parametrize("tz", ["UTC", "Asia/Yangon", "America/New_York"])
def test_order_history_time_is_myanmar_time_whatever_the_device_timezone(e2e_server, browser_module, tz):
    oid = _checkout_new_bill(e2e_server)
    base, seed = e2e_server["base"], e2e_server["seed"]
    with httpx.Client(base_url=base, timeout=15.0) as client:
        h = {"Authorization": f"Bearer {seed['root_token']}"}
        today_utc = datetime.utcnow().date()
        row = None
        for d in (today_utc, today_utc + timedelta(days=1), today_utc - timedelta(days=1)):
            res = client.get(f"/api/orders/daily-history?date={d.isoformat()}", headers=h)
            if res.status_code == 200:
                row = next((o for o in res.json()["orders"] if o["id"] == oid), None)
                if row:
                    break
        assert row, "order not found in daily-history"
    created = datetime.fromisoformat(row["created_at"])  # naive UTC from the API
    assert "Z" not in row["created_at"] and "+" not in row["created_at"]
    expected = (created + timedelta(hours=6, minutes=30)).strftime("%Y-%m-%d %H:%M:%S")

    context = _root_ctx(e2e_server, browser_module)
    context.close()
    ctx = browser_module.new_context(timezone_id=tz, viewport={"width": 1440, "height": 900})
    # reuse root session from a normal login
    import json

    with httpx.Client(base_url=base, timeout=15.0) as client:
        login = client.post(
            "/api/auth/login",
            json={"username": "root", "password": "root123", "device_id": f"ls-tz-{uuid.uuid4().hex[:6]}"},
        ).json()
    ctx.add_init_script(
        "localStorage.setItem('pos_token', %r); localStorage.setItem('pos_user', %r);"
        % (login["access_token"], json.dumps(login["user"]))
    )
    page = ctx.new_page()
    page.goto(f"{base}/order-history", wait_until="domcontentloaded")
    day = expected[:10]
    page.locator("#history-date").fill(day)
    page.locator("#btn-load-history").click()
    page.locator("#history-order-search").fill(f"#{oid}")
    row_el = page.locator("#history-orders-body tr", has_text=f"#{oid}")
    row_el.first.wait_for(timeout=10000)
    assert expected in row_el.first.inner_text(), (tz, expected, row_el.first.inner_text())
    ctx.close()
