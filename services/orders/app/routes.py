"""Business endpoints for the Orders Service."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from opentelemetry import trace

from app.metrics import ORDERS_CREATED
from app.models import Order, OrderCreate
from app.storage import OrderStore, get_store

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

router = APIRouter(prefix="/orders", tags=["orders"])

StoreDep = Annotated[OrderStore, Depends(get_store)]


@router.post("", response_model=Order, status_code=status.HTTP_201_CREATED)
def create_order(order_in: OrderCreate, store: StoreDep) -> Order:
    # A custom span: shows the business step as its own bar inside the request's trace.
    with tracer.start_as_current_span("orders.create") as span:
        span.set_attribute("order.item_id", order_in.item_id)
        span.set_attribute("order.quantity", order_in.quantity)
        order = store.add(order_in)
        span.set_attribute("order.id", order.id)
    ORDERS_CREATED.inc()
    logger.info("Created order %s for customer %s", order.id, order.customer_id)
    return order


@router.get("", response_model=list[Order])
def list_orders(
    store: StoreDep,
    limit: Annotated[int, Query(ge=1, le=200, description="Orders per page")] = 50,
    offset: Annotated[int, Query(ge=0, description="Orders to skip")] = 0,
) -> list[Order]:
    """Newest first, one page at a time (default: the 50 newest)."""
    return store.list_page(limit, offset)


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
