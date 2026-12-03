"""Pydantic models: the shape of valid requests and responses."""

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str


class ReadyResponse(BaseModel):
    status: Literal["ready"]
    service: str


class PaymentCreate(BaseModel):
    """What a client must send to make a payment.

    Decimal (not float) is used for money so values like 0.10 stay exact.
    In JSON responses Decimal values are sent as strings, e.g. "499.99".
    """

    order_id: str = Field(min_length=1, max_length=50, examples=["ord-001"])
    amount: Decimal = Field(gt=0, le=100000, decimal_places=2, examples=["499.99"])
    currency: Literal["INR", "USD", "EUR"] = "INR"


class Payment(PaymentCreate):
    """A payment as stored and returned by the service."""

    id: str
    status: Literal["completed"]
    created_at: datetime
