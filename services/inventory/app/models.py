"""Pydantic models: the shape of valid requests and responses."""

from typing import Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: Literal["ok"]
    service: str
    version: str


class ReadyResponse(BaseModel):
    status: Literal["ready"]
    service: str


class StockUpdate(BaseModel):
    """What a client sends to set an item's name and stock level."""

    name: str = Field(min_length=1, max_length=100, examples=["Keyboard"])
    quantity: int = Field(ge=0, le=1_000_000, examples=[50])


class InventoryItem(StockUpdate):
    """An inventory item as stored and returned by the service."""

    item_id: str
