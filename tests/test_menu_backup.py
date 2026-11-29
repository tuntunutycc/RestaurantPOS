"""Menu backup download + replace-restore (specs/feature-menu-backup)."""

from __future__ import annotations

from datetime import datetime

import pytest

from models import Category, MenuItem, Order, OrderItem, PrintJob, Table, Zone
from schemas import MENU_BACKUP_ARCHIVED_CATEGORY_NAME, MENU_BACKUP_FORMAT, MENU_BACKUP_VERSION

BACKUP_URL = "/api/admin/menu-backup"
RESTORE_URL = "/api/admin/menu-restore"


@pytest.fixture()
def wipe_menu(db_session):
    """Shared test DB: clear menu (+ order lines that block deletes) around each test."""

    def _wipe():
        db_session.query(PrintJob).delete()
        db_session.query(OrderItem).delete()
        db_session.query(Order).delete()
        db_session.query(MenuItem).delete()
        db_session.query(Category).delete()
        db_session.commit()

    _wipe()
    yield
    _wipe()


def _seed_menu(db_session):
    food = Category(name="Food", printer_route="food")
    drinks = Category(name="Drinks", printer_route="drinks")
    db_session.add_all([food, drinks])
    db_session.flush()
    egg = MenuItem(
        name="Egg",
        price=500.0,
        category_id=food.id,
        is_available=True,
        is_promoted=False,
        modifiers_config=[],
    )
    mohinga = MenuItem(
        name="Mohinga",
        price=3500.0,
        category_id=food.id,
        takeaway_price=3800.0,
        is_available=True,
        is_promoted=True,
        modifiers_config=[],
    )
    tea = MenuItem(
        name="Tea",
        price=1000.0,
        category_id=drinks.id,
        is_available=True,
        modifiers_config=[],
    )
    db_session.add_all([egg, mohinga, tea])
    db_session.flush()
    mohinga.modifiers_config = [
        {
            "group": "Add-ons",
            "is_required": False,
            "options": [
                {
                    "name": "Extra egg",
                    "price": 500.0,
                    "linked_menu_item_id": egg.id,
                }
            ],
        }
    ]
    gone = MenuItem(
        name="Deleted Soup",
        price=100.0,
        category_id=food.id,
        is_deleted=True,
        deleted_at=datetime.utcnow(),
        is_available=False,
        modifiers_config=[],
    )
    archived = Category(name=MENU_BACKUP_ARCHIVED_CATEGORY_NAME, printer_route="food")
    db_session.add_all([gone, archived])
    db_session.commit()
    for row in (food, drinks, egg, mohinga, tea, gone, archived):
        db_session.refresh(row)
    return {
        "food": food,
        "drinks": drinks,
        "egg": egg,
        "mohinga": mohinga,
        "tea": tea,
        "gone": gone,
        "archived": archived,
    }


def test_backup_export_shape_excludes_deleted_and_archive(
    client, db_session, auth_headers, wipe_menu
):
    seeded = _seed_menu(db_session)
    before_items = db_session.query(MenuItem).count()
    before_cats = db_session.query(Category).count()

    res = client.get(BACKUP_URL, headers=auth_headers("admin"))
    assert res.status_code == 200
    assert 'attachment; filename="menu-backup-' in res.headers.get("content-disposition", "")
    data = res.json()
    assert data["format"] == MENU_BACKUP_FORMAT
    assert data["version"] == MENU_BACKUP_VERSION
    assert {c["name"] for c in data["categories"]} == {"Food", "Drinks"}
    assert MENU_BACKUP_ARCHIVED_CATEGORY_NAME not in {c["name"] for c in data["categories"]}
    names = {i["name"] for i in data["items"]}
    assert names == {"Egg", "Mohinga", "Tea"}
    assert "Deleted Soup" not in names
    mohinga = next(i for i in data["items"] if i["name"] == "Mohinga")
    assert mohinga["is_promoted"] is True
    assert mohinga["takeaway_price"] == 3800.0
    link = mohinga["modifiers_config"][0]["options"][0]["linked_menu_item_id"]
    assert link == seeded["egg"].id

    assert db_session.query(MenuItem).count() == before_items
    assert db_session.query(Category).count() == before_cats


def test_backup_roles(client, db_session, auth_headers, wipe_menu):
    _seed_menu(db_session)
    assert client.get(BACKUP_URL, headers=auth_headers("waiter")).status_code == 403
    assert client.get(BACKUP_URL, headers=auth_headers("cashier")).status_code == 403
    assert client.get(BACKUP_URL).status_code == 401
    assert client.get(BACKUP_URL, headers=auth_headers("root")).status_code == 200


def test_restore_round_trip_remaps_links(client, db_session, auth_headers, wipe_menu):
    seeded = _seed_menu(db_session)
    backup = client.get(BACKUP_URL, headers=auth_headers("admin")).json()

    # Change live menu so restore must actually replace.
    seeded["tea"].price = 9999.0
    db_session.commit()

    res = client.post(RESTORE_URL, headers=auth_headers("admin"), json=backup)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["categories_created"] == 2
    assert body["items_created"] == 3
    assert body["items_retired"] >= 3

    live = (
        db_session.query(MenuItem)
        .filter(MenuItem.is_deleted.is_(False))
        .order_by(MenuItem.name)
        .all()
    )
    assert [i.name for i in live] == ["Egg", "Mohinga", "Tea"]
    by_name = {i.name: i for i in live}
    assert by_name["Tea"].price == 1000.0
    assert by_name["Mohinga"].is_promoted is True
    option = by_name["Mohinga"].modifiers_config[0]["options"][0]
    assert option["linked_menu_item_id"] == by_name["Egg"].id
    assert option["price"] == 500.0
    # Live egg is not the soft-deleted / retired row from before restore.
    assert by_name["Egg"].is_deleted is False
    assert (
        db_session.query(MenuItem)
        .filter(MenuItem.is_deleted.is_(False), MenuItem.name == "Egg")
        .count()
        == 1
    )


def test_restore_blocked_when_open_order(client, db_session, auth_headers, wipe_menu):
    seeded = _seed_menu(db_session)
    backup = client.get(BACKUP_URL, headers=auth_headers("admin")).json()

    zone = Zone(name="Z")
    db_session.add(zone)
    db_session.flush()
    table = Table(name="T1", zone_id=zone.id, status="occupied")
    db_session.add(table)
    db_session.flush()
    order = Order(
        table_id=table.id,
        table_number=1,
        status="dining",
        total_amount=3500.0,
        order_type="dine_in",
    )
    db_session.add(order)
    db_session.flush()
    db_session.add(
        OrderItem(
            order_id=order.id,
            menu_item_id=seeded["mohinga"].id,
            quantity=1,
            subtotal=3500.0,
            unit_price_at_sale=3500.0,
            item_status="pending",
            selected_modifiers=[],
        )
    )
    db_session.commit()

    res = client.post(RESTORE_URL, headers=auth_headers("admin"), json=backup)
    assert res.status_code == 400
    assert "open orders" in res.json()["detail"].lower()
    assert db_session.query(MenuItem).filter(MenuItem.is_deleted.is_(False), MenuItem.name == "Tea").one().price == 1000.0


def test_restore_keeps_paid_history(client, db_session, auth_headers, wipe_menu):
    seeded = _seed_menu(db_session)
    backup = client.get(BACKUP_URL, headers=auth_headers("admin")).json()

    order = Order(
        status="paid",
        total_amount=3500.0,
        order_type="takeaway",
        payment_method="cash",
        amount_tendered=3500.0,
        change_amount=0.0,
    )
    db_session.add(order)
    db_session.flush()
    line = OrderItem(
        order_id=order.id,
        menu_item_id=seeded["mohinga"].id,
        quantity=1,
        subtotal=3500.0,
        unit_price_at_sale=3500.0,
        menu_item_name_at_sale="Mohinga",
        item_status="served",
        selected_modifiers=[],
    )
    db_session.add(line)
    db_session.commit()
    line_id = line.id
    old_menu_id = seeded["mohinga"].id

    res = client.post(RESTORE_URL, headers=auth_headers("admin"), json=backup)
    assert res.status_code == 200, res.text

    db_session.refresh(line)
    db_session.refresh(order)
    assert line.id == line_id
    assert line.menu_item_id == old_menu_id
    assert line.unit_price_at_sale == 3500.0
    assert line.menu_item_name_at_sale == "Mohinga"
    assert order.total_amount == 3500.0
    # Historical FK target is retired, not hard-deleted.
    retired = db_session.query(MenuItem).filter(MenuItem.id == old_menu_id).one()
    assert retired.is_deleted is True


def test_restore_bad_payload(client, auth_headers, wipe_menu):
    assert client.post(
        RESTORE_URL, headers=auth_headers("admin"), json={"format": "nope", "version": 1}
    ).status_code == 422
    assert client.post(
        RESTORE_URL,
        headers=auth_headers("admin"),
        json={"format": MENU_BACKUP_FORMAT, "version": 99, "categories": [], "items": []},
    ).status_code == 422


def test_restore_empty_clears_live_menu(client, db_session, auth_headers, wipe_menu):
    _seed_menu(db_session)
    empty = {
        "format": MENU_BACKUP_FORMAT,
        "version": MENU_BACKUP_VERSION,
        "categories": [],
        "items": [],
    }
    res = client.post(RESTORE_URL, headers=auth_headers("admin"), json=empty)
    assert res.status_code == 200
    assert db_session.query(MenuItem).filter(MenuItem.is_deleted.is_(False)).count() == 0
    assert (
        db_session.query(Category)
        .filter(Category.name != MENU_BACKUP_ARCHIVED_CATEGORY_NAME)
        .count()
        == 0
    )


def test_restore_roles(client, db_session, auth_headers, wipe_menu):
    _seed_menu(db_session)
    backup = client.get(BACKUP_URL, headers=auth_headers("admin")).json()
    assert client.post(RESTORE_URL, headers=auth_headers("waiter"), json=backup).status_code == 403
    assert client.post(RESTORE_URL, headers=auth_headers("cashier"), json=backup).status_code == 403
    assert client.post(RESTORE_URL, json=backup).status_code == 401
