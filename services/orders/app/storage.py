"""In-memory order storage.

Data is lost when the service restarts. This is intentional for Phase 1;
PostgreSQL replaces this module in a later phase without changing the routes.
"""

from datetime import datetime, timezone
from uuid import uuid4

from app.models import Order, OrderCreate


class OrderStore:
    def __init__(self) -> None:
        self._orders: dict[str, Order] = {}

    def add(self, order_in: OrderCreate) -> Order:
        order = Order(
            id=str(uuid4()),
            status="created",
            created_at=datetime.now(timezone.utc),
            **order_in.model_dump(),
        )
        self._orders[order.id] = order
        return order

    def get(self, order_id: str) -> Order | None:
        return self._orders.get(order_id)

    def list_all(self) -> list[Order]:
        return list(self._orders.values())


_store = OrderStore()


def get_store() -> OrderStore:
    """FastAPI dependency. Tests replace this to get a fresh, empty store."""
    return _store
