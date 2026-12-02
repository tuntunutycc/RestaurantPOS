"""FR-CN5: Menu Management layout — stacked, full width, one-line row actions."""

from __future__ import annotations

import httpx
import pytest

from test_live_refresh_e2e import _login_context
from test_pos_ui_e2e import browser_module, e2e_server  # noqa: F401  (fixtures)

ADMIN = {"username": "layout_admin", "password": "admin12345"}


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


def _open_menu(page, base: str):
    page.goto(f"{base}/counter", wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    page.locator("#tab-menu").click()
    page.wait_for_function("() => document.querySelectorAll('#menu-items-list tr').length > 0")
    page.wait_for_timeout(400)


def test_admin_menu_categories_above_items_full_width_one_line_rows(e2e_server, browser_module, admin_creds):
    import json
    import os
    import uuid

    ctx = browser_module.new_context(viewport={"width": 1440, "height": 900})

    with httpx.Client(base_url=e2e_server["base"], timeout=15.0) as client:
        login = client.post(
            "/api/auth/login", json={**admin_creds, "device_id": f"lay-{uuid.uuid4().hex[:6]}"}
        ).json()
    ctx.add_init_script(
        "localStorage.setItem('pos_token', %r); localStorage.setItem('pos_user', %r);"
        % (login["access_token"], json.dumps(login["user"]))
    )
    page = ctx.new_page()
    _open_menu(page, e2e_server["base"])

    if os.environ.get("POS_E2E_SHOTS"):
        page.screenshot(path=os.environ["POS_E2E_SHOTS"], full_page=True)

    cats = page.locator("#menu-categories-section").bounding_box()
    items = page.locator("#menu-items-section").bounding_box()
    # L1: stacked
    assert cats["y"] + cats["height"] <= items["y"] + 1, (cats, items)
    # L2: full width, both sections equally wide
    assert items["width"] >= 1000, items
    assert abs(items["width"] - cats["width"]) <= 4, (cats, items)

    # L3: every row: all action buttons on one line, row stays single-line height
    rows = page.locator("#menu-items-list tr")
    assert rows.count() >= 3
    for i in range(rows.count()):
        row = rows.nth(i)
        box = row.bounding_box()
        assert box["height"] <= 64, (i, box)
        btns = row.locator(".menu-row-actions button")
        assert btns.count() == 4
        ys = [btns.nth(j).bounding_box()["y"] for j in range(4)]
        assert max(ys) - min(ys) <= 2, (i, ys)

    # L4: other tabs keep the narrow page
    page.locator("#tab-cashier").click()
    page.wait_for_timeout(400)
    assert page.locator("#counter-container").bounding_box()["width"] <= 1030
    page.locator("#tab-menu").click()
    page.wait_for_timeout(400)
    assert page.locator("#counter-container").bounding_box()["width"] > 1200
    ctx.close()


def test_cashier_menu_table_is_full_width(e2e_server, browser_module):
    ctx = _login_context(browser_module, e2e_server["base"], {"pin": "2222"}, pin=True)
    page = ctx.new_page()
    page.set_viewport_size({"width": 1440, "height": 900})
    _open_menu(page, e2e_server["base"])
    assert page.locator("#menu-items-section").bounding_box()["width"] >= 1000
    assert not page.locator("#menu-categories-section").is_visible()
    ctx.close()
