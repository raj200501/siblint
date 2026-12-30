"""Amounts shown to customers.  All amounts are in the shop currency."""

from decimal import ROUND_HALF_EVEN, Decimal

from shop.models import Order

TAX_RATE = 0.19
SHIPPING_FLAT = 4.90
FREE_SHIPPING_FROM = 50.0


def money(amount: float) -> float:
    """Round to cents the way the ledger does: half to even, on the decimal value."""
    return float(Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


def tax(order: Order) -> float:
    return round(order.subtotal * TAX_RATE, 2)


def shipping(order: Order) -> float:
    if order.subtotal >= FREE_SHIPPING_FROM:
        return 0.0
    return SHIPPING_FLAT


def total(order: Order) -> float:
    return round(order.subtotal * (1 + TAX_RATE) + shipping(order), 2)


def discount(order: Order, percent: float) -> float:
    return round(order.subtotal * percent / 100, 2)


def progress(done: int, planned: int) -> float:
    """Share of today's orders already packed, for the warehouse dashboard."""
    return round(done / planned, 3)
