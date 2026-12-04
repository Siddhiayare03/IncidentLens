"""Business endpoints for the Payments Service."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from opentelemetry import trace

from app.metrics import PAYMENTS_TOTAL
from app.models import Payment, PaymentCreate
from app.storage import PaymentStore, get_store

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

router = APIRouter(prefix="/payments", tags=["payments"])

StoreDep = Annotated[PaymentStore, Depends(get_store)]


@router.post("", response_model=Payment, status_code=status.HTTP_201_CREATED)
def create_payment(payment_in: PaymentCreate, store: StoreDep) -> Payment:
    # A custom span: shows the business step as its own bar inside the request's trace.
    with tracer.start_as_current_span("payments.process") as span:
        span.set_attribute("payment.order_id", payment_in.order_id)
        span.set_attribute("payment.amount", str(payment_in.amount))
        span.set_attribute("payment.currency", payment_in.currency)
        payment = store.add(payment_in)
        span.set_attribute("payment.id", payment.id)
    PAYMENTS_TOTAL.labels(payment.currency).inc()
    logger.info(
        "Payment %s completed for order %s: %s %s",
        payment.id,
        payment.order_id,
        payment.amount,
        payment.currency,
    )
    return payment


@router.get("", response_model=list[Payment])
def list_payments(store: StoreDep) -> list[Payment]:
    return store.list_all()


@router.get("/{payment_id}", response_model=Payment)
def get_payment(payment_id: str, store: StoreDep) -> Payment:
    payment = store.get(payment_id)
    if payment is None:
        logger.warning("Payment %s not found", payment_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Payment '{payment_id}' not found",
        )
    return payment
