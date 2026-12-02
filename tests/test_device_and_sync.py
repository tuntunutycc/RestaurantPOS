"""Checks that need no printer: two screens staying in sync, Myanmar on a phone,
and a screen that keeps working through network drop-outs.

All run in a real browser against a throwaway server (fixtures from test_pos_ui_e2e).
"""

from __future__ import annotations

import re
import time

import httpx

from test_live_refresh_e2e import _login_context
from test_pos_ui_e2e import browser_module, e2e_server  # noqa: F401  (fixtures)

_RAW = re.compile(r"(?<![\w@./-])([a-z]{2,}(?:_[a-z]{2,})+)(?![\w@./-])")
_BROKEN = re.compile(r"(?<![\w-])(NaN|undefined|\[object Object\])(?![\w-])")

_ADMIN_TABS = [
    "#tab-dashboard",
    "#tab-cashier",
    "#tab-menu",
    "#tab-users",
    "#tab-admins",
    "#tab-audit-logs",
    "#tab-tables",
]
_DASHBOARD_SUBTABS = ["history", "reports", "staff", "incentives", "insights"]


def _myanmar(context) -> None:
    context.add_init_script("localStorage.setItem('pos_lang', 'my');")


def test_second_screen_shows_a_new_order_without_refresh(e2e_server, browser_module):
    """One screen takes an order; a table dashboard already open must update itself."""
    base, seed = e2e_server["base"], e2e_server["seed"]
    table_id = seed["table_id"]

    # The dashboard allows waiter and admin. Reuse this waiter's own token for the
    # submit: a second PIN login would revoke the session the dashboard is using.
    board = _login_context(browser_module, base, {"pin": "1111"}, pin=True)
    page = board.new_page()
    page.goto(f"{base}/table-dashboard", wait_until="domcontentloaded")
    card = f"[data-table-id='{table_id}']"
    page.wait_for_selector(card, timeout=15000)
    assert page.get_attribute(card, "data-status") == "available"
    token = page.evaluate("() => localStorage.getItem('pos_token')")

    with httpx.Client(base_url=base, timeout=15.0) as client:
        submitted = client.post(
            "/api/orders/submit",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "table_id": table_id,
                "order_type": "dine_in",
                "items": [{"menu_item_id": seed["food_id"], "quantity": 1, "selected_modifiers": []}],
            },
        )
        assert submitted.status_code == 200, submitted.text

    deadline = time.time() + 15
    while time.time() < deadline:
        if page.get_attribute(card, "data-status") == "occupied":
            break
        page.wait_for_timeout(250)
    else:
        raise AssertionError("the open dashboard never showed the table as occupied")
    board.close()


def test_admin_screens_in_myanmar_fit_a_phone(e2e_server, browser_module):
    base = e2e_server["base"]
    context = _login_context(browser_module, base, {"username": "root", "password": "root123"})
    _myanmar(context)
    page = context.new_page()
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{base}/counter", wait_until="domcontentloaded")
    page.wait_for_timeout(1200)

    problems = []
    for tab in _ADMIN_TABS:
        page.click(tab, timeout=5000)
        page.wait_for_timeout(600)
        problems += _screen_problems(page, tab)
        if tab == "#tab-dashboard":
            for sub in _DASHBOARD_SUBTABS:
                page.click(f"[data-dashboard-tab-btn={sub}]", timeout=5000)
                page.wait_for_timeout(500)
                problems += _screen_problems(page, f"dashboard/{sub}")
    context.close()
    assert not problems, "; ".join(problems)


def _screen_problems(page, where: str) -> list[str]:
    info = page.evaluate(
        """() => ({
          overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
          text: document.body.innerText || '',
          myanmar: /[\\u1000-\\u109F]/.test(document.body.innerText || ''),
        })"""
    )
    found = []
    if info["overflow"] > 1:
        found.append(f"{where}: horizontal overflow {info['overflow']}px")
    if not info["myanmar"]:
        found.append(f"{where}: no Myanmar text on screen")
    if _BROKEN.search(info["text"]):
        found.append(f"{where}: broken text {_BROKEN.findall(info['text'])[:3]}")
    leaked = sorted(set(_RAW.findall(info["text"])))
    if leaked:
        found.append(f"{where}: raw text {leaked[:5]}")
    return found


def test_waiter_screen_survives_repeated_network_drops(e2e_server, browser_module):
    """A stand-in for a long shift: the connection drops and returns many times."""
    base, seed = e2e_server["base"], e2e_server["seed"]
    context = _login_context(browser_module, base, {"pin": "1111"}, pin=True)
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{base}/waiter", wait_until="domcontentloaded")
    page.wait_for_selector(f"[data-menu-card-id='{seed['food_id']}']", timeout=15000)

    for _ in range(20):
        context.set_offline(True)
        page.wait_for_timeout(150)
        context.set_offline(False)
        page.wait_for_timeout(150)
    page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_timeout(1000)

    assert page.locator(f"[data-menu-card-id='{seed['food_id']}']").count() == 1
    assert errors == [], errors
    context.close()
