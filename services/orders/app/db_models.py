"""Database tables, described as Python classes (SQLAlchemy ORM).

These classes describe the table for Python code. The table itself is created and
changed only by the Alembic migrations in migrations/versions/ (see docs/database.md);
a test checks that both agree.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ORDER_STATUSES = ("created",)  # more statuses (paid, shipped...) would come with new features


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[str] = mapped_column(String(50))
    item_id: Mapped[str] = mapped_column(String(50))
    quantity: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # The database itself rejects bad rows, even if a program bypasses the API.
        CheckConstraint("quantity > 0 AND quantity <= 100", name="ck_orders_quantity"),
        CheckConstraint("status IN ('created')", name="ck_orders_status"),
        # GET /orders lists newest first.
        Index("ix_orders_created_at", "created_at"),
    )
