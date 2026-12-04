"""Business endpoints for the Inventory Service."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, status
from opentelemetry import trace

from app.metrics import STOCK_LEVEL
from app.models import InventoryItem, StockUpdate
from app.storage import InventoryStore, get_store

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

router = APIRouter(prefix="/inventory", tags=["inventory"])

StoreDep = Annotated[InventoryStore, Depends(get_store)]
ItemIdPath = Annotated[str, Path(min_length=1, max_length=50)]


@router.get("", response_model=list[InventoryItem])
def list_items(store: StoreDep) -> list[InventoryItem]:
    return store.list_all()


@router.get("/{item_id}", response_model=InventoryItem)
def get_item(item_id: ItemIdPath, store: StoreDep) -> InventoryItem:
    item = store.get(item_id)
    if item is None:
        logger.warning("Item %s not found", item_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Item '{item_id}' not found",
        )
    return item


@router.put("/{item_id}", response_model=InventoryItem)
def set_stock(item_id: ItemIdPath, update: StockUpdate, store: StoreDep) -> InventoryItem:
    # A custom span: shows the business step as its own bar inside the request's trace.
    with tracer.start_as_current_span("inventory.update_stock") as span:
        span.set_attribute("inventory.item_id", item_id)
        span.set_attribute("inventory.quantity", update.quantity)
        item = store.upsert(item_id, update)
    STOCK_LEVEL.labels(item.item_id).set(item.quantity)
    logger.info("Stock for %s set to %d", item.item_id, item.quantity)
    return item
