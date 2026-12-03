"""SQLite write-lock helpers for money-critical transactions.

File-based SQLite under concurrent FastAPI workers can otherwise let two
checkouts both read ``status=open`` and both commit ``paid``. ``BEGIN IMMEDIATE``
takes the reserved lock so the second writer waits, then re-reads state.

``async def`` routes must use ``begin_immediate_async`` so contention yields to
the asyncio event loop instead of blocking the loop thread inside SQLite's C
``busy_timeout`` handler.
"""

from __future__ import annotations

import asyncio
import time

from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session


def _is_sqlite_busy(exc: OperationalError) -> bool:
    msg = str(getattr(exc, "orig", None) or exc).lower()
    return "locked" in msg or "busy" in msg


def begin_immediate(db: Session) -> None:
    """Upgrade/start a SQLite write transaction; no-op on other dialects."""
    bind = db.get_bind()
    if bind is None or getattr(bind.dialect, "name", None) != "sqlite":
        return
    if db.in_transaction():
        db.commit()
    db.execute(text("BEGIN IMMEDIATE"))


async def begin_immediate_async(
    db: Session,
    *,
    timeout_seconds: float = 10.0,
    poll_seconds: float = 0.002,
) -> None:
    """Acquire ``BEGIN IMMEDIATE`` without stalling the asyncio event loop."""
    bind = db.get_bind()
    if bind is None or getattr(bind.dialect, "name", None) != "sqlite":
        return
    if db.in_transaction():
        db.commit()

    deadline = time.monotonic() + max(float(timeout_seconds), 0.1)
    while True:
        conn = db.connection()
        conn.exec_driver_sql("PRAGMA busy_timeout=0")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError as exc:
            try:
                conn.exec_driver_sql("PRAGMA busy_timeout=8000")
            except Exception:
                pass
            db.rollback()
            if not _is_sqlite_busy(exc) or time.monotonic() >= deadline:
                raise
            await asyncio.sleep(poll_seconds)
            continue
        conn.exec_driver_sql("PRAGMA busy_timeout=8000")
        return
