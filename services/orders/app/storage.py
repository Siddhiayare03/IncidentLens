"""Order storage in PostgreSQL.

Until Milestone 4.5 orders lived in a Python dict and were lost at every restart.
The routes still talk to an OrderStore with the same methods; only this module changed.
"""

import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.db_models import Order as OrderRow
from app.models import Order, OrderCreate


def _to_api(row: OrderRow) -> Order:
    return Order(id=str(row.id), customer_id=row.customer_id, item_id=row.item_id,
                 quantity=row.quantity, status=row.status, created_at=row.created_at)


class OrderStore:
    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, order_in: OrderCreate) -> Order:
        row = OrderRow(id=uuid.uuid4(), status="created", created_at=datetime.now(timezone.utc),
                       **order_in.model_dump())
        self._session.add(row)
        self._session.commit()
        return _to_api(row)

    def get(self, order_id: str) -> Order | None:
        # Order ids are UUIDs. Anything else can't be an order: "not found", like before
        # (not a 422 validation error), so clients see the same behaviour as in Phase 1.
        try:
            key = uuid.UUID(order_id)
        except ValueError:
            return None
        row = self._session.get(OrderRow, key)
        return _to_api(row) if row else None

    def list_page(self, limit: int, offset: int) -> list[Order]:
        """Newest first, one page at a time: the table grows forever, a full list wouldn't scale."""
        rows = self._session.scalars(
            select(OrderRow).order_by(OrderRow.created_at.desc(), OrderRow.id)
            .limit(limit).offset(offset)
        )
        return [_to_api(row) for row in rows]


def get_store(session: Annotated[Session, Depends(get_session)]) -> Iterator[OrderStore]:
    """FastAPI dependency: an OrderStore using this request's database session."""
    yield OrderStore(session)
