"""Wave 4: C3 sold-out beside name + C4 freeze Serial+Name (static layout contracts)."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_counter_menu_table_freezes_serial_and_name():
    html = (ROOT / "static" / "counter.html").read_text(encoding="utf-8")
    assert "menu-col-serial" in html
    assert "menu-col-name" in html
    # Serial pinned at left:0; Name offset so both stay visible while scrolling.
    assert "th.menu-col-serial" in html or "td.menu-col-serial" in html
    assert "left: 0" in html
    assert "left: 3.5rem" in html
    assert 'class="menu-col-serial' in html
    assert 'class="menu-col-name' in html


def test_counter_js_cashier_availability_toggle_beside_name():
    js = (ROOT / "static" / "counter.js").read_text(encoding="utf-8")
    # Toggle is composed into the name cell for non-admin; not into Actions.
    assert "Cashier: In Stock / Sold Out sits beside the name" in js
    assert "nameCellInner" in js
    assert "${cashierToggle}" in js
    assert "actionsInner" in js
    # Actions placeholder for cashier — toggle must not be the actions cell content.
    assert "isAdminPanel\n        ? `<div class=\"flex flex-wrap gap-1 justify-end\">${adminActions}</div>`" in js or (
        "adminActions" in js and "text-slate-400 text-xs" in js
    )
    name_block = js.split("const nameCellInner", 1)[1].split("const actionsInner", 1)[0]
    assert "cashierToggle" in name_block
    actions_block = js.split("const actionsInner", 1)[1].split("return `", 1)[0]
    assert "cashierToggle" not in actions_block
