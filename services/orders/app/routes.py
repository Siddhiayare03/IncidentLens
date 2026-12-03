"""Business endpoints for the Orders Service."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.metrics import ORDERS_CREATED
from app.models import Order, OrderCreate
from app.storage import OrderStore, get_store

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/orders", tags=["orders"])

StoreDep = Annotated[OrderStore, Depends(get_store)]


@router.post("", response_model=Order, status_code=status.HTTP_201_CREATED)
def create_order(order_in: OrderCreate, store: StoreDep) -> Order:
    order = store.add(order_in)
    ORDERS_CREATED.inc()
    logger.info("Created order %s for customer %s", order.id, order.customer_id)
    return order


@router.get("", response_model=list[Order])
def list_orders(store: StoreDep) -> list[Order]:
    return store.list_all()


@router.get("/{order_id}", response_model=Order)
def get_order(order_id: str, store: StoreDep) -> Order:
    order = store.get(order_id)
    if order is None:
        logger.warning("Order %s not found", order_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Order '{order_id}' not found",
        )
    return order
