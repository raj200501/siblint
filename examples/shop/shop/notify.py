"""Customer-facing texts."""

from shop.models import Order, Status

SUBJECTS = {
    Status.PENDING: "We received your order",
    Status.PAID: "Payment confirmed",
    Status.SHIPPED: "Your order is on its way",
    Status.CANCELLED: "Your order was cancelled",
}

BADGE_COLORS = {
    Status.PENDING: "grey",
    Status.PAID: "blue",
    Status.SHIPPED: "green",
    Status.CANCELLED: "red",
}


def headline(order: Order) -> str:
    match order.status:
        case Status.PENDING:
            return f"Order {order.id} is waiting for payment"
        case Status.PAID:
            return f"Order {order.id} is being packed"
        case Status.SHIPPED:
            return f"Order {order.id} has left the warehouse"
        case Status.CANCELLED:
            return f"Order {order.id} was cancelled"
    raise ValueError(order.status)
