"""Admin Dashboard: every main/sub tab must be clickable and error-free (real browser)."""

from __future__ import annotations

import httpx
import pytest

from test_live_refresh_e2e import _login_context
from test_pos_ui_e2e import browser_module, e2e_server  # noqa: F401  (fixtures)

ADMIN = {"username": "tabs_admin", "password": "admin12345"}


@pytest.fixture()
def admin_creds(e2e_server):
    with httpx.Client(base_url=e2e_server["base"], timeout=15.0) as client:
        res = client.post(
            "/api/root/admins",
            headers={"Authorization": f"Bearer {e2e_server['seed']['root_token']}"},
            json=ADMIN,
        )
        assert res.status_code in (200, 201, 400, 409), res.text
    return ADMIN


def _errors(page) -> list[str]:
    errs: list[str] = []
    page.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
    page.on("console", lambda m: errs.append(f"console: {m.text}") if m.type == "error" else None)
    return errs


def test_admin_dashboard_sub_tabs_all_clickable(e2e_server, browser_module, admin_creds):
    ctx = _login_context(browser_module, e2e_server["base"], admin_creds)
    page = ctx.new_page()
    errs = _errors(page)
    page.goto(f"{e2e_server['base']}/counter", wait_until="domcontentloaded")
    page.wait_for_timeout(1000)
    page.locator("#tab-dashboard").click()
    page.wait_for_timeout(500)

    tabs = page.locator("[data-dashboard-tab-btn]")
    keys = [
        tabs.nth(i).get_attribute("data-dashboard-tab-btn")
        for i in range(tabs.count())
        if tabs.nth(i).is_visible()
    ]
    assert {"overview", "history", "reports", "insights"} <= set(keys), keys
    for key in keys + ["overview"]:
        page.locator(f'[data-dashboard-tab-btn="{key}"]').click()
        page.wait_for_timeout(400)
        section = page.locator(f'[data-dashboard-tab-content="{key}"]')
        assert section.is_visible(), f"sub-tab {key} did not open"
    assert not errs, errs
    ctx.close()


def test_admin_main_tabs_all_clickable(e2e_server, browser_module, admin_creds):
    ctx = _login_context(browser_module, e2e_server["base"], admin_creds)
    page = ctx.new_page()
    errs = _errors(page)
    page.goto(f"{e2e_server['base']}/counter", wait_until="domcontentloaded")
    page.wait_for_timeout(1000)
    for tab_id, panel_id in [
        ("tab-cashier", "panel-cashier"),
        ("tab-menu", "panel-menu"),
        ("tab-tables", "panel-tables"),
        ("tab-users", "panel-users"),
        ("tab-audit-logs", "panel-audit-logs"),
        ("tab-dashboard", "panel-dashboard"),
    ]:
        tab = page.locator(f"#{tab_id}")
        if tab.count() == 0 or not tab.is_visible():
            continue
        tab.click()
        page.wait_for_timeout(500)
        assert page.locator(f"#{panel_id}").is_visible(), f"{tab_id} did not open {panel_id}"
    assert not errs, errs
    ctx.close()


# —— Mixed deploy: device kept an OLD cached HTML / helper script, JS is new ——


def _stale_html(base: str, path: str) -> str:
    html = httpx.get(f"{base}{path}", timeout=10).text
    for tag in ("/myanmar-day.js", "/resync.js", "/live-refresh.js"):
        html = html.replace(f'<script src="{tag}"></script>', "")
    assert "myanmar-day.js" not in html
    return html


def _stale_helper_js(base: str) -> str:
    """An older myanmar-day.js that predates formatDateTime."""
    js = httpx.get(f"{base}/myanmar-day.js", timeout=10).text
    return js.replace("formatDateTime: formatDateTime,", "").replace("parseServerInstant: parseServerInstant,", "")


@pytest.mark.parametrize("scenario", ["html_without_helpers", "old_helper_copy"])
def test_counter_tabs_work_with_stale_cached_html_or_helper(e2e_server, browser_module, admin_creds, scenario):
    base = e2e_server["base"]
    ctx = _login_context(browser_module, base, admin_creds)
    page = ctx.new_page()
    errs = _errors(page)
    if scenario == "html_without_helpers":
        stale = _stale_html(base, "/counter")
        page.route("**/counter", lambda r: r.fulfill(status=200, body=stale, content_type="text/html"))
    else:
        old_js = _stale_helper_js(base)
        page.route(
            "**/myanmar-day.js",
            lambda r: r.continue_() if "?_=" in r.request.url else r.fulfill(
                status=200, body=old_js, content_type="application/javascript"
            ),
        )
    page.goto(f"{base}/counter", wait_until="domcontentloaded")
    page.wait_for_timeout(1500)
    page.locator("#tab-dashboard").click()
    for key in ("history", "reports", "insights", "overview"):
        page.locator(f'[data-dashboard-tab-btn="{key}"]').click()
        page.wait_for_timeout(400)
        assert page.locator(f'[data-dashboard-tab-content="{key}"]').is_visible(), f"{scenario}: {key}"
    assert page.evaluate("typeof window.myanmarDay.formatDateTime") == "function"
    assert not [e for e in errs if e.startswith("pageerror")], errs
    ctx.close()


def test_order_history_and_account_work_with_stale_cached_html(e2e_server, browser_module, admin_creds):
    base = e2e_server["base"]
    # Order History (root/admin/cashier)
    ctx = _login_context(browser_module, base, admin_creds)
    page = ctx.new_page()
    errs = _errors(page)
    stale = _stale_html(base, "/order-history")
    page.route("**/order-history", lambda r: r.fulfill(status=200, body=stale, content_type="text/html"))
    page.goto(f"{base}/order-history", wait_until="domcontentloaded")
    page.wait_for_function("() => document.getElementById('history-date').value !== ''")
    page.wait_for_timeout(1500)
    assert not [e for e in errs if e.startswith("pageerror")], errs
    assert page.evaluate("typeof window.liveRefresh") == "object"
    ctx.close()
