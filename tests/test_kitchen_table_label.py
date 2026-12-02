"""FR-6a: the kitchen slip header prints the table's configured name, never its id.

Regression (2026-12-02): 31 numbered tables + one named "Office" (id 32). The receipt said
"Office", the kitchen slip said "Table: 32" because the slip used a number derived from the
table id for every non-numeric name.
"""

from __future__ import annotations

import re
import uuid

import pytest

from models import Category, MenuItem, Table, Zone
from test_mixed_takeaway_kitchen_slip import slip_mode, slip_texts  # noqa: F401  (fixtures)


def _seed(db_session, table_names: list[str]):
    suffix = uuid.uuid4().hex[:8]
    zone = Zone(name=f"KL-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    tables = [Table(name=n, zone_id=zone.id, status="available") for n in table_names]
    food = Category(name=f"KL-F-{suffix}", printer_route="food")
    db_session.add_all([*tables, food])
    db_session.flush()
    dish = MenuItem(name=f"Dish-{suffix}", price=1000.0, category_id=food.id, is_available=True, modifiers_config=[])
    db_session.add(dish)
    db_session.commit()
    for obj in (*tables, dish):
        db_session.refresh(obj)
    return tables, dish


def _submit(client, auth_headers, table, dish):
    res = client.post(
        "/api/orders/submit",
        headers=auth_headers("waiter"),
        json={
            "table_id": table.id,
            "order_type": "dine_in",
            "items": [{"menu_item_id": dish.id, "quantity": 1, "selected_modifiers": []}],
        },
    )
    assert res.status_code == 200, res.text
    return res.json()


def _header(text: str) -> str:
    line = next(ln for ln in text.splitlines() if ln.startswith("Table:"))
    return line[len("Table:") :].strip()


@pytest.mark.parametrize("mode", ["per_item", "combined"])
def test_slip_prints_table_name_not_table_id(client, db_session, auth_headers, slip_mode, slip_texts, mode):
    slip_mode(mode)
    tag = uuid.uuid4().hex[:4]
    names = [f"Office-{tag}", f"31A-{tag}", f"05-{tag}", f"Table 7-{tag}"]
    tables, dish = _seed(db_session, names)
    for table in tables:
        slip_texts.clear()
        _submit(client, auth_headers, table, dish)
        assert slip_texts, "no kitchen slip was produced"
        headers = {_header(text) for _route, text in slip_texts}
        assert headers == {table.name}, (table.name, table.id, headers)
        assert str(table.id) != table.name


def test_table_id_equal_to_another_tables_number_does_not_leak(client, db_session, auth_headers, slip_mode, slip_texts):
    """The exact shop case: the last (non-numeric) table gets id 32; slip must not say 32."""
    slip_mode("per_item")
    tag = uuid.uuid4().hex[:4]
    tables, dish = _seed(db_session, [f"Office-{tag}"])
    office = tables[0]
    _submit(client, auth_headers, office, dish)
    text = slip_texts[-1][1]
    assert f"Table: Office-{tag}" in text
    assert not re.search(rf"Table:\s*{office.id}\b", text), text


def test_numeric_table_names_still_print_as_named(client, db_session, auth_headers, slip_mode, slip_texts):
    slip_mode("per_item")
    # Digits-only names: the printed text equals the configured name (not a re-formatted int).
    tag = str(uuid.uuid4().int % 9000 + 1000)
    tables, dish = _seed(db_session, [tag])
    _submit(client, auth_headers, tables[0], dish)
    assert _header(slip_texts[-1][1]) == tag


def test_slip_header_equals_receipt_label(client, db_session, auth_headers, slip_mode, slip_texts, tmp_path, monkeypatch):
    """Kitchen slip and the real cashier receipt (file backend) agree on the table label."""
    slip_mode("per_item")
    monkeypatch.setenv("PRINTER_BACKEND", "file")
    monkeypatch.setenv("PRINTER_RENDER_MODE", "text")
    monkeypatch.setenv("KITCHEN_PRINT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("PRINTER_CASHIER_HOST", raising=False)

    tag = uuid.uuid4().hex[:4]
    tables, dish = _seed(db_session, [f"Office-{tag}"])
    order = _submit(client, auth_headers, tables[0], dish)
    kitchen_label = _header(slip_texts[-1][1])
    monkeypatch.undo()  # restore the real dispatcher for the receipt

    monkeypatch.setenv("PRINTER_BACKEND", "file")
    monkeypatch.setenv("PRINTER_RENDER_MODE", "text")
    monkeypatch.setenv("KITCHEN_PRINT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("PRINTER_CASHIER_HOST", raising=False)
    res = client.put(
        f"/api/orders/{order['id']}/checkout",
        headers=auth_headers("cashier"),
        json={"payment_method": "cash", "amount_tendered": 1000, "issue_receipt": True},
    )
    assert res.status_code == 200, res.text
    receipt = (tmp_path / "cashier_printer_output.txt").read_text(encoding="utf-8")
    assert _header(receipt) == kitchen_label == f"Office-{tag}"
