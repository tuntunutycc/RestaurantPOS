"""Idempotent order submit (specs/feature-chaos-audit-qa).

A waiter on flaky Wi-Fi can lose the *response* of a submit that the server already
saved, then tap Submit again. With a `client_request_id` the second request is
recognised and answered with the first result: no second order, kitchen slip,
stock use or table change.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import SubmitRequest

RETENTION = timedelta(days=7)


def payload_hash(body) -> str:
    """Stable hash of what the client asked for (the retry key itself is excluded)."""
    data = body.model_dump(mode="json", exclude={"client_request_id"})
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def find_replay(db: Session, user_id: int, body) -> SubmitRequest | None:
    """The earlier submit for this key, or None. Same key + other payload -> 409."""
    key = body.client_request_id
    if not key:
        return None
    row = (
        db.query(SubmitRequest)
        .filter(SubmitRequest.user_id == user_id, SubmitRequest.client_request_id == key)
        .first()
    )
    if row is None:
        return None
    if row.payload_hash != payload_hash(body):
        raise HTTPException(
            status_code=409,
            detail="client_request_id was already used for a different order",
        )
    return row


def record(db: Session, user_id: int, body, order, *, is_new_order: bool, message: str) -> None:
    """Add the key to the *current* transaction (committed together with the order)."""
    key = body.client_request_id
    if not key:
        return
    db.query(SubmitRequest).filter(SubmitRequest.created_at < datetime.utcnow() - RETENTION).delete()
    db.add(
        SubmitRequest(
            user_id=user_id,
            client_request_id=key,
            payload_hash=payload_hash(body),
            order_id=order.id,
            is_new_order=is_new_order,
            table_number=order.table_number,
            total_amount=float(order.total_amount),
            message=message,
        )
    )
