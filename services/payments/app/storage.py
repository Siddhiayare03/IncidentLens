"""In-memory payment storage.

Data is lost when the service restarts. This is intentional for Phase 1;
PostgreSQL replaces this module in a later phase without changing the routes.
"""

from datetime import datetime, timezone
from uuid import uuid4

from app.models import Payment, PaymentCreate


class PaymentStore:
    def __init__(self) -> None:
        self._payments: dict[str, Payment] = {}

    def add(self, payment_in: PaymentCreate) -> Payment:
        payment = Payment(
            id=str(uuid4()),
            status="completed",
            created_at=datetime.now(timezone.utc),
            **payment_in.model_dump(),
        )
        self._payments[payment.id] = payment
        return payment

    def get(self, payment_id: str) -> Payment | None:
        return self._payments.get(payment_id)

    def list_all(self) -> list[Payment]:
        return list(self._payments.values())


_store = PaymentStore()


def get_store() -> PaymentStore:
    """FastAPI dependency. Tests replace this to get a fresh, empty store."""
    return _store
