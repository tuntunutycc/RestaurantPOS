"""Old databases must keep their data when a newer server starts.

Startup adds missing columns and retires the old "one open order per table" and
unique-voucher indexes. This builds a database that looks like an older release
(columns removed, legacy indexes present, one paid order inside), boots the real
server against it, and checks the order, its total and its voucher survive.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

import auth
from models import Base, Category, MenuItem, Order, OrderItem, Table, User, Zone
from test_pos_ui_e2e import REPO, _free_port

PAID_TOTAL = 1234.5
VOUCHER_DATE = "20261201"
VOUCHER_SEQ = 7

# Columns the startup ALTERs add back. None of them is indexed or a foreign key,
# so SQLite allows DROP COLUMN.
_DROPPED_COLUMNS = (
    ("menu_items", "modifiers_config"),
    ("menu_items", "description"),
    ("orders", "payment_method"),
    ("orders", "cash_amount"),
    ("order_items", "unit_tax_at_sale"),
    ("categories", "printer_route"),
)


def _build_old_database(db_path: Path) -> None:
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    db.add(User(username="root", password_hash=auth.hash_password("root123"), role="root"))
    zone = Zone(name="Old Hall")
    db.add(zone)
    db.flush()
    table = Table(name="T-old", zone_id=zone.id, status="occupied")
    category = Category(name="Mains", printer_route="food")
    db.add_all([table, category])
    db.flush()
    item = MenuItem(name="Old Dish", price=PAID_TOTAL, category_id=category.id)
    db.add(item)
    db.flush()
    order = Order(
        table_id=table.id,
        order_type="dine_in",
        status="paid",
        total_amount=PAID_TOTAL,
        voucher_date=VOUCHER_DATE,
        voucher_seq=VOUCHER_SEQ,
    )
    db.add(order)
    db.flush()
    db.add(
        OrderItem(
            order_id=order.id,
            menu_item_id=item.id,
            quantity=1,
            subtotal=PAID_TOTAL,
            item_status="served",
            selected_modifiers=[],
            menu_item_name_at_sale="Old Dish",
            unit_price_at_sale=PAID_TOTAL,
        )
    )
    db.commit()
    order_id = order.id
    db.close()

    with engine.begin() as conn:
        for table_name, column in _DROPPED_COLUMNS:
            conn.execute(text(f"ALTER TABLE {table_name} DROP COLUMN {column}"))
        # The two indexes older releases carried and current startup must retire.
        conn.execute(
            text(
                "CREATE UNIQUE INDEX idx_one_active_order_per_table ON orders(table_id) "
                "WHERE status IN ('open', 'dining')"
            )
        )
        conn.execute(
            text(
                "CREATE UNIQUE INDEX ux_orders_voucher ON orders(voucher_date, voucher_seq)"
            )
        )
    engine.dispose()
    return order_id


def _indexes(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.connect() as conn:
        names = {row[1] for row in conn.execute(text("PRAGMA index_list('orders')"))}
    engine.dispose()
    return names


def test_old_database_upgrades_on_startup_without_losing_paid_orders(tmp_path):
    db_path = tmp_path / "old.db"
    order_id = _build_old_database(db_path)
    before = _indexes(db_path)
    assert "idx_one_active_order_per_table" in before
    assert "ux_orders_voucher" in before

    print_dir = tmp_path / "print"
    print_dir.mkdir()
    port = _free_port()
    env = {
        **__import__("os").environ,
        "DATABASE_URL": f"sqlite:///{db_path}",
        "PRINTER_BACKEND": "file",
        "KITCHEN_PRINT_OUTPUT_DIR": str(print_dir),
        "PYTHONPATH": str(REPO),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(REPO), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 40
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited: {proc.stdout.read()}")
            try:
                if httpx.get(f"{base}/api/health", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("upgraded server did not become ready")

        with httpx.Client(base_url=base, timeout=15.0) as client:
            login = client.post("/api/auth/login", json={"username": "root", "password": "root123"})
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

            detail = client.get(f"/api/orders/{order_id}/details", headers=headers)
            assert detail.status_code == 200, detail.text
            body = detail.json()
            assert body["status"] == "paid"
            assert body["total_amount"] == PAID_TOTAL
            assert body["voucher_no"]
            assert body["items"][0]["menu_item_name"] == "Old Dish"

            menu = client.get("/api/menu-items/", headers=headers)
            assert menu.status_code == 200, menu.text
            dish = next(i for i in menu.json() if i["name"] == "Old Dish")
            # Columns the old database lacked come back with their safe defaults.
            assert dish["is_available"] is True
            assert dish["modifiers_config"] == []

            report = client.get("/api/reports/summary/today", headers=headers)
            assert report.status_code == 200, report.text
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    after = _indexes(db_path)
    assert "idx_one_active_order_per_table" not in after, "legacy one-order-per-table index survived"
    assert "ux_orders_voucher" not in after, "legacy unique voucher index survived"
    assert "ix_orders_voucher" in after
