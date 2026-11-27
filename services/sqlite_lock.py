"""SQLite write-lock helpers for money-critical transactions.

File-based SQLite under concurrent FastAPI workers can otherwise let two
checkouts both read ``status=open`` and both commit ``paid``. ``BEGIN IMMEDIATE``
takes the reserved lock so the second writer waits, then re-reads state.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session


def begin_immediate(db: Session) -> None:
    """Upgrade/start a SQLite write transaction; no-op on other dialects."""
    bind = db.get_bind()
    if bind is None or getattr(bind.dialect, "name", None) != "sqlite":
        return
    if db.in_transaction():
        db.commit()
    db.execute(text("BEGIN IMMEDIATE"))
