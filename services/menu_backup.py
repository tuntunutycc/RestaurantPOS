"""Build and replace-restore a versioned menu backup JSON.

Spec: specs/feature-menu-backup
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import exists
from sqlalchemy.orm import Session

from models import Category, MenuItem, Order, OrderItem
from schemas import (
    MENU_BACKUP_ARCHIVED_CATEGORY_NAME,
    MENU_BACKUP_FORMAT,
    MENU_BACKUP_VERSION,
    MenuBackupCategory,
    MenuBackupItem,
    MenuBackupPayload,
    MenuRestoreResponse,
)
from services.menu_links import LINK_KEY, dump_modifiers_config, normalize_modifiers_for_save

FINALIZED_ORDER_STATUSES = ("paid", "cancelled")
OPEN_ORDERS_BLOCK_MSG = (
    "Cannot restore menu while there are open orders. Pay or cancel them first."
)


def _archived_category(db: Session) -> Category:
    cat = (
        db.query(Category)
        .filter(Category.name == MENU_BACKUP_ARCHIVED_CATEGORY_NAME)
        .first()
    )
    if not cat:
        cat = Category(name=MENU_BACKUP_ARCHIVED_CATEGORY_NAME, printer_route="food")
        db.add(cat)
        db.flush()
    return cat


def build_menu_backup(db: Session) -> MenuBackupPayload:
    """Read-only snapshot of the live menu (no soft-deleted rows, no archive category)."""
    categories = (
        db.query(Category)
        .filter(Category.name != MENU_BACKUP_ARCHIVED_CATEGORY_NAME)
        .order_by(Category.id)
        .all()
    )
    items = (
        db.query(MenuItem)
        .filter(MenuItem.is_deleted.is_(False))
        .order_by(MenuItem.id)
        .all()
    )
    return MenuBackupPayload(
        format=MENU_BACKUP_FORMAT,
        version=MENU_BACKUP_VERSION,
        exported_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        categories=[
            MenuBackupCategory(
                id=c.id, name=c.name, printer_route=getattr(c, "printer_route", None)
            )
            for c in categories
        ],
        items=[
            MenuBackupItem(
                id=item.id,
                name=item.name,
                price=float(item.price),
                discount_price=item.discount_price,
                discount_type=item.discount_type or "none",
                discount_value=float(item.discount_value or 0.0),
                takeaway_price=item.takeaway_price,
                tax_type=item.tax_type or "none",
                tax_value=float(item.tax_value or 0.0),
                category_id=item.category_id,
                description=item.description,
                image_url=item.image_url,
                is_available=bool(item.is_available),
                is_promoted=bool(getattr(item, "is_promoted", False)),
                modifiers_config=item.modifiers_config or [],
            )
            for item in items
        ],
    )


def _remap_modifiers(groups, item_id_map: dict[int, int]) -> list:
    """Copy modifiers_config and rewrite linked_menu_item_id via the backup→new id map."""
    remapped = dump_modifiers_config(groups)
    for group in remapped:
        for option in group.get("options") or []:
            old = option.get(LINK_KEY)
            if old is None:
                continue
            new_id = item_id_map.get(int(old))
            if new_id is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"linked_menu_item_id {old} could not be remapped",
                )
            option[LINK_KEY] = new_id
    return remapped


def _retire_live_menu(db: Session) -> int:
    """Soft-delete every active item, then drop empty non-archive categories.

    Soft-deleted rows that still have order history move onto the archive category.
    Soft-deleted rows with no order lines are hard-deleted. Returns how many active
    items were retired.
    """
    now = datetime.utcnow()
    active = (
        db.query(MenuItem)
        .filter(MenuItem.is_deleted.is_(False))
        .order_by(MenuItem.id)
        .all()
    )
    for item in active:
        item.is_deleted = True
        item.deleted_at = now
        item.is_available = False
    db.flush()

    archived = _archived_category(db)
    categories = (
        db.query(Category)
        .filter(Category.name != MENU_BACKUP_ARCHIVED_CATEGORY_NAME)
        .order_by(Category.id)
        .all()
    )
    for cat in categories:
        soft_no_history = [
            row[0]
            for row in db.query(MenuItem.id)
            .filter(
                MenuItem.category_id == cat.id,
                MenuItem.is_deleted.is_(True),
                ~exists().where(OrderItem.menu_item_id == MenuItem.id),
            )
            .all()
        ]
        if soft_no_history:
            db.query(MenuItem).filter(MenuItem.id.in_(soft_no_history)).delete(
                synchronize_session=False
            )
        db.query(MenuItem).filter(
            MenuItem.category_id == cat.id,
            MenuItem.is_deleted.is_(True),
        ).update(
            {MenuItem.category_id: archived.id},
            synchronize_session=False,
        )
        db.delete(cat)
    db.flush()
    return len(active)


def restore_menu_replace(db: Session, payload: MenuBackupPayload) -> MenuRestoreResponse:
    """Replace the live menu with ``payload``. One transaction; raises on open orders."""
    open_order = (
        db.query(Order.id)
        .filter(Order.status.notin_(FINALIZED_ORDER_STATUSES))
        .first()
    )
    if open_order is not None:
        raise HTTPException(status_code=400, detail=OPEN_ORDERS_BLOCK_MSG)

    try:
        items_retired = _retire_live_menu(db)
        # Hard-deletes free primary keys; drop MenuItem/Category identity-map entries
        # so SQLite reuse of those ids does not collide with retired instances.
        for obj in list(db.identity_map.values()):
            if isinstance(obj, (MenuItem, Category)):
                db.expunge(obj)

        cat_map: dict[int, int] = {}
        for cat in payload.categories:
            row = Category(name=cat.name, printer_route=cat.printer_route)
            db.add(row)
            db.flush()
            cat_map[cat.id] = row.id

        item_map: dict[int, int] = {}
        created_rows: list[tuple[MenuBackupItem, MenuItem]] = []
        for item in payload.items:
            row = MenuItem(
                name=item.name,
                price=float(item.price),
                discount_price=item.discount_price,
                discount_type=item.discount_type,
                discount_value=float(item.discount_value),
                takeaway_price=item.takeaway_price,
                tax_type=item.tax_type,
                tax_value=float(item.tax_value),
                category_id=cat_map[item.category_id],
                description=item.description,
                image_url=item.image_url,
                is_available=bool(item.is_available),
                is_promoted=bool(item.is_promoted),
                is_deleted=False,
                modifiers_config=[],
            )
            db.add(row)
            db.flush()
            item_map[item.id] = row.id
            created_rows.append((item, row))

        for src, row in created_rows:
            remapped = _remap_modifiers(src.modifiers_config, item_map)
            row.modifiers_config = normalize_modifiers_for_save(
                db, remapped, holder_id=row.id
            )

        db.commit()
    except Exception:
        db.rollback()
        raise

    return MenuRestoreResponse(
        categories_created=len(payload.categories),
        items_created=len(payload.items),
        items_retired=items_retired,
    )
