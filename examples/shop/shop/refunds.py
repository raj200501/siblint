"""Refunds for cancelled or returned orders."""

from shop.models import Order, Status
from shop.pricing import TAX_RATE

RESTOCKING_FEE = 0.10


def refund_amount(order: Order, returned_share: float) -> float:
    gross = order.subtotal * (1 + TAX_RATE)
    return round(gross * returned_share * (1 - RESTOCKING_FEE), 2)


def store_credit(order: Order) -> float:
    if order.status is Status.CANCELLED:
        return 0.0
    # Points are whole numbers.
    return round(order.subtotal / 10)
