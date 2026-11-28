"""Idempotent SQLite/Postgres schema repairs for live DBs.

Order-ID bills allow many unpaid dine-in orders on one table. Older installs still
carry partial UNIQUE indexes that reject the second Order ID with IntegrityError.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Partial unique indexes from the old "one open order per table" rule.
LEGACY_ONE_ACTIVE_ORDER_INDEXES = (
    "idx_one_active_order_per_table",
    "idx_one_active_order_per_table_id",
)


def _run_sql(bind: Engine | Connection | Session, sql: str) -> None:
    """Execute DDL on an Engine (own txn), or on a Connection/Session (same txn)."""
    stmt = text(sql)
    if isinstance(bind, Session):
        bind.execute(stmt)
        return
    if isinstance(bind, Connection):
        bind.execute(stmt)
        return
    with bind.begin() as conn:
        conn.execute(stmt)


def drop_legacy_one_active_order_indexes(bind: Engine | Connection | Session | Any) -> list[str]:
    """Drop legacy one-active-order UNIQUE indexes if present. Returns names attempted."""
    dropped: list[str] = []
    for name in LEGACY_ONE_ACTIVE_ORDER_INDEXES:
        try:
            _run_sql(bind, f"DROP INDEX IF EXISTS {name}")
            dropped.append(name)
        except Exception:
            logger.exception("Failed dropping legacy index %s", name)
    return dropped


def repair_voucher_index_for_shared_table_settle(bind: Engine | Connection | Session | Any) -> None:
    """Table settle may share one voucher across Order IDs — unique voucher index must go."""
    try:
        _run_sql(bind, "DROP INDEX IF EXISTS ux_orders_voucher")
        _run_sql(
            bind,
            "CREATE INDEX IF NOT EXISTS ix_orders_voucher "
            "ON orders (voucher_date, voucher_seq)",
        )
    except Exception:
        logger.exception("Failed repairing voucher index")


def repair_order_id_bills_schema(engine: Engine) -> None:
    """Apply all Order-ID-bills schema repairs (safe to run on every startup)."""
    dropped = drop_legacy_one_active_order_indexes(engine)
    if dropped:
        logger.info("Dropped legacy one-active-order indexes: %s", ", ".join(dropped))
    repair_voucher_index_for_shared_table_settle(engine)
