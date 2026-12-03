"""Pydantic models: the shape of valid requests and responses."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str


class ReadyResponse(BaseModel):
    status: Literal["ready"]
    service: str


class OrderCreate(BaseModel):
    """What a client must send to create an order."""

    customer_id: str = Field(min_length=1, max_length=50, examples=["cust-001"])
    item_id: str = Field(min_length=1, max_length=50, examples=["item-001"])
    quantity: int = Field(gt=0, le=100, examples=[2])


class Order(OrderCreate):
    """An order as stored and returned by the service."""

    id: str
    status: Literal["created"]
    created_at: datetime
