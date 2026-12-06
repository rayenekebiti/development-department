"""Deterministic order totals used by the hook-discovery fixture."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Order:
    subtotal_cents: int

    def __post_init__(self):
        if not isinstance(self.subtotal_cents, int) or isinstance(self.subtotal_cents, bool):
            raise TypeError("subtotal_cents must be an integer")
        if self.subtotal_cents < 0:
            raise ValueError("subtotal_cents must be non-negative")

    def total_cents(self):
        return self.subtotal_cents
