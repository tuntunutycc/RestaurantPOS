"""Cashier/admin can set stock_qty; track_stock remains admin-only."""

import uuid

from models import Category, MenuItem


def _tracked_item(db_session, *, stock=5, available=True):
    suffix = uuid.uuid4().hex[:8]
    cat = Category(name=f"StockRBAC-{suffix}", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name=f"Tracked-{suffix}",
        price=1000.0,
        category_id=cat.id,
        is_available=available,
        track_stock=True,
        stock_qty=stock,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)
    return item


def test_cashier_can_patch_stock_qty(client, auth_headers, db_session):
    item = _tracked_item(db_session, stock=5)
    res = client.patch(
        f"/api/menu-items/{item.id}/stock",
        headers=auth_headers("cashier"),
        json={"stock_qty": 12},
    )
    assert res.status_code == 200, res.text
    assert res.json()["stock_qty"] == 12
    assert res.json()["is_available"] is True


def test_admin_can_patch_stock_qty(client, auth_headers, db_session):
    item = _tracked_item(db_session, stock=3)
    res = client.patch(
        f"/api/menu-items/{item.id}/stock",
        headers=auth_headers("admin"),
        json={"stock_qty": 1},
    )
    assert res.status_code == 200, res.text
    assert res.json()["stock_qty"] == 1


def test_stock_qty_zero_marks_unavailable(client, auth_headers, db_session):
    item = _tracked_item(db_session, stock=4, available=True)
    res = client.patch(
        f"/api/menu-items/{item.id}/stock",
        headers=auth_headers("cashier"),
        json={"stock_qty": 0},
    )
    assert res.status_code == 200, res.text
    assert res.json()["stock_qty"] == 0
    assert res.json()["is_available"] is False


def test_restock_does_not_auto_enable(client, auth_headers, db_session):
    item = _tracked_item(db_session, stock=0, available=False)
    res = client.patch(
        f"/api/menu-items/{item.id}/stock",
        headers=auth_headers("cashier"),
        json={"stock_qty": 8},
    )
    assert res.status_code == 200, res.text
    assert res.json()["stock_qty"] == 8
    assert res.json()["is_available"] is False


def test_untracked_item_stock_patch_rejected(client, auth_headers, db_session):
    suffix = uuid.uuid4().hex[:8]
    cat = Category(name=f"NoTrack-{suffix}", printer_route="food")
    db_session.add(cat)
    db_session.flush()
    item = MenuItem(
        name=f"Plain-{suffix}",
        price=500.0,
        category_id=cat.id,
        is_available=True,
        track_stock=False,
        stock_qty=0,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)

    res = client.patch(
        f"/api/menu-items/{item.id}/stock",
        headers=auth_headers("cashier"),
        json={"stock_qty": 3},
    )
    assert res.status_code == 400, res.text


def test_waiter_cannot_patch_stock_qty(client, auth_headers, db_session):
    item = _tracked_item(db_session)
    res = client.patch(
        f"/api/menu-items/{item.id}/stock",
        headers=auth_headers("waiter"),
        json={"stock_qty": 9},
    )
    assert res.status_code == 403, res.text


def test_cashier_cannot_enable_track_stock_via_put(client, auth_headers, db_session):
    item = _tracked_item(db_session, stock=2)
    # Even turning tracking off via full update is admin-only.
    res = client.put(
        f"/api/menu-items/{item.id}",
        headers=auth_headers("cashier"),
        json={"track_stock": False, "stock_qty": 99},
    )
    assert res.status_code == 403, res.text
