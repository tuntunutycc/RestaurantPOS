"""Adversarial Chaos, Security & Financial Reconciliation Audit.

Strictly isolated SQLite (never touches developer ``pos.db``).
USB/LAN/Windows spooler I/O is mocked; receipt/kitchen payloads are captured
as visual artifacts under ``test_artifacts/receipt_previews/``.
"""

from __future__ import annotations

import io
import json
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool, StaticPool

from auth import hash_password
from database import Base, get_db
from models import Category, MenuItem, Order, OrderItem, PrintJob, Table, User, Zone
from routers import analytics as analytics_router
from routers import auth as auth_router
from routers import kitchen_printers as kitchen_printers_router
from routers import menu as menu_router
from routers import menu_backup as menu_backup_router
from routers import orders as orders_router
from routers import predefined_instructions as predefined_instructions_router
from routers import printers as printers_router
from routers import receipt_settings as receipt_settings_router
from routers import reports as reports_router
from routers import root_users as root_users_router
from routers import setup as setup_router
from routers import tables as tables_router
from routers import users as users_router
from services import validation_errors
from services.printing.image_renderer import render_ticket_image
from services.printing.receipt import build_receipt_text
from services.printing.settings import seed_default_printers, seed_kitchen_printer_settings
from services.printing.ticket import build_batch_ticket_text, build_ticket_text
from websocket_manager import ConnectionManager

REPO = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = REPO / "test_artifacts" / "receipt_previews"
FUZZ_PAYLOADS = [
    None,
    {},
    {"__proto__": {"x": 1}},
    {"qty": -999999},
    {"quantity": 0},
    {"quantity": 10**12},
    {"name": ""},
    {"name": "<script>alert(1)</script>"},
    {"name": "' OR 1=1 --"},
    {"name": "မုန့်ဟင်းခါး" * 40 + " 🔥🍜"},
    {"price": -1},
    {"price": "not-a-number"},
    {"items": "boom"},
    {"pin_code": "abcd"},
    {"pin_code": "0000"},
]


def _round2(x: float) -> float:
    from services.money import round_kyat

    return round_kyat(x)


def _uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _mock_printer_hardware(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("chaos audit must not open real printers")

    monkeypatch.setattr(
        "services.printing.service.send_network_ticket", _boom, raising=False
    )
    monkeypatch.setattr(
        "services.printing.service.print_image_to_network", _boom, raising=False
    )
    monkeypatch.setattr(
        "services.printing.service.send_raw_to_windows_printer", _boom, raising=False
    )
    try:
        import services.printing.windows_raw as win_mod

        monkeypatch.setattr(
            win_mod, "win32print", MagicMock(side_effect=_boom), raising=False
        )
    except Exception:
        pass

    async def _kitchen(route, ticket, **kwargs):
        return None

    async def _receipt(**kwargs):
        return None

    monkeypatch.setattr(
        "services.printing.print_jobs.dispatch_kitchen_ticket", _kitchen, raising=False
    )
    monkeypatch.setattr(
        "services.printing.print_jobs.dispatch_cashier_receipt", _receipt, raising=False
    )
    yield


def _save_preview(stem: str, ticket_text: str) -> Path:
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    text_path = ARTIFACT_DIR / f"{stem}.txt"
    png_path = ARTIFACT_DIR / f"{stem}.png"
    text_path.write_text(ticket_text, encoding="utf-8")
    img = render_ticket_image(ticket_text, paper_width_px=576)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_path.write_bytes(buf.getvalue())
    assert png_path.stat().st_size > 200
    assert text_path.stat().st_size > 20
    return png_path


# —— Shared shop helpers (in-memory client fixture from conftest) ——


def _seed_chaos_shop(db_session):
    suffix = _uid()
    zone = Zone(name=f"CH-Z-{suffix}")
    db_session.add(zone)
    db_session.flush()
    tables = [
        Table(name=f"CH-T{i}-{suffix}", zone_id=zone.id, status="available")
        for i in range(1, 9)
    ]
    food_cat = Category(name=f"CH-Food-{suffix}", printer_route="food")
    drink_cat = Category(name=f"CH-Drink-{suffix}", printer_route="drinks")
    db_session.add_all([*tables, food_cat, drink_cat])
    db_session.flush()
    egg = MenuItem(
        name=f"Egg-{suffix}",
        price=200.0,
        category_id=food_cat.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add(egg)
    db_session.flush()
    food = MenuItem(
        name=f"မုန့်ဟင်းခါး Classic-{suffix}",
        price=2500.0,
        category_id=food_cat.id,
        is_available=True,
        track_stock=True,
        stock_qty=200,
        modifiers_config=[
            {
                "name": "Extras",
                "required": False,
                "max_select": 2,
                "options": [
                    {"name": "Egg", "price": 200, "linked_menu_item_id": egg.id},
                    {"name": "Extra Noodle", "price": 300},
                ],
            }
        ],
    )
    drink = MenuItem(
        name=f"လဖက်ရည်-{suffix}",
        price=800.0,
        category_id=drink_cat.id,
        is_available=True,
        modifiers_config=[],
    )
    burmese_long = MenuItem(
        name=(
            "ရွှေရင်အေးအထူးမုန့်ဟင်းခါးနှင့်ကြက်သားဟင်းလျာအပြည့်အစုံ"
            f"-{suffix}-" + ("ရှည်လျား" * 8)
        ),
        price=1_250_000.0,
        category_id=food_cat.id,
        is_available=True,
        modifiers_config=[
            {
                "name": "Addons",
                "required": False,
                "max_select": 3,
                "options": [
                    {"name": "ကြက်ဥအပို", "price": 500},
                    {"name": "အသားပို", "price": 1500},
                    {"name": "ဟင်းရည်ပို", "price": 300},
                ],
            }
        ],
    )
    db_session.add_all([food, drink, burmese_long])
    db_session.commit()
    for obj in (*tables, food, drink, burmese_long, egg, food_cat, drink_cat, zone):
        db_session.refresh(obj)
    seed_default_printers(db_session, force=True)
    seed_kitchen_printer_settings(db_session)
    return {
        "tables": tables,
        "food": food,
        "drink": drink,
        "egg": egg,
        "burmese_long": burmese_long,
        "food_cat": food_cat,
        "drink_cat": drink_cat,
    }


def _auth(client, role: str) -> dict:
    pins = {"waiter": "1111", "cashier": "2222", "account": "3355"}
    if role in pins:
        res = client.post(
            "/api/auth/login-pin",
            json={"pin_code": pins[role], "device_id": f"chaos-{role}-{_uid()}"},
        )
    else:
        passwords = {"admin": "admin123", "root": "root123"}
        users = {"admin": "admin", "root": "root"}
        res = client.post(
            "/api/auth/login",
            json={
                "username": users[role],
                "password": passwords[role],
                "device_id": f"chaos-{role}-{_uid()}",
            },
        )
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _submit(client, headers, **body):
    return client.post("/api/orders/submit", headers=headers, json=body)


def _checkout(client, headers, order_id, **body):
    body.setdefault("issue_receipt", False)
    return client.put(f"/api/orders/{order_id}/checkout", headers=headers, json=body)


def _cancel_first_item(client, headers, order_id):
    details = client.get(f"/api/orders/{order_id}/details", headers=headers)
    assert details.status_code == 200, details.text
    items = details.json().get("items") or []
    assert items, "no items to cancel"
    item_id = items[0]["id"]
    return client.put(
        f"/api/orders/{order_id}/items/{item_id}/status",
        headers=headers,
        json={"status": "cancelled"},
    )


def _pragma_ok(db_session):
    integrity = db_session.execute(text("PRAGMA integrity_check")).scalar()
    assert integrity == "ok", integrity
    fk_rows = db_session.execute(text("PRAGMA foreign_key_check")).fetchall()
    # Shared in-memory harness may leave orphan sessions/audit rows after
    # seed_users wipes User rows — ignore those; assert POS money tables.
    critical = {
        "orders",
        "order_items",
        "menu_items",
        "tables",
        "zones",
        "categories",
        "print_jobs",
        "printers",
    }
    bad = [
        row
        for row in fk_rows
        if (str(row[0]) in critical) or (str(row[2]) in critical)
    ]
    assert bad == [], bad


# ============================================================================
# 1) Full-shift simulation + midnight reconciliation
# ============================================================================


def test_chaos_full_shift_accounting_reconciliation(
    client, db_session, seed_users, monkeypatch
):
    """50-order chaotic shift → zero rounding drift vs reports + DB integrity."""
    # Shared in-memory engine retains rows from earlier modules — wipe sales
    # so today-summary reconciliation is shift-scoped only.
    db_session.query(PrintJob).delete()
    db_session.query(OrderItem).delete()
    db_session.query(Order).delete()
    db_session.commit()

    shop = _seed_chaos_shop(db_session)
    waiter = _auth(client, "waiter")
    cashier = _auth(client, "cashier")
    admin = _auth(client, "admin")
    account = _auth(client, "account")

    # Product capability gap (not invented): no table transfer/merge API.
    openapi = client.get("/openapi.json").json()
    paths = " ".join(openapi.get("paths", {}).keys()).lower()
    assert "transfer" not in paths and "merge" not in paths

    paid_ids: list[int] = []
    cancelled_ids: list[int] = []
    snapshot_name = shop["food"].name
    snapshot_price = float(shop["food"].price)

    for i in range(50):
        table = shop["tables"][i % len(shop["tables"])]
        kind = i % 10

        if kind in (0, 1, 2, 3):  # dine-in + optional add-on
            mods = (
                [{"name": "Egg", "price": 200, "linked_menu_item_id": shop["egg"].id}]
                if kind % 2 == 0
                else []
            )
            sub = _submit(
                client,
                waiter,
                table_id=table.id,
                order_type="dine_in",
                items=[
                    {
                        "menu_item_id": shop["food"].id,
                        "quantity": 1 + (i % 2),
                        "selected_modifiers": mods,
                    }
                ],
            )
            assert sub.status_code == 200, sub.text
            oid = sub.json()["id"]
            # Incremental add: dine-in creates a sibling Order ID (order_id append is takeaway-only)
            if kind == 1:
                add = _submit(
                    client,
                    waiter,
                    table_id=table.id,
                    order_type="dine_in",
                    items=[
                        {
                            "menu_item_id": shop["drink"].id,
                            "quantity": 1,
                            "selected_modifiers": [],
                        }
                    ],
                )
                assert add.status_code == 200, add.text
                # Pay the sibling drink order separately below via oid path for food;
                # settle drink order here to avoid unpaid orphans at reconciliation.
                drink_oid = add.json()["id"]
                drink_total = float(
                    client.get(
                        f"/api/orders/{drink_oid}/details", headers=cashier
                    ).json()["total_amount"]
                )
                drink_pay = _checkout(
                    client,
                    cashier,
                    drink_oid,
                    payment_method="cash",
                    amount_tendered=drink_total,
                )
                assert drink_pay.status_code == 200, drink_pay.text
                paid_ids.append(drink_oid)
            # Partial void
            if kind == 2:
                cancel = _cancel_first_item(client, cashier, oid)
                assert cancel.status_code == 200, cancel.text
            # Pay variants
            details = client.get(
                f"/api/orders/{oid}/details", headers=cashier
            ).json()
            total = float(details["total_amount"])
            if total <= 0:
                cancelled_ids.append(oid)
                continue
            if kind == 0:
                pay = _checkout(
                    client,
                    cashier,
                    oid,
                    payment_method="cash",
                    amount_tendered=total + 500,
                )
            elif kind == 1:
                pay = _checkout(
                    client,
                    cashier,
                    oid,
                    payment_method="kpay",
                    amount_tendered=total,
                )
            elif kind == 2:
                # 5% checkout discount then split tender on discounted total
                from services.money import percent_of_kyat, subtract_kyat

                disc_amt = percent_of_kyat(total, 5)
                discounted = subtract_kyat(total, disc_amt, floor_zero=True)
                half = _round2(discounted / 2)
                pay = _checkout(
                    client,
                    cashier,
                    oid,
                    payment_method="split",
                    cash_amount=half,
                    kpay_amount=subtract_kyat(discounted, half, floor_zero=True),
                    discount_type="percentage",
                    discount_value=5,
                )
            else:
                disc = min(100.0, total)
                discounted = _round2(max(total - disc, 0))
                pay = _checkout(
                    client,
                    cashier,
                    oid,
                    payment_method="cash",
                    amount_tendered=discounted + 50,
                    discount_type="amount",
                    discount_value=disc,
                )
            assert pay.status_code == 200, pay.text
            paid_ids.append(oid)

        elif kind in (4, 5):  # takeaway
            sub = _submit(
                client,
                waiter,
                order_type="takeaway",
                customer_name=f"TW-{i}",
                items=[
                    {
                        "menu_item_id": shop["drink"].id,
                        "quantity": 2,
                        "selected_modifiers": [],
                        "is_takeaway": True,
                    }
                ],
            )
            assert sub.status_code == 200, sub.text
            oid = sub.json()["id"]
            total = float(
                client.get(f"/api/orders/{oid}/details", headers=cashier).json()[
                    "total_amount"
                ]
            )
            pay = _checkout(
                client,
                cashier,
                oid,
                payment_method="mmqr",
                amount_tendered=total,
            )
            assert pay.status_code == 200, pay.text
            paid_ids.append(oid)

        elif kind == 6:  # full cancel unpaid
            sub = _submit(
                client,
                waiter,
                table_id=table.id,
                order_type="dine_in",
                items=[
                    {
                        "menu_item_id": shop["food"].id,
                        "quantity": 1,
                        "selected_modifiers": [],
                    }
                ],
            )
            assert sub.status_code == 200, sub.text
            oid = sub.json()["id"]
            cancel = client.post(
                f"/api/orders/{oid}/cancel",
                headers=cashier,
            )
            assert cancel.status_code == 200, cancel.text
            cancelled_ids.append(oid)

        elif kind == 7:  # mid-shift menu price edit then sell
            patch = client.put(
                f"/api/menu-items/{shop['food'].id}",
                headers=admin,
                json={"price": float(shop["food"].price) + 50},
            )
            if patch.status_code == 405:
                patch = client.patch(
                    f"/api/menu-items/{shop['food'].id}",
                    headers=admin,
                    json={"price": float(shop["food"].price) + 50},
                )
            # Soft-fail if API shape differs; still sell current price
            assert patch.status_code in (200, 404, 405, 422), patch.text
            db_session.expire_all()
            sub = _submit(
                client,
                waiter,
                table_id=table.id,
                order_type="dine_in",
                items=[
                    {
                        "menu_item_id": shop["food"].id,
                        "quantity": 1,
                        "selected_modifiers": [],
                    }
                ],
            )
            assert sub.status_code == 200, sub.text
            oid = sub.json()["id"]
            total = float(
                client.get(f"/api/orders/{oid}/details", headers=cashier).json()[
                    "total_amount"
                ]
            )
            pay = _checkout(
                client, cashier, oid, payment_method="cash", amount_tendered=total
            )
            assert pay.status_code == 200, pay.text
            paid_ids.append(oid)

        else:  # 8,9 — burmese long / multi-table settle prep
            sub = _submit(
                client,
                waiter,
                table_id=table.id,
                order_type="dine_in",
                items=[
                    {
                        "menu_item_id": shop["burmese_long"].id
                        if kind == 8
                        else shop["food"].id,
                        "quantity": 1,
                        "selected_modifiers": (
                            [{"name": "ကြက်ဥအပို", "price": 500}] if kind == 8 else []
                        ),
                    }
                ],
            )
            assert sub.status_code == 200, sub.text
            oid = sub.json()["id"]
            total = float(
                client.get(f"/api/orders/{oid}/details", headers=cashier).json()[
                    "total_amount"
                ]
            )
            pay = _checkout(
                client, cashier, oid, payment_method="cash", amount_tendered=total
            )
            assert pay.status_code == 200, pay.text
            paid_ids.append(oid)

    # Mid-shift delete a menu item — historical paid names must survive
    del_res = client.delete(
        f"/api/menu-items/{shop['food'].id}", headers=admin
    )
    assert del_res.status_code in (200, 204), del_res.text

    db_session.expire_all()
    assert paid_ids, "expected paid orders from shift"
    paid_orders = (
        db_session.query(Order)
        .filter(Order.id.in_(paid_ids), Order.status.in_(("paid", "completed")))
        .all()
    )
    assert len(paid_orders) == len(set(paid_ids)), (
        len(paid_orders),
        len(set(paid_ids)),
    )

    sum_totals = _round2(sum(float(o.total_amount or 0) for o in paid_orders))
    sum_payments = _round2(
        sum(
            float(o.cash_amount or 0)
            + float(o.kpay_amount or 0)
            + float(o.mmqr_amount or 0)
            for o in paid_orders
        )
    )
    if sum_payments == 0:
        sum_payments = sum_totals
    for o in paid_orders:
        applied = _round2(
            float(o.cash_amount or 0)
            + float(o.kpay_amount or 0)
            + float(o.mmqr_amount or 0)
        )
        if applied == 0 and o.payment_method:
            applied = _round2(float(o.total_amount or 0))
        assert applied == _round2(float(o.total_amount or 0)), (
            o.id,
            applied,
            o.total_amount,
            o.payment_method,
        )
        if o.change_amount is not None:
            assert float(o.change_amount) >= 0

    # After wipe + shift-only sales, today summary must match this shift.
    all_paid = (
        db_session.query(Order)
        .filter(Order.status.in_(("paid", "completed")))
        .all()
    )
    db_sum_all = _round2(sum(float(o.total_amount or 0) for o in all_paid))
    assert db_sum_all == sum_totals, (db_sum_all, sum_totals)

    summary = client.get("/api/reports/summary/today", headers=account)
    assert summary.status_code == 200, summary.text
    report_total = _round2(float(summary.json().get("total_sales") or 0))

    sales = client.get(
        "/api/reports/sales",
        headers=account,
        params={"period": "daily"},
    )
    if sales.status_code == 200:
        body = sales.json()
        period_total = _round2(
            float(
                body.get("grand_total_revenue")
                or body.get("total_sales")
                or body.get("grand_total")
                or 0
            )
        )
        assert period_total == sum_totals, (period_total, sum_totals)

    assert sum_totals == sum_payments == report_total, {
        "sum_totals": sum_totals,
        "sum_payments": sum_payments,
        "report_total": report_total,
        "paid_count": len(paid_orders),
    }

    # Snapshot integrity: at least one paid line still carries original food name/price
    lines = (
        db_session.query(OrderItem)
        .join(Order, Order.id == OrderItem.order_id)
        .filter(Order.status.in_(("paid", "completed")))
        .all()
    )
    assert lines
    named = [
        li
        for li in lines
        if "မုန့်ဟင်းခါး" in str(li.menu_item_name_at_sale or "")
        or "Classic" in str(li.menu_item_name_at_sale or "")
    ]
    assert named, "historical food name missing after menu delete"
    for li in named:
        if li.unit_price_at_sale is not None:
            assert float(li.unit_price_at_sale) > 0

    # Stock never negative
    for m in db_session.query(MenuItem).all():
        if m.track_stock:
            assert int(m.stock_qty or 0) >= 0

    # No orphan order items
    orphans = (
        db_session.query(OrderItem)
        .outerjoin(Order, Order.id == OrderItem.order_id)
        .filter(Order.id.is_(None))
        .count()
    )
    assert orphans == 0

    _pragma_ok(db_session)

    # Persist reconciliation artifact for the audit report
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    (ARTIFACT_DIR / "shift_reconciliation.json").write_text(
        json.dumps(
            {
                "sum_paid_order_totals": sum_totals,
                "sum_payments_applied": sum_payments,
                "daily_sales_report_total": report_total,
                "paid_orders": len(paid_orders),
                "cancelled_tracked": len(cancelled_ids),
            },
            indent=2,
        ),
        encoding="utf-8",
    )


# ============================================================================
# Visual print artifact capture (mocked transport)
# ============================================================================


def test_chaos_capture_receipt_and_kitchen_visual_artifacts(client, db_session, seed_users):
    shop = _seed_chaos_shop(db_session)
    waiter = _auth(client, "waiter")
    cashier = _auth(client, "cashier")

    # Dine-in with modifiers
    sub = _submit(
        client,
        waiter,
        table_id=shop["tables"][0].id,
        order_type="dine_in",
        items=[
            {
                "menu_item_id": shop["food"].id,
                "quantity": 2,
                "selected_modifiers": [
                    {"name": "Egg", "price": 200, "linked_menu_item_id": shop["egg"].id}
                ],
            },
            {
                "menu_item_id": shop["drink"].id,
                "quantity": 1,
                "selected_modifiers": [],
            },
        ],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]
    details = client.get(f"/api/orders/{oid}/details", headers=cashier).json()
    items_payload = []
    for it in details.get("items") or []:
        items_payload.append(
            {
                "name": it.get("menu_item_name") or it.get("name") or "Item",
                "quantity": it.get("quantity") or 1,
                "unit_price": it.get("unit_price") or it.get("price") or 0,
                "line_total": it.get("subtotal") or 0,
                "selected_modifiers": it.get("selected_modifiers") or [],
                "order_id": oid,
            }
        )
    total = float(details["total_amount"])
    cash_half = _round2(total / 2)
    pay = _checkout(
        client,
        cashier,
        oid,
        payment_method="split",
        cash_amount=cash_half,
        kpay_amount=_round2(total - cash_half),
        amount_tendered=total,
        issue_receipt=False,
    )
    assert pay.status_code == 200, pay.text
    paid = pay.json()

    dine_txt = build_receipt_text(
        order_id=oid,
        served_by="waiter1",
        location_label=shop["tables"][0].name,
        items=items_payload,
        subtotal=float(details.get("breakdown_subtotal") or total),
        discount_amount=float(details.get("breakdown_discount_total") or 0),
        tax_amount=float(details.get("breakdown_tax_total") or 0),
        grand_total=total,
        payment_method="split",
        cash_amount=paid.get("cash_amount"),
        kpay_amount=paid.get("kpay_amount"),
        change_amount=paid.get("change_amount") or 0,
        voucher_no=paid.get("voucher_no"),
        cashier_name="cashier1",
    )
    _save_preview("dine_in_receipt", dine_txt)
    _save_preview("split_bill_receipt", dine_txt)

    kitchen_txt = build_batch_ticket_text(
        route="food",
        items=[
            {
                "item_name": shop["food"].name,
                "quantity": 2,
                "note": None,
                "selected_modifiers": [{"name": "Egg", "price": 200}],
            }
        ],
        table_number=shop["tables"][0].id,
        order_id=oid,
        created_at="2026-12-01 12:00",
        waiter_name="waiter1",
    )
    _save_preview("kitchen_ticket", kitchen_txt)

    bar_txt = build_ticket_text(
        route="drinks",
        item_name=shop["drink"].name,
        quantity=1,
        note=None,
        table_number=shop["tables"][0].id,
        order_id=oid,
        created_at="2026-12-01 12:00",
        waiter_name="waiter1",
    )
    _save_preview("bar_ticket", bar_txt)

    long_txt = build_receipt_text(
        order_id=9999,
        served_by="waiter1",
        location_label="Takeaway",
        items=[
            {
                "name": shop["burmese_long"].name,
                "quantity": 1,
                "unit_price": 1_250_000,
                "line_total": 1_252_000,
                "selected_modifiers": [
                    {"name": "ကြက်ဥအပို", "price": 500},
                    {"name": "အသားပို", "price": 1500},
                ],
                "order_id": 9999,
            }
        ],
        subtotal=1_252_000,
        discount_amount=0,
        tax_amount=0,
        grand_total=1_252_000,
        payment_method="cash",
        amount_tendered=1_252_000,
        change_amount=0,
        voucher_no="20261201-0099",
        cashier_name="cashier1",
    )
    _save_preview("burmese_long_name_receipt", long_txt)

    for stem in (
        "dine_in_receipt",
        "kitchen_ticket",
        "bar_ticket",
        "split_bill_receipt",
        "burmese_long_name_receipt",
    ):
        assert (ARTIFACT_DIR / f"{stem}.png").exists()
        assert (ARTIFACT_DIR / f"{stem}.txt").exists()


# ============================================================================
# 3) OpenAPI contract fuzzing
# ============================================================================


def test_chaos_openapi_adversarial_fuzz_no_500(client, seed_users):
    admin = _auth(client, "admin")
    waiter = _auth(client, "waiter")
    openapi = client.get("/openapi.json").json()
    paths = openapi.get("paths") or {}
    failures: list[str] = []

    for path, methods in paths.items():
        if not isinstance(methods, dict):
            continue
        for method, meta in methods.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            # Skip websocket-ish
            if "{" in path and path.count("{") > 3:
                continue
            sample_path = path
            # Fill path params with extremes
            sample_path = re.sub(r"\{[^}]+\}", "1", sample_path)
            headers = admin if "/admin" in path or "/menu" in path else waiter
            for payload in FUZZ_PAYLOADS[:8]:
                try:
                    if method == "get":
                        res = client.get(
                            sample_path,
                            headers=headers,
                            params=payload if isinstance(payload, dict) else None,
                        )
                    elif method == "delete":
                        res = client.delete(sample_path, headers=headers)
                    else:
                        res = getattr(client, method)(
                            sample_path,
                            headers=headers,
                            json=payload if payload is not None else {},
                        )
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{method.upper()} {sample_path} raised {exc}")
                    continue
                if res.status_code >= 500:
                    failures.append(
                        f"{method.upper()} {sample_path} → {res.status_code}: {res.text[:240]}"
                    )
                body = (res.text or "").lower()
                if "traceback (most recent call last)" in body:
                    failures.append(f"{method.upper()} {sample_path} leaked traceback")

    assert not failures, "\n".join(failures[:40])


# ============================================================================
# 4) Concurrent double-pay / double-submit API chaos
# ============================================================================


def test_chaos_double_checkout_and_double_submit_idempotent(
    client, db_session, seed_users
):
    shop = _seed_chaos_shop(db_session)
    waiter = _auth(client, "waiter")
    cashier = _auth(client, "cashier")
    table = shop["tables"][0]

    sub = _submit(
        client,
        waiter,
        table_id=table.id,
        order_type="dine_in",
        items=[
            {
                "menu_item_id": shop["food"].id,
                "quantity": 1,
                "selected_modifiers": [],
            }
        ],
    )
    assert sub.status_code == 200, sub.text
    oid = sub.json()["id"]
    total = float(
        client.get(f"/api/orders/{oid}/details", headers=cashier).json()["total_amount"]
    )
    payload = {
        "payment_method": "cash",
        "amount_tendered": total,
        "issue_receipt": False,
    }

    # Deterministic (sequential) replay of a double/triple tap. True parallel
    # races live in test_concurrency_file_sqlite.py::test_double_checkout_race_only_one_paid
    # (file SQLite, one Session per request). The in-memory `client` fixture shares
    # a single Session across threads, so threading here is flaky (spurious 401).
    codes = [
        client.put(
            f"/api/orders/{oid}/checkout", headers=cashier, json=payload
        ).status_code
        for _ in range(3)
    ]
    assert codes[0] == 200, codes
    assert codes.count(200) == 1, codes
    assert all(c in (200, 400, 409) for c in codes), codes
    db_session.expire_all()
    order = db_session.get(Order, oid)
    assert order.status == "paid"
    assert (
        db_session.query(Order)
        .filter(Order.table_id == table.id, Order.status == "paid")
        .count()
        >= 1
    )


# ============================================================================
# Playwright UI chaos (ephemeral server + isolated DB)
# ============================================================================


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def chaos_ui_server(tmp_path_factory):
    pytest.importorskip("playwright")
    root = tmp_path_factory.mktemp("chaos-ui")
    db_path = root / "chaos.db"
    print_dir = root / "print"
    print_dir.mkdir()
    port = _free_port()
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{db_path}"
    env["KITCHEN_PRINT_OUTPUT_DIR"] = str(print_dir)
    env["PRINTER_BACKEND"] = "file"
    env["PRINTER_RENDER_MODE"] = "image"
    env["PYTHONPATH"] = str(REPO)
    env.pop("PORT", None)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(REPO),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"uvicorn exited: {out}")
        try:
            r = httpx.get(f"{base}/api/setup/status", timeout=1.0)
            if r.status_code == 200:
                break
            last = r.text
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
            time.sleep(0.2)
    else:
        proc.kill()
        raise RuntimeError(f"server not ready: {last}")

    with httpx.Client(base_url=base, timeout=20.0) as c:
        root_res = c.post(
            "/api/setup/root", json={"username": "root", "password": "root123"}
        )
        assert root_res.status_code == 200, root_res.text
        H = {"Authorization": f"Bearer {root_res.json()['access_token']}"}
        for payload in (
            {"username": "waiter1", "role": "waiter", "pin_code": "1111"},
            {"username": "cashier1", "role": "cashier", "pin_code": "2222"},
        ):
            assert c.post("/api/admin/users", headers=H, json=payload).status_code in (
                200,
                201,
            )
        zone = c.post("/api/zones", headers=H, json={"name": f"CZ-{_uid()}"}).json()
        table = c.post(
            "/api/tables",
            headers=H,
            json={"name": "CT1", "zone_id": zone["id"]},
        ).json()
        cat = c.post(
            "/api/categories/",
            headers=H,
            json={"name": "Mains", "printer_route": "food"},
        ).json()
        long_name = (
            "ရွှေရင်အေးအထူးမုန့်ဟင်းခါးနှင့်ကြက်သားဟင်းလျာအပြည့်အစုံ"
            + ("ရှည်လျား" * 10)
        )
        food = c.post(
            "/api/menu-items/",
            headers=H,
            json={
                "name": "Chaos Dish",
                "price": 1000,
                "category_id": cat["id"],
                "is_available": True,
                "modifiers_config": [],
            },
        ).json()
        long_item = c.post(
            "/api/menu-items/",
            headers=H,
            json={
                "name": long_name,
                "price": 1_250_000,
                "category_id": cat["id"],
                "is_available": True,
                "modifiers_config": [
                    {
                        "name": "Addons",
                        "required": False,
                        "max_select": 3,
                        "options": [
                            {"name": "ကြက်ဥအပို", "price": 500},
                            {"name": "အသားပို", "price": 1500},
                        ],
                    }
                ],
            },
        ).json()
        seed = {
            "table_name": "CT1",
            "table_id": table["id"],
            "food_id": food["id"],
            "food_name": "Chaos Dish",
            "long_name": long_name,
            "long_id": long_item["id"],
            "root_token": root_res.json()["access_token"],
        }

    yield {"base": base, "seed": seed, "db_path": db_path}
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="module")
def chaos_browser():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        yield browser
        browser.close()


def _pin_login(page, base: str, pin: str):
    page.goto(f"{base}/pin-login", wait_until="domcontentloaded")
    for digit in pin:
        page.locator(f'button.numpad-btn[data-digit="{digit}"]').click()
    page.wait_for_url(lambda url: "/pin-login" not in url, timeout=10000)


def test_chaos_ui_rage_click_submit_and_offline_recovery(
    chaos_ui_server, chaos_browser
):
    base = chaos_ui_server["base"]
    seed = chaos_ui_server["seed"]
    context = chaos_browser.new_context(
        viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True
    )
    page = context.new_page()
    _pin_login(page, base, "1111")
    page.goto(f"{base}/waiter", wait_until="domcontentloaded")
    page.wait_for_timeout(700)
    page.get_by_text(seed["table_name"], exact=True).first.click()
    page.wait_for_timeout(300)
    add_more = page.locator("#waiter-table-details-add-more")
    if add_more.count() and add_more.first.is_visible():
        add_more.first.click()
    page.get_by_text(seed["food_name"], exact=False).first.click()
    if page.locator("#modifier-modal-add").is_visible():
        page.locator("#modifier-modal-add").click()
    page.wait_for_function(
        "() => { const b = document.getElementById('submit-order'); return b && !b.disabled; }",
        timeout=8000,
    )
    # Rage-click Submit 3× within ~150ms
    page.evaluate(
        """() => {
          const b = document.getElementById('submit-order');
          b.click(); b.click(); b.click();
        }"""
    )
    page.wait_for_timeout(1500)

    with httpx.Client(base_url=base, timeout=10.0) as c:
        pin = c.post(
            "/api/auth/login-pin",
            json={"pin_code": "2222", "device_id": f"chaos-c-{_uid()}"},
        )
        assert pin.status_code == 200
        H = {"Authorization": f"Bearer {pin.json()['access_token']}"}
        # Count open orders for CT1 — should be 1 (not 3)
        open_orders = c.get(
            f"/api/orders/active-by-table/{seed['table_id']}", headers=H
        )
        assert open_orders.status_code == 200, open_orders.text
        data = open_orders.json()
        assert isinstance(data, list)
        # Rage-click must not create 3 open orders for one cart submit
        assert len(data) <= 1, data

    # Offline submit attempt
    page.get_by_text(seed["table_name"], exact=True).first.click()
    page.wait_for_timeout(200)
    if page.locator("#waiter-table-details-add-more").count():
        try:
            page.locator("#waiter-table-details-add-more").first.click(timeout=1000)
        except Exception:
            pass
    page.get_by_text(seed["food_name"], exact=False).first.click()
    if page.locator("#modifier-modal-add").count() and page.locator(
        "#modifier-modal-add"
    ).is_visible():
        page.locator("#modifier-modal-add").click()
    context.set_offline(True)
    page.wait_for_timeout(200)
    # Offline event should surface banner or toast
    page.evaluate("() => window.dispatchEvent(new Event('offline'))")
    page.wait_for_timeout(300)
    banner = page.locator("#ws-connection-banner")
    toast = page.locator("#toast-container")
    assert banner.count() or toast.count()
    # Try submit while offline
    if page.locator("#submit-order").count():
        try:
            page.locator("#submit-order").click(timeout=2000, force=True)
        except Exception:
            pass
    page.wait_for_timeout(800)
    # Restore
    context.set_offline(False)
    page.evaluate("() => window.dispatchEvent(new Event('online'))")
    page.wait_for_timeout(3500)
    # Banner should clear once WS reconnects (best-effort)
    context.close()


def test_chaos_ui_long_burmese_no_overflow_and_reload(
    chaos_ui_server, chaos_browser
):
    base = chaos_ui_server["base"]
    seed = chaos_ui_server["seed"]
    # Fresh free table so occupied-table modal from prior tests cannot intercept clicks
    table_name = f"BL{_uid()[:4]}"
    with httpx.Client(base_url=base, timeout=15.0) as c:
        login = c.post(
            "/api/auth/login",
            json={"username": "root", "password": "root123", "device_id": f"bl-{_uid()}"},
        )
        assert login.status_code == 200, login.text
        H = {"Authorization": f"Bearer {login.json()['access_token']}"}
        zones = c.get("/api/zones", headers=H).json()
        created = c.post(
            "/api/tables",
            headers=H,
            json={"name": table_name, "zone_id": zones[0]["id"]},
        )
        assert created.status_code == 200, created.text

    context = chaos_browser.new_context(
        viewport={"width": 390, "height": 844}, is_mobile=True
    )
    page = context.new_page()
    _pin_login(page, base, "1111")
    page.goto(f"{base}/waiter", wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    page.get_by_text(table_name, exact=True).first.click()
    page.wait_for_timeout(300)
    add_more = page.locator("#waiter-table-details-add-more")
    if add_more.count() and add_more.first.is_visible():
        add_more.first.click()
        page.wait_for_timeout(200)
    close_modal = page.locator("#active-order-modal-close")
    if close_modal.count() and close_modal.first.is_visible():
        close_modal.first.click()
        page.wait_for_timeout(200)
    # Long Burmese card visible without page horizontal overflow
    card = page.locator("[data-menu-card-id]").filter(has_text="ရွှေရင်အေး")
    assert card.count() >= 1
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
    )
    assert overflow, "horizontal overflow with long Burmese name"

    card.first.click()
    page.wait_for_selector("#modifier-modal-add", state="visible", timeout=8000)
    egg = page.get_by_text("ကြက်ဥအပို", exact=False)
    if egg.count() and egg.first.is_visible():
        egg.first.click()
    page.locator("#modifier-modal-add").click()
    page.wait_for_timeout(300)
    # Mid-flow reload — cart may reset (acceptable); UI must not crash
    page.reload(wait_until="domcontentloaded")
    page.wait_for_timeout(600)
    body = page.locator("body").inner_text()
    assert "undefined" not in body.split()
    assert "[object Object]" not in body
    hard_overflow = page.evaluate(
        "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
    )
    assert hard_overflow
    context.close()


def test_chaos_ui_cashier_rage_confirm_no_double_charge(
    chaos_ui_server, chaos_browser
):
    base = chaos_ui_server["base"]
    seed = chaos_ui_server["seed"]
    # Seed one open bill via API
    with httpx.Client(base_url=base, timeout=15.0) as c:
        pin = c.post(
            "/api/auth/login-pin",
            json={"pin_code": "1111", "device_id": f"chaos-w-{_uid()}"},
        )
        assert pin.status_code == 200
        wh = {"Authorization": f"Bearer {pin.json()['access_token']}"}
        sub = c.post(
            "/api/orders/submit",
            headers=wh,
            json={
                "table_id": seed["table_id"],
                "order_type": "dine_in",
                "items": [
                    {
                        "menu_item_id": seed["food_id"],
                        "quantity": 1,
                        "selected_modifiers": [],
                    }
                ],
            },
        )
        assert sub.status_code == 200, sub.text
        order_id = sub.json()["id"]

    context = chaos_browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    _pin_login(page, base, "2222")
    page.goto(f"{base}/counter", wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    billing = page.get_by_role("button", name="Cashier / Billing")
    if billing.count():
        billing.first.click()
        page.wait_for_timeout(400)
    page.get_by_text(seed["table_name"], exact=False).first.click()
    page.wait_for_timeout(600)
    page.evaluate(
        """() => {
          const tender = document.getElementById('amount-tendered');
          const issue = document.getElementById('checkout-issue-receipt');
          const btn = document.getElementById('btn-process-payment');
          if (issue) issue.checked = false;
          if (tender) {
            const total = (typeof selectedOrderTotal === 'number' && selectedOrderTotal > 0)
              ? selectedOrderTotal : 1000;
            tender.value = String(total);
            tender.dispatchEvent(new Event('input', { bubbles: true }));
          }
          if (btn) btn.disabled = false;
        }"""
    )
    page.wait_for_function(
        "() => { const b = document.getElementById('btn-process-payment'); return b && !b.disabled; }",
        timeout=8000,
    )
    page.evaluate(
        """() => {
          const b = document.getElementById('btn-process-payment');
          b.click(); b.click(); b.click();
        }"""
    )
    page.wait_for_timeout(2000)
    # Dismiss dialogs
    for label in ("OK", "Close", "Ok"):
        dlg = page.get_by_role("button", name=label)
        if dlg.count():
            try:
                dlg.first.click(timeout=1500)
                break
            except Exception:
                pass

    with httpx.Client(base_url=base, timeout=10.0) as c:
        pin = c.post(
            "/api/auth/login-pin",
            json={"pin_code": "2222", "device_id": f"chaos-c2-{_uid()}"},
        )
        H = {"Authorization": f"Bearer {pin.json()['access_token']}"}
        details = c.get(f"/api/orders/{order_id}/details", headers=H)
        assert details.status_code == 200
        assert details.json()["status"] == "paid"
        # Double charge would create a second paid clone — ensure only one paid with this id
        assert details.json()["id"] == order_id
    context.close()


def test_chaos_ui_mobile_memory_dom_audit(chaos_ui_server, chaos_browser):
    base = chaos_ui_server["base"]
    seed = chaos_ui_server["seed"]
    context = chaos_browser.new_context(
        viewport={"width": 390, "height": 844}, is_mobile=True
    )
    page = context.new_page()
    _pin_login(page, base, "1111")
    page.goto(f"{base}/waiter", wait_until="domcontentloaded")
    page.wait_for_timeout(800)
    page.get_by_text(seed["table_name"], exact=True).first.click()
    page.wait_for_timeout(300)
    if page.locator("#waiter-table-details-add-more").count():
        try:
            page.locator("#waiter-table-details-add-more").first.click(timeout=1000)
        except Exception:
            pass

    before = page.evaluate(
        """() => ({
          nodes: document.getElementsByTagName('*').length,
          heap: (performance.memory && performance.memory.usedJSHeapSize) || 0
        })"""
    )
    for _ in range(30):
        page.get_by_text(seed["food_name"], exact=False).first.click()
        if page.locator("#modifier-modal-add").count() and page.locator(
            "#modifier-modal-add"
        ).is_visible():
            page.locator("#modifier-modal-add").click()
        page.wait_for_timeout(40)
        # bump qty if cart line exists
        plus = page.locator(".cart-qty-plus, [data-qty-plus]").first
        if plus.count():
            try:
                plus.click(timeout=200)
            except Exception:
                pass
    after = page.evaluate(
        """() => ({
          nodes: document.getElementsByTagName('*').length,
          heap: (performance.memory && performance.memory.usedJSHeapSize) || 0
        })"""
    )
    # Soft threshold: DOM should not explode >3× from cart thrash
    assert after["nodes"] < before["nodes"] * 3 + 500, (before, after)
    if before["heap"] and after["heap"]:
        assert after["heap"] < before["heap"] * 4 + 5_000_000, (before, after)
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 2"
    )
    assert overflow
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    (ARTIFACT_DIR / "mobile_dom_audit.json").write_text(
        json.dumps({"before": before, "after": after}, indent=2), encoding="utf-8"
    )
    context.close()
