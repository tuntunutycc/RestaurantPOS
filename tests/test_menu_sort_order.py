"""Menu item sort_order list/create/update (specs/feature-menu-sort-order)."""

from __future__ import annotations

import pytest

from models import Category, MenuItem, Order, OrderItem, PrintJob


@pytest.fixture()
def wipe(db_session):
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


def _seed_category(db_session, name="SortCat"):
    cat = Category(name=name, printer_route="food")
    db_session.add(cat)
    db_session.commit()
    db_session.refresh(cat)
    return cat


def _seed_item(db_session, *, name, category_id, sort_order, price=1000.0):
    item = MenuItem(
        name=name,
        price=price,
        category_id=category_id,
        is_available=True,
        sort_order=sort_order,
        modifiers_config=[],
    )
    db_session.add(item)
    db_session.commit()
    db_session.refresh(item)
    return item


def test_list_menu_items_default_asc_by_sort_order(
    client, db_session, auth_headers, wipe, seed_users
):
    cat = _seed_category(db_session)
    _seed_item(db_session, name="C", category_id=cat.id, sort_order=30)
    _seed_item(db_session, name="A", category_id=cat.id, sort_order=10)
    _seed_item(db_session, name="B", category_id=cat.id, sort_order=20)

    res = client.get("/api/menu-items/", headers=auth_headers("waiter"))
    assert res.status_code == 200, res.text
    names = [row["name"] for row in res.json()]
    assert names == ["A", "B", "C"]
    assert [row["sort_order"] for row in res.json()] == [10, 20, 30]


def test_list_menu_items_sort_desc(client, db_session, auth_headers, wipe, seed_users):
    cat = _seed_category(db_session)
    _seed_item(db_session, name="A", category_id=cat.id, sort_order=10)
    _seed_item(db_session, name="B", category_id=cat.id, sort_order=20)

    res = client.get("/api/menu-items/?sort=desc", headers=auth_headers("cashier"))
    assert res.status_code == 200, res.text
    assert [row["name"] for row in res.json()] == ["B", "A"]


def test_create_assigns_max_plus_one(client, db_session, auth_headers, wipe, seed_users):
    cat = _seed_category(db_session)
    _seed_item(db_session, name="Existing", category_id=cat.id, sort_order=7)

    res = client.post(
        "/api/menu-items/",
        headers=auth_headers("admin"),
        json={
            "name": "Appended",
            "price": 500,
            "category_id": cat.id,
        },
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["sort_order"] == 8


def test_create_accepts_explicit_sort_order(
    client, db_session, auth_headers, wipe, seed_users
):
    cat = _seed_category(db_session)
    res = client.post(
        "/api/menu-items/",
        headers=auth_headers("admin"),
        json={
            "name": "Pinned",
            "price": 500,
            "category_id": cat.id,
            "sort_order": 1,
        },
    )
    assert res.status_code in (200, 201), res.text
    assert res.json()["sort_order"] == 1


def test_update_sort_order_changes_list_position(
    client, db_session, auth_headers, wipe, seed_users
):
    cat = _seed_category(db_session)
    a = _seed_item(db_session, name="A", category_id=cat.id, sort_order=10)
    b = _seed_item(db_session, name="B", category_id=cat.id, sort_order=20)

    upd = client.put(
        f"/api/menu-items/{b.id}",
        headers=auth_headers("admin"),
        json={"sort_order": 5},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["sort_order"] == 5

    listed = client.get("/api/menu-items/", headers=auth_headers("waiter"))
    assert listed.status_code == 200
    assert [row["name"] for row in listed.json()] == ["B", "A"]
    assert listed.json()[0]["id"] == b.id
    assert listed.json()[1]["id"] == a.id


def test_category_filter_preserves_relative_order(
    client, db_session, auth_headers, wipe, seed_users
):
    food = _seed_category(db_session, "Food")
    drinks = _seed_category(db_session, "Drinks")
    _seed_item(db_session, name="Rice", category_id=food.id, sort_order=40)
    _seed_item(db_session, name="Soup", category_id=food.id, sort_order=10)
    _seed_item(db_session, name="Tea", category_id=drinks.id, sort_order=5)
    _seed_item(db_session, name="Curry", category_id=food.id, sort_order=20)

    res = client.get(
        f"/api/menu-items/?category_id={food.id}",
        headers=auth_headers("waiter"),
    )
    assert res.status_code == 200, res.text
    assert [row["name"] for row in res.json()] == ["Soup", "Curry", "Rice"]


def test_waiter_list_includes_sort_order_contract(
    client, db_session, auth_headers, wipe, seed_users
):
    cat = _seed_category(db_session)
    _seed_item(db_session, name="Item", category_id=cat.id, sort_order=3)
    res = client.get("/api/menu-items/", headers=auth_headers("waiter"))
    assert res.status_code == 200
    row = res.json()[0]
    assert "sort_order" in row
    assert row["sort_order"] == 3


def test_create_reorder_sort_stress_no_5xx(
    client, db_session, auth_headers, wipe, seed_users
):
    """Add many items, reorder rapidly, Asc/Desc — no 5xx / order stays correct."""
    food = _seed_category(db_session, "FoodSmoke")
    drinks = _seed_category(db_session, "DrinkSmoke")
    admin = auth_headers("admin")
    waiter = auth_headers("waiter")
    created = []

    for i in range(20):
        cat_id = food.id if i % 2 == 0 else drinks.id
        res = client.post(
            "/api/menu-items/",
            headers=admin,
            json={"name": f"Stress {i:02d}", "price": 1000 + i, "category_id": cat_id},
        )
        assert res.status_code in (200, 201), res.text
        assert res.status_code < 500
        body = res.json()
        assert isinstance(body["sort_order"], int)
        created.append(body)

    # max+1 should be strictly increasing across creates
    sort_vals = [c["sort_order"] for c in created]
    assert sort_vals == sorted(sort_vals)
    assert sort_vals[-1] == sort_vals[0] + len(created) - 1

    # Rapid serial edits
    for n in range(40):
        target = created[n % len(created)]["id"]
        res = client.put(
            f"/api/menu-items/{target}",
            headers=admin,
            json={"sort_order": (n * 7) % 100},
        )
        assert res.status_code == 200, res.text
        assert res.status_code < 500

    # Explicit pin: last item → 0, first → 500
    first_id = created[0]["id"]
    last_id = created[-1]["id"]
    assert client.put(
        f"/api/menu-items/{last_id}", headers=admin, json={"sort_order": 0}
    ).status_code == 200
    assert client.put(
        f"/api/menu-items/{first_id}", headers=admin, json={"sort_order": 500}
    ).status_code == 200

    asc = client.get("/api/menu-items/?sort=asc", headers=waiter)
    assert asc.status_code == 200
    ids_asc = [r["id"] for r in asc.json()]
    assert ids_asc[0] == last_id
    assert ids_asc[-1] == first_id
    orders = [r["sort_order"] for r in asc.json()]
    assert orders == sorted(orders)

    desc = client.get("/api/menu-items/?sort=desc", headers=admin)
    assert desc.status_code == 200
    assert [r["id"] for r in desc.json()] == list(reversed(ids_asc))

    food_only = client.get(
        f"/api/menu-items/?category_id={food.id}&sort=asc", headers=waiter
    )
    assert food_only.status_code == 200
    food_rows = food_only.json()
    assert all(r["category_id"] == food.id for r in food_rows)
    assert [r["sort_order"] for r in food_rows] == sorted(
        r["sort_order"] for r in food_rows
    )

    # Bad inputs must not 500
    bad_sort = client.get("/api/menu-items/?sort=nope", headers=admin)
    assert bad_sort.status_code == 422
    neg = client.put(
        f"/api/menu-items/{first_id}", headers=admin, json={"sort_order": -5}
    )
    assert neg.status_code == 422

    # Soft-delete cleanup path still healthy
    for item in created:
        d = client.delete(f"/api/menu-items/{item['id']}", headers=admin)
        assert d.status_code < 500
        assert d.status_code in (200, 204), d.text
