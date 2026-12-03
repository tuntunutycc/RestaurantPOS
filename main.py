"""FastAPI application for the Restaurant POS system."""

import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, UploadFile, WebSocket
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from auth import hash_password, require_roles
from database import SessionLocal, engine
from models import Base, Order, Table, User, Zone
from rbac import ROLE_ROOT
from routers import (
    analytics,
    auth,
    kitchen_printers,
    menu,
    menu_backup,
    orders,
    predefined_instructions,
    printers,
    receipt_settings,
    reports,
    root_users,
    setup,
    tables,
    users,
)
from websocket_manager import ConnectionManager


def _backfill_order_item_snapshots(bind=None) -> dict:
    """Fill empty sale-time name snapshots of legacy order lines (specs/feature-snapshot-first-names).

    Only ``NULL`` / blank ``menu_item_name_at_sale`` and ``category_name_at_sale`` are
    filled, from the live menu item / category; real snapshots are never overwritten and
    ``unit_price_at_sale`` is left alone (the price of an old sale is unknown). The system
    archive category is not used as a name. Safe to run on every start. A failure is
    logged and never stops the server.
    """
    import logging

    from sqlalchemy import text

    from routers.menu import ARCHIVED_CATEGORY_NAME

    counts = {"item_names": 0, "category_names": 0}
    try:
        with (bind or engine).begin() as conn:
            counts["item_names"] = conn.execute(
                text(
                    "UPDATE order_items SET menu_item_name_at_sale = ("
                    "SELECT m.name FROM menu_items m WHERE m.id = order_items.menu_item_id) "
                    "WHERE (menu_item_name_at_sale IS NULL OR TRIM(menu_item_name_at_sale) = '') "
                    "AND EXISTS (SELECT 1 FROM menu_items m WHERE m.id = order_items.menu_item_id "
                    "AND TRIM(COALESCE(m.name, '')) <> '')"
                )
            ).rowcount or 0
            counts["category_names"] = conn.execute(
                text(
                    "UPDATE order_items SET category_name_at_sale = ("
                    "SELECT c.name FROM menu_items m JOIN categories c ON c.id = m.category_id "
                    "WHERE m.id = order_items.menu_item_id) "
                    "WHERE (category_name_at_sale IS NULL OR TRIM(category_name_at_sale) = '') "
                    "AND EXISTS (SELECT 1 FROM menu_items m JOIN categories c ON c.id = m.category_id "
                    "WHERE m.id = order_items.menu_item_id "
                    "AND TRIM(COALESCE(c.name, '')) <> '' AND c.name <> :archived)"
                ),
                {"archived": ARCHIVED_CATEGORY_NAME},
            ).rowcount or 0
    except Exception:
        logging.getLogger(__name__).exception("order_items snapshot backfill skipped")
        return {"item_names": 0, "category_names": 0}
    return counts


def _ensure_order_items_cancelled_status_constraint():
    """SQLite safety migration for legacy DBs missing cancelled status in check constraint."""
    try:
        from sqlalchemy import text

        with engine.begin() as conn:
            create_sql = conn.execute(
                text("SELECT sql FROM sqlite_master WHERE type='table' AND name='order_items'")
            ).scalar()
            if not create_sql:
                return

            normalized_sql = str(create_sql).lower()
            if (
                "ck_order_items_status_valid" in normalized_sql
                and "'cancelled'" in normalized_sql
            ):
                return

            cols = {
                row["name"]
                for row in conn.execute(text("PRAGMA table_info(order_items)")).mappings()
            }

            def src(column: str, fallback_sql: str) -> str:
                return column if column in cols else fallback_sql

            conn.execute(text("PRAGMA foreign_keys=OFF"))
            conn.execute(
                text(
                    """
                    CREATE TABLE order_items_new (
                        id INTEGER NOT NULL PRIMARY KEY,
                        order_id INTEGER NOT NULL,
                        menu_item_id INTEGER NOT NULL,
                        quantity INTEGER NOT NULL,
                        subtotal FLOAT NOT NULL,
                        batch_number INTEGER NOT NULL DEFAULT 1,
                        batch_status VARCHAR(32) NOT NULL DEFAULT 'pending',
                        status VARCHAR(32) NOT NULL DEFAULT 'pending',
                        selected_modifiers JSON NOT NULL DEFAULT '[]',
                        note VARCHAR(1024),
                        special_instructions VARCHAR(1024),
                        created_by_id INTEGER,
                        CONSTRAINT ck_order_items_quantity_positive CHECK (quantity > 0),
                        CONSTRAINT ck_order_items_subtotal_nonnegative CHECK (subtotal >= 0),
                        CONSTRAINT ck_order_items_status_valid CHECK (
                            status IN ('pending','cooking','served','cancelled')
                        ),
                        FOREIGN KEY(order_id) REFERENCES orders (id),
                        FOREIGN KEY(menu_item_id) REFERENCES menu_items (id),
                        FOREIGN KEY(created_by_id) REFERENCES users (id)
                    )
                    """
                )
            )

            conn.execute(
                text(
                    f"""
                    INSERT INTO order_items_new (
                        id, order_id, menu_item_id, quantity, subtotal,
                        batch_number, batch_status, status, selected_modifiers,
                        note, special_instructions, created_by_id
                    )
                    SELECT
                        id,
                        order_id,
                        menu_item_id,
                        quantity,
                        subtotal,
                        {src("batch_number", "1")},
                        {src("batch_status", "'pending'")},
                        LOWER(TRIM({src("status", "'pending'")})),
                        {src("selected_modifiers", "'[]'")},
                        {src("note", "NULL")},
                        {src("special_instructions", "NULL")},
                        {src("created_by_id", "NULL")}
                    FROM order_items
                    """
                )
            )

            conn.execute(text("DROP TABLE order_items"))
            conn.execute(text("ALTER TABLE order_items_new RENAME TO order_items"))
            conn.execute(text("CREATE INDEX ix_order_items_id ON order_items (id)"))
            conn.execute(
                text("CREATE INDEX ix_order_items_order_status ON order_items (order_id, status)")
            )
            conn.execute(text("CREATE INDEX ix_order_items_batch_number ON order_items (batch_number)"))
            conn.execute(
                text("CREATE INDEX ix_order_items_order_batch ON order_items (order_id, batch_number)")
            )
            conn.execute(text("CREATE INDEX ix_order_items_menu_item_id ON order_items (menu_item_id)"))
            conn.execute(text("CREATE INDEX ix_order_items_created_by_id ON order_items (created_by_id)"))
            conn.execute(text("CREATE INDEX ix_order_items_order_id ON order_items (order_id)"))
            conn.execute(text("CREATE INDEX ix_order_items_status ON order_items (status)"))
            conn.execute(text("PRAGMA foreign_keys=ON"))
    except Exception:
        # Keep startup resilient in local/dev mode.
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create database tables on startup."""
    Base.metadata.create_all(bind=engine)
    app.state.ws_manager = ConnectionManager()
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN checked_out_by_id INTEGER"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN image_url VARCHAR(512)"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN description VARCHAR(1024)"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN is_available BOOLEAN NOT NULL DEFAULT TRUE"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN is_promoted BOOLEAN NOT NULL DEFAULT 0"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN is_deleted BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN deleted_at DATETIME"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN modifiers_config JSON NOT NULL DEFAULT '[]'"
                )
            )
    except Exception:
        pass
    # Backfill NULL leftovers so list/create responses never fail validation.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE menu_items SET modifiers_config = '[]' "
                    "WHERE modifiers_config IS NULL"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN menu_item_name_at_sale VARCHAR(255)"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN unit_price_at_sale FLOAT"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN category_name_at_sale VARCHAR(255)"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN is_takeaway BOOLEAN NOT NULL DEFAULT 0"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN discount_price FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE menu_items ADD COLUMN takeaway_price FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN track_stock BOOLEAN NOT NULL DEFAULT 0"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN stock_qty INTEGER NOT NULL DEFAULT 0"
                )
            )
    except Exception:
        pass
    # Display serial for Admin/Waiter lists (specs/feature-menu-sort-order).
    # Backfill only when the column is first added so intentional 0s are not rewritten.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0"
                )
            )
            conn.execute(
                text("UPDATE menu_items SET sort_order = id WHERE sort_order = 0")
            )
    except Exception:
        pass
    # Cancel audit on order lines (existing menus/orders untouched; NULL until a cancel).
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE order_items ADD COLUMN cancelled_by_id INTEGER")
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE order_items ADD COLUMN cancelled_at DATETIME")
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN tax_type VARCHAR(32) NOT NULL DEFAULT 'none'"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN tax_value FLOAT NOT NULL DEFAULT 0.0"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE order_items ADD COLUMN unit_tax_at_sale FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN discount_type VARCHAR(32) NOT NULL DEFAULT 'none'"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE menu_items "
                    "ADD COLUMN discount_value FLOAT NOT NULL DEFAULT 0.0"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE order_items ADD COLUMN unit_discount_at_sale FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE categories ADD COLUMN printer_route VARCHAR(32)"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE kitchen_printer_settings "
                    "ADD COLUMN render_mode VARCHAR(32) NOT NULL DEFAULT 'text'"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE kitchen_printer_settings "
                    "ADD COLUMN paper_width_px INTEGER NOT NULL DEFAULT 576"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kitchen_printer_settings "
                    "SET render_mode = 'text' "
                    "WHERE render_mode IS NULL OR trim(render_mode) = ''"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kitchen_printer_settings "
                    "SET paper_width_px = 576 "
                    "WHERE paper_width_px IS NULL OR paper_width_px NOT IN (384, 576)"
                )
            )
    except Exception:
        pass
    # Add batch_number to existing order_items if missing (SQLite dev migration).
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN batch_number INTEGER NOT NULL DEFAULT 1"
                )
            )
    except Exception:
        # Column may already exist; ignore migration errors.
        pass
    # Legacy compatibility: some databases still require batch_status on insert.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN batch_status VARCHAR(32) NOT NULL DEFAULT 'pending'"
                )
            )
    except Exception:
        pass
    # Add created_by_id to order_items (who created this batch/ticket)
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN created_by_id INTEGER"
                )
            )
    except Exception:
        # Column may already exist; ignore migration errors.
        pass
    # Add item-level status to order_items.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN status VARCHAR(32) NOT NULL DEFAULT 'pending'"
                )
            )
    except Exception:
        pass
    # Add selected modifiers (JSON) and special instructions to order_items.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN selected_modifiers JSON NOT NULL DEFAULT '[]'"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN special_instructions VARCHAR(1024)"
                )
            )
    except Exception:
        pass
    # Add note column for per-item special instructions.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE order_items "
                    "ADD COLUMN note VARCHAR(1024)"
                )
            )
    except Exception:
        pass
    # Backfill note from legacy special_instructions when available.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE order_items "
                    "SET note = special_instructions "
                    "WHERE note IS NULL AND special_instructions IS NOT NULL"
                )
            )
    except Exception:
        pass
    _ensure_order_items_cancelled_status_constraint()
    _backfill_order_item_snapshots()
    # Add payment fields to orders for cashier checkout.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN payment_method VARCHAR(32)"))
    except Exception:
        pass
    # Add normalized table relation to orders.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN table_id INTEGER"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN cash_amount FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN mobile_money_amount FLOAT"))
    except Exception:
        pass
    # KPay / MMQR parts of a payment (specs/feature-payment-kpay-mmqr).
    for column in ("kpay_amount", "mmqr_amount"):
        try:
            from sqlalchemy import text
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE orders ADD COLUMN {column} FLOAT"))
        except Exception:
            pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN amount_tendered FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN change_amount FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN tax_amount FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN discount_type VARCHAR(32)"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN discount_value FLOAT"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE orders "
                    "ADD COLUMN order_type VARCHAR(32) NOT NULL DEFAULT 'dine_in'"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN customer_name VARCHAR(255)"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN cashier_name VARCHAR(128)"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE printers ADD COLUMN windows_printer_name VARCHAR(256)")
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE kitchen_printer_settings "
                    "ADD COLUMN default_printers_seeded BOOLEAN NOT NULL DEFAULT 0"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE kitchen_printer_settings "
                    "ADD COLUMN kitchen_slip_mode VARCHAR(16) NOT NULL DEFAULT 'per_item'"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE kitchen_printer_settings "
                    "ADD COLUMN kitchen_slip_copies INTEGER NOT NULL DEFAULT 1"
                )
            )
    except Exception:
        pass
    # Existing DBs that already have printers: mark seed done so wipe stays wiped.
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE kitchen_printer_settings SET default_printers_seeded = 1 "
                    "WHERE id = 1 AND default_printers_seeded = 0 "
                    "AND (SELECT COUNT(*) FROM printers) > 0"
                )
            )
    except Exception:
        pass
    # Legacy: one active order per table. Dine-in now allows many unpaid Order IDs
    # on the same table (specs/feature-order-id-bills) — drop these early.
    try:
        from services.schema_repair import drop_legacy_one_active_order_indexes

        drop_legacy_one_active_order_indexes(engine)
    except Exception:
        pass
    # Add pin_code to users table (4-char, unique, nullable)
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE users ADD COLUMN pin_code VARCHAR(4)"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE users "
                    "ADD COLUMN is_deleted BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE users ADD COLUMN deleted_at DATETIME"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE users "
                    "ADD COLUMN can_cancel_orders BOOLEAN NOT NULL DEFAULT 1"
                )
            )
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("CREATE UNIQUE INDEX ix_users_pin_code ON users(pin_code)"))
    except Exception:
        pass
    try:
        from sqlalchemy import text
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN created_by_id INTEGER"))
    except Exception:
        pass
    # Daily voucher number (specs/feature-voucher-number).
    for column, ddl in (
        ("voucher_date", "VARCHAR(8)"),
        ("voucher_seq", "INTEGER"),
        ("paid_at", "DATETIME"),
    ):
        try:
            from sqlalchemy import text
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE orders ADD COLUMN {column} {ddl}"))
        except Exception:
            pass
    # After voucher columns exist: drop unique voucher index, ensure non-unique ix_.
    try:
        from services.schema_repair import repair_voucher_index_for_shared_table_settle

        repair_voucher_index_for_shared_table_settle(engine)
    except Exception:
        pass
    # Ensure default zone + safe legacy table_id backfill (never create "None" tables).
    db = SessionLocal()
    try:
        from services.legacy_table_backfill import repair_legacy_table_links

        repair_legacy_table_links(db)
    except Exception:
        db.rollback()
        pass
    finally:
        db.close()

    db = SessionLocal()
    try:
        from models import OrderItem

        orders_missing_creator = (
            db.query(Order)
            .filter(Order.created_by_id.is_(None))
            .all()
        )
        for order in orders_missing_creator:
            earliest = (
                db.query(OrderItem)
                .filter(OrderItem.order_id == order.id, OrderItem.created_by_id.isnot(None))
                .order_by(OrderItem.batch_number.asc(), OrderItem.id.asc())
                .first()
            )
            if earliest is not None:
                order.created_by_id = earliest.created_by_id
        db.commit()
    except Exception:
        db.rollback()
        pass
    finally:
        db.close()

    db = SessionLocal()
    try:
        from services.printing.settings import seed_kitchen_printer_settings

        seed_kitchen_printer_settings(db)
    except Exception:
        db.rollback()
    finally:
        db.close()

    db = SessionLocal()
    try:
        from services.predefined_instructions import seed_predefined_instructions

        seed_predefined_instructions(db)
    except Exception:
        db.rollback()
    finally:
        db.close()

    # Ensure default admin exists (even if staff were added first via scripts)
    db = SessionLocal()
    try:
        root = db.query(User).filter(User.role == ROLE_ROOT, User.is_deleted.is_(False)).first()
        if not root:
            legacy_admin = db.query(User).filter(User.username == "admin", User.is_deleted.is_(False)).first()
            if legacy_admin:
                legacy_admin.role = ROLE_ROOT
                db.commit()
    finally:
        db.close()

    # Print queue (specs/feature-print-queue). The queue itself is in memory, so
    # slips still pending from before this start will never be sent: mark them
    # failed and let staff decide whether to retry.
    from services.printing import print_jobs
    from services.printing.print_queue import get_print_queue

    db = SessionLocal()
    try:
        print_jobs.mark_interrupted_jobs_failed(db)
    except Exception:
        db.rollback()
    finally:
        db.close()
    print_jobs.configure(notifier=app.state.ws_manager.broadcast)
    print_queue = get_print_queue()
    await print_queue.start()
    app.state.print_queue = print_queue

    yield

    await print_queue.stop()
    print_jobs.configure(notifier=None)
    engine.dispose()


_REVALIDATE_CONTENT_TYPES = ("text/html", "text/css", "application/javascript", "text/javascript")
static_dir = Path(__file__).parent / "static"
images_dir = static_dir / "images"
images_dir.mkdir(exist_ok=True)
menu_images_dir = images_dir / "menu"
menu_images_dir.mkdir(exist_ok=True)

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def is_docs_disabled() -> bool:
    """Return True when public API docs (/docs, /redoc, /openapi.json) should be disabled."""
    pos_env = os.getenv("POS_ENV", "").strip().lower()
    disable_docs = os.getenv("POS_DISABLE_DOCS", "").strip().lower()
    return pos_env == "production" or disable_docs in {"1", "true", "yes", "on"}


def create_app(*, disable_docs: bool | None = None) -> FastAPI:
    docs_off = is_docs_disabled() if disable_docs is None else disable_docs
    fastapi_app = FastAPI(
        title="Restaurant POS API",
        lifespan=lifespan,
        docs_url=None if docs_off else "/docs",
        redoc_url=None if docs_off else "/redoc",
        openapi_url=None if docs_off else "/openapi.json",
    )

    @fastapi_app.middleware("http")
    async def revalidate_static_assets(request, call_next):
        """HTML/JS/CSS must be revalidated (ETag → 304) on every load.

        Without a Cache-Control header browsers apply heuristic freshness (a fraction of the
        file's age), so shop devices could keep running a stale counter.js/waiter.js for
        hours or days after a deploy. API responses are left untouched.
        """
        response = await call_next(request)
        if (
            request.method in ("GET", "HEAD")
            and not request.url.path.startswith("/api/")
            and "cache-control" not in response.headers
        ):
            ctype = response.headers.get("content-type", "").lower()
            if ctype.startswith(_REVALIDATE_CONTENT_TYPES) or response.status_code == 304:
                response.headers["Cache-Control"] = "no-cache"
        return response

    from services import validation_errors  # noqa: E402

    validation_errors.install(fastapi_app)
    fastapi_app.include_router(setup.router)
    fastapi_app.include_router(root_users.router)
    fastapi_app.include_router(auth.router)
    fastapi_app.include_router(menu.router)
    fastapi_app.include_router(orders.router)
    fastapi_app.include_router(reports.router)
    fastapi_app.include_router(analytics.router)
    fastapi_app.include_router(users.router)
    fastapi_app.include_router(tables.router)
    fastapi_app.include_router(kitchen_printers.router)
    fastapi_app.include_router(receipt_settings.router)
    fastapi_app.include_router(menu_backup.router)
    fastapi_app.include_router(printers.router)
    fastapi_app.include_router(predefined_instructions.router)

    @fastapi_app.get("/api/health")
    def health_check():
        """Health check endpoint."""
        return {"message": "POS Server is running"}

    @fastapi_app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        """Avoid 404 when browsers request favicon.ico."""
        return Response(status_code=204)

    @fastapi_app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        """WebSocket endpoint for real-time updates (e.g. menu_item_added)."""
        manager: ConnectionManager = websocket.app.state.ws_manager
        await manager.connect(websocket)
        try:
            while True:
                await websocket.receive_text()  # keep connection alive; ignore client messages
        except Exception:
            pass
        finally:
            await manager.disconnect(websocket)

    @fastapi_app.post("/api/upload")
    async def upload_image(
        file: UploadFile,
        current_user: User = Depends(require_roles(["root", "admin"])),
    ):
        """Upload an image for menu items. Admin only. Saves to static/images/ and returns the URL path."""
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in ALLOWED_IMAGE_EXTENSIONS:
            return JSONResponse(
                status_code=400,
                content={"detail": "Allowed types: jpg, jpeg, png, gif, webp"},
            )
        name = f"{uuid.uuid4().hex}{suffix}"
        path = images_dir / name
        content = await file.read()
        path.write_bytes(content)
        return {"url": f"/images/{name}"}

    @fastapi_app.get("/images/{filename}")
    def get_legacy_image(filename: str):
        """Backward-compatible image route for old rows storing /images/<file>."""
        safe_name = Path(filename).name
        candidates = [
            images_dir / safe_name,
            menu_images_dir / safe_name,
        ]
        for path in candidates:
            if path.exists() and path.is_file():
                return FileResponse(path)
        return JSONResponse(status_code=404, content={"detail": "Image not found"})

    @fastapi_app.get("/waiter")
    def waiter_page():
        """Serve the Waiter POS UI."""
        return FileResponse(static_dir / "waiter.html")

    @fastapi_app.get("/")
    def root_page():
        """Start app at the login page."""
        return RedirectResponse(url="/login", status_code=302)

    @fastapi_app.get("/counter")
    def counter_page():
        """Serve the Counter / Admin UI."""
        return FileResponse(static_dir / "counter.html")

    @fastapi_app.get("/table-dashboard")
    def table_dashboard_page():
        """Serve the shared Table Dashboard (Admin + Waiter)."""
        return FileResponse(static_dir / "table-dashboard.html")

    @fastapi_app.get("/setup")
    def setup_page():
        """One-time root account setup."""
        return FileResponse(static_dir / "setup.html")

    @fastapi_app.get("/account")
    def account_page():
        """Read-only reports for account role."""
        return FileResponse(static_dir / "account.html")

    @fastapi_app.get("/order-history")
    @fastapi_app.get("/admin/sales-history")
    @fastapi_app.get("/cashier/history")
    def order_history_page():
        """Daily paid-order history + Excel export (admin/cashier)."""
        return FileResponse(static_dir / "order-history.html")

    @fastapi_app.get("/login")
    def login_page():
        """Serve the Login page (username/password for admins)."""
        return FileResponse(static_dir / "login.html")

    @fastapi_app.get("/pin-login")
    def pin_login_page():
        """Serve the Staff PIN login page (4-digit numpad)."""
        return FileResponse(static_dir / "pin-login.html")

    fastapi_app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")
    return fastapi_app


app = create_app()
