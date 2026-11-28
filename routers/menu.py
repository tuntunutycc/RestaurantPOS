"""Menu API: categories and menu items."""

from datetime import datetime
import math
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from sqlalchemy import exists, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import get_current_user, require_roles
from database import get_db
from models import Category, MenuItem, Order, OrderItem, User
from rbac import ADMIN_PANEL_ROLES, MENU_AVAILABILITY_ROLES, MENU_STOCK_QTY_ROLES
from schemas import (
    CategoryCreate,
    CategoryResponse,
    CategoryUpdate,
    MenuItemAvailabilityUpdate,
    MenuItemCreate,
    MenuItemResponse,
    MenuItemStockQtyUpdate,
    MenuItemUpdate,
    MAX_MENU_MONEY,
)
from services.menu_links import (
    holders_linking_to,
    linked_holders_message,
    normalize_modifiers_for_save,
    sync_dependents_price,
)

router = APIRouter(prefix="/api")

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}

FINALIZED_ORDER_STATUSES = ("paid", "cancelled")
MENU_ITEM_DELETE_ACTIVE_ORDER_MSG = (
    "Cannot delete menu item. It is currently part of an active order."
)


def _menu_item_in_active_order(db: Session, menu_item_id: int) -> bool:
    """True if item appears on a non-finalized order line (excluding cancelled lines)."""
    row = (
        db.query(OrderItem.id)
        .join(Order, OrderItem.order_id == Order.id)
        .filter(
            OrderItem.menu_item_id == menu_item_id,
            Order.status.notin_(FINALIZED_ORDER_STATUSES),
            OrderItem.item_status != "cancelled",
        )
        .first()
    )
    return row is not None


def _require_category(db: Session, category_id: int) -> None:
    """A menu item must belong to a real category (a missing one hides the item)."""
    if db.query(Category.id).filter(Category.id == category_id).first() is None:
        raise HTTPException(status_code=404, detail=f"Category id {category_id} not found")


def _next_sort_order(db: Session) -> int:
    """Assign new items to the end of the global serial list."""
    current_max = db.query(func.max(MenuItem.sort_order)).scalar()
    return int(current_max or 0) + 1


@router.post("/categories/", response_model=CategoryResponse)
def create_category(
    category: CategoryCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Create a new category. Admin only."""
    db_category = Category(name=category.name, printer_route=category.printer_route)
    db.add(db_category)
    db.commit()
    db.refresh(db_category)
    return db_category


@router.put("/categories/{category_id}", response_model=CategoryResponse)
def update_category(
    category_id: int,
    body: CategoryUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Update category name and/or kitchen printer route. Admin only."""
    db_category = db.query(Category).filter(Category.id == category_id).first()
    if not db_category:
        raise HTTPException(status_code=404, detail=f"Category id {category_id} not found")

    updates = body.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided to update")

    if "name" in updates:
        name = (updates["name"] or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Category name must be non-empty")
        db_category.name = name

    if "printer_route" in updates:
        db_category.printer_route = updates["printer_route"]

    db.commit()
    db.refresh(db_category)
    return db_category


ARCHIVED_CATEGORY_NAME = "__system_archived__"
_CATEGORY_DELETE_BLOCKED_MSG = (
    "Cannot delete category. Please delete all menu items under this category first."
)


def _get_or_create_archived_category(db: Session) -> Category:
    """Hidden bucket for soft-deleted menu items that still have order history."""
    cat = db.query(Category).filter(Category.name == ARCHIVED_CATEGORY_NAME).first()
    if not cat:
        cat = Category(name=ARCHIVED_CATEGORY_NAME, printer_route="food")
        db.add(cat)
        db.flush()
    return cat


@router.delete("/categories/{category_id}")
def delete_category(
    category_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Delete a category when it has no active menu items. Admin only."""
    db_category = db.query(Category).filter(Category.id == category_id).first()
    if not db_category:
        raise HTTPException(status_code=404, detail=f"Category id {category_id} not found")

    active_item_count = (
        db.query(MenuItem)
        .filter(MenuItem.category_id == category_id, MenuItem.is_deleted.is_(False))
        .count()
    )
    if active_item_count > 0:
        raise HTTPException(status_code=400, detail=_CATEGORY_DELETE_BLOCKED_MSG)

    archived_category = _get_or_create_archived_category(db)

    # Remove soft-deleted items with no order lines (safe to hard-delete).
    soft_deleted_ids = [
        row[0]
        for row in db.query(MenuItem.id)
        .filter(
            MenuItem.category_id == category_id,
            MenuItem.is_deleted.is_(True),
            ~exists().where(OrderItem.menu_item_id == MenuItem.id),
        )
        .all()
    ]
    if soft_deleted_ids:
        db.query(MenuItem).filter(MenuItem.id.in_(soft_deleted_ids)).delete(
            synchronize_session=False
        )

    # Keep soft-deleted items that have order history; move them off this category.
    db.query(MenuItem).filter(
        MenuItem.category_id == category_id,
        MenuItem.is_deleted.is_(True),
    ).update(
        {MenuItem.category_id: archived_category.id},
        synchronize_session=False,
    )

    try:
        db.delete(db_category)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail=_CATEGORY_DELETE_BLOCKED_MSG) from None

    return {"deleted": True, "category_id": category_id}


@router.get("/categories/", response_model=list[CategoryResponse])
def list_categories(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieve all categories. Requires authentication."""
    return (
        db.query(Category)
        .filter(Category.name != ARCHIVED_CATEGORY_NAME)
        .all()
    )


@router.post("/menu-items/", response_model=MenuItemResponse)
async def create_menu_item(
    request: Request,
    item: MenuItemCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Create a new menu item (JSON). Admin only. Broadcasts menu_item_added via WebSocket."""
    _require_category(db, item.category_id)
    # Linked add-ons (specs/feature-linked-addons): validate links, server sets the stored price.
    modifiers_config = normalize_modifiers_for_save(db, item.modifiers_config, holder_id=None)
    sort_order = (
        int(item.sort_order)
        if item.sort_order is not None
        else _next_sort_order(db)
    )
    db_item = MenuItem(
        name=item.name,
        price=item.price,
        discount_price=item.discount_price,
        discount_type=item.discount_type,
        discount_value=item.discount_value,
        takeaway_price=item.takeaway_price,
        tax_type=item.tax_type,
        tax_value=item.tax_value,
        category_id=item.category_id,
        description=item.description,
        image_url=item.image_url,
        is_available=item.is_available,
        is_promoted=item.is_promoted,
        track_stock=bool(item.track_stock),
        stock_qty=int(item.stock_qty or 0),
        sort_order=sort_order,
        modifiers_config=modifiers_config,
    )
    db.add(db_item)
    db.commit()
    db.refresh(db_item)
    item_response = MenuItemResponse.model_validate(db_item)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast("menu_item_added", item_response.model_dump(mode="json"))
    return item_response


@router.post("/menu-items/upload", response_model=MenuItemResponse)
async def create_menu_item_upload(
    request: Request,
    name: str = Form(...),
    price: float = Form(...),
    category_id: int = Form(...),
    description: str | None = Form(None),
    image: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """
    Create a menu item from form data (name, price, description, category_id, image file).
    Saves image to static/images/menu/ and stores relative URL in DB. Broadcasts menu_item_added via WebSocket.
    """
    name = name.strip()
    if not name or len(name) > 255:
        raise HTTPException(status_code=422, detail="name must be 1-255 characters")
    if not math.isfinite(price) or price < 0 or price > MAX_MENU_MONEY:
        raise HTTPException(
            status_code=422,
            detail=f"price must be a number from 0 to {MAX_MENU_MONEY:,.0f}",
        )
    _require_category(db, category_id)
    image_url: str | None = None
    if image and image.filename:
        suffix = Path(image.filename).suffix.lower()
        if suffix not in ALLOWED_IMAGE_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail="Image must be jpg, jpeg, png, gif, or webp",
            )
        menu_images_dir = Path(__file__).resolve().parent.parent / "static" / "images" / "menu"
        menu_images_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{uuid.uuid4().hex}{suffix}"
        path = menu_images_dir / fname
        content = await image.read()
        path.write_bytes(content)
        image_url = f"/images/menu/{fname}"

    db_item = MenuItem(
        name=name,
        price=price,
        category_id=category_id,
        description=description.strip() if description else None,
        image_url=image_url,
        is_available=True,
        sort_order=_next_sort_order(db),
        modifiers_config=[],
    )
    db.add(db_item)
    db.commit()
    db.refresh(db_item)
    item_response = MenuItemResponse.model_validate(db_item)

    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast("menu_item_added", item_response.model_dump(mode="json"))

    return item_response


@router.get("/menu-items/", response_model=list[MenuItemResponse])
def list_menu_items(
    category_id: int | None = Query(None, description="Filter by category ID"),
    sort: str = Query("asc", pattern="^(asc|desc)$", description="Sort by sort_order"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retrieve menu items ordered by sort_order (then id). Requires authentication."""
    q = db.query(MenuItem)
    q = q.filter(MenuItem.is_deleted.is_(False))
    if category_id is not None:
        q = q.filter(MenuItem.category_id == category_id)
    if sort == "desc":
        q = q.order_by(MenuItem.sort_order.desc(), MenuItem.id.desc())
    else:
        q = q.order_by(MenuItem.sort_order.asc(), MenuItem.id.asc())
    return q.all()


@router.put("/menu-items/{item_id}", response_model=MenuItemResponse)
async def update_menu_item(
    request: Request,
    item_id: int,
    item_update: MenuItemUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """
    Update an existing menu item. Admin only.
    Supports partial updates for name, price, description, category_id, image_url,
    is_available, and modifiers_config.
    """
    db_item = (
        db.query(MenuItem)
        .filter(MenuItem.id == item_id, MenuItem.is_deleted.is_(False))
        .first()
    )
    if not db_item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    update_data = item_update.model_dump(exclude_unset=True)
    if "modifiers_config" in update_data and update_data["modifiers_config"] is not None:
        # Validate the model objects (not the dumped dicts): links, stored fallback price.
        update_data["modifiers_config"] = normalize_modifiers_for_save(
            db, item_update.modifiers_config, holder_id=item_id
        )

    if "category_id" in update_data:
        _require_category(db, update_data["category_id"])

    # A percentage may not pass 100, judged on the values the item will have after
    # this update (a partial update can change only the value or only the type).
    def _final(field: str):
        return update_data[field] if field in update_data else getattr(db_item, field)

    for kind, value in (("discount", "discount_value"), ("tax", "tax_value")):
        if _final(f"{kind}_type") == "percentage" and float(_final(value) or 0.0) > 100:
            raise HTTPException(
                status_code=422,
                detail=f"{value} cannot be more than 100 for a percentage {kind}",
            )

    old_price = float(db_item.price)
    for field, value in update_data.items():
        setattr(db_item, field, value)

    # Add-ons that follow this item's price get the new price in the same transaction.
    changed_holders = []
    if "price" in update_data and float(db_item.price) != old_price:
        changed_holders = sync_dependents_price(db, db_item)

    db.commit()
    db.refresh(db_item)
    item_response = MenuItemResponse.model_validate(db_item)
    holder_responses = []
    for holder in changed_holders:
        db.refresh(holder)
        holder_responses.append(MenuItemResponse.model_validate(holder))

    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast("menu_item_updated", item_response.model_dump(mode="json"))
        for holder_response in holder_responses:
            await manager.broadcast("menu_item_updated", holder_response.model_dump(mode="json"))
    return item_response


@router.put("/menu-items/{item_id}/toggle-promoted", response_model=MenuItemResponse)
async def toggle_menu_item_promoted(
    request: Request,
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Toggle a menu item's promoted flag. Admin panel only."""
    db_item = (
        db.query(MenuItem)
        .filter(MenuItem.id == item_id, MenuItem.is_deleted.is_(False))
        .first()
    )
    if not db_item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    db_item.is_promoted = not bool(getattr(db_item, "is_promoted", False))
    db.commit()
    db.refresh(db_item)

    item_response = MenuItemResponse.model_validate(db_item)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast(
            "menu_item_updated",
            item_response.model_dump(mode="json"),
        )
    return item_response


@router.put("/menu-items/{item_id}/toggle-availability", response_model=MenuItemResponse)
async def toggle_menu_item_availability(
    request: Request,
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Toggle a menu item's availability. Admin only (legacy; prefer PATCH …/availability)."""
    db_item = (
        db.query(MenuItem)
        .filter(MenuItem.id == item_id, MenuItem.is_deleted.is_(False))
        .first()
    )
    if not db_item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    db_item.is_available = not bool(getattr(db_item, "is_available", True))
    db.commit()
    db.refresh(db_item)

    item_response = MenuItemResponse.model_validate(db_item)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast(
            "menu_item_availability_toggled",
            item_response.model_dump(mode="json"),
        )
    return item_response


@router.patch("/menu-items/{item_id}/availability", response_model=MenuItemResponse)
async def set_menu_item_availability(
    request: Request,
    item_id: int,
    body: MenuItemAvailabilityUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(MENU_AVAILABILITY_ROLES)),
):
    """Set menu item availability (sold out / in stock). Admin and cashier."""
    db_item = (
        db.query(MenuItem)
        .filter(MenuItem.id == item_id, MenuItem.is_deleted.is_(False))
        .first()
    )
    if not db_item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    db_item.is_available = body.is_available
    db.commit()
    db.refresh(db_item)

    item_response = MenuItemResponse.model_validate(db_item)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast(
            "menu_item_availability_toggled",
            item_response.model_dump(mode="json"),
        )
    return item_response


@router.patch("/menu-items/{item_id}/stock", response_model=MenuItemResponse)
async def set_menu_item_stock_qty(
    request: Request,
    item_id: int,
    body: MenuItemStockQtyUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(MENU_STOCK_QTY_ROLES)),
):
    """Set remaining stock_qty. Admin and cashier. track_stock stays admin-only on create/update."""
    db_item = (
        db.query(MenuItem)
        .filter(MenuItem.id == item_id, MenuItem.is_deleted.is_(False))
        .first()
    )
    if not db_item:
        raise HTTPException(status_code=404, detail="Menu item not found")
    if not bool(getattr(db_item, "track_stock", False)):
        raise HTTPException(
            status_code=400,
            detail="Stock tracking is not enabled for this item. Ask an admin to turn it on.",
        )

    db_item.stock_qty = int(body.stock_qty)
    flipped_unavailable = False
    # Match checkout: qty 0 ⇒ sold out. Restock does not auto-enable.
    if db_item.stock_qty <= 0:
        db_item.stock_qty = 0
        if bool(getattr(db_item, "is_available", True)):
            db_item.is_available = False
            flipped_unavailable = True

    db.commit()
    db.refresh(db_item)

    item_response = MenuItemResponse.model_validate(db_item)
    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast("menu_item_updated", item_response.model_dump(mode="json"))
        if flipped_unavailable:
            await manager.broadcast(
                "menu_item_availability_toggled",
                item_response.model_dump(mode="json"),
            )
    return item_response


@router.delete("/menu-items/{item_id}")
async def delete_menu_item(
    request: Request,
    item_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(ADMIN_PANEL_ROLES)),
):
    """Soft-delete a menu item. Historical order rows remain intact."""
    db_item = (
        db.query(MenuItem)
        .filter(MenuItem.id == item_id, MenuItem.is_deleted.is_(False))
        .first()
    )
    if not db_item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    if _menu_item_in_active_order(db, item_id):
        raise HTTPException(status_code=400, detail=MENU_ITEM_DELETE_ACTIVE_ORDER_MSG)

    # Add-ons of other items follow this item's price: keep it while they are linked.
    holders = holders_linking_to(db, item_id)
    if holders:
        raise HTTPException(status_code=400, detail=linked_holders_message(db_item, holders))

    db_item.is_deleted = True
    db_item.deleted_at = datetime.utcnow()
    db_item.is_available = False
    db.commit()

    manager = getattr(request.app.state, "ws_manager", None)
    if manager:
        await manager.broadcast(
            "menu_item_deleted",
            {"id": item_id},
        )
    return {"deleted": True, "item_id": item_id}
