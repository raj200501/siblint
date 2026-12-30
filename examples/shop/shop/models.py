"""Orders and their life cycle."""

from dataclasses import dataclass
from enum import Enum


class Status(Enum):
    PENDING = "pending"
    PAID = "paid"
    SHIPPED = "shipped"
    CANCELLED = "cancelled"


@dataclass
class Order:
    id: int
    subtotal: float
    status: Status = Status.PENDING
