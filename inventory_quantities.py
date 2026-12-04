"""Unit arithmetic for shared pharmacy inventory.

The base amount per presentation is catalog data, not inferred from price,
legacy stock, or the display name.
"""

from collections import Counter
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Optional


class InventoryUnit(str, Enum):
    ML = "ml"
    CAPSULE = "capsule"
    GRAM = "g"
    UNIT = "unit"


@dataclass(frozen=True)
class Presentation:
    pool_id: int
    unit: InventoryUnit
    amount: int

    def __post_init__(self) -> None:
        if type(self.amount) is not int or self.amount < 1:
            raise ValueError("Presentation amount must be a positive integer")
        if self.unit == InventoryUnit.UNIT and self.amount != 1:
            raise ValueError("Unit-based products consume one unit per item")

    def available(self, confirmed_balance: Optional[int]) -> int:
        if confirmed_balance is None:
            return 0
        if type(confirmed_balance) is not int or confirmed_balance < 0:
            raise ValueError("Balance must be a non-negative integer")
        return confirmed_balance // self.amount


def required_by_pool(lines: Iterable[tuple[Presentation, int]]) -> dict[int, int]:
    totals: Counter[int] = Counter()
    units: dict[int, InventoryUnit] = {}
    for presentation, quantity in lines:
        if type(quantity) is not int or quantity < 1:
            raise ValueError("Order quantity must be a positive integer")
        if units.setdefault(presentation.pool_id, presentation.unit) != presentation.unit:
            raise ValueError("A stock pool cannot combine different units")
        totals[presentation.pool_id] += presentation.amount * quantity
    return dict(totals)
