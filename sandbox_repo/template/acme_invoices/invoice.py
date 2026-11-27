from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from .dates import due_date, parse_date
from .money import add_tax, to_money


@dataclass
class LineItem:
    description: str
    quantity: int
    unit_price: Decimal

    def total(self) -> Decimal:
        return to_money(Decimal(self.quantity) * Decimal(str(self.unit_price)))


@dataclass
class Invoice:
    number: str
    issued: date
    items: list = field(default_factory=list)
    tax_rate: Decimal = Decimal("18")

    def subtotal(self) -> Decimal:
        return to_money(sum((item.total() for item in self.items), Decimal(0)))

    def total(self) -> Decimal:
        return add_tax(self.subtotal(), self.tax_rate)

    def due(self, net_days: int = 30) -> date:
        return due_date(self.issued, net_days)

    @classmethod
    def from_dict(cls, data: dict) -> "Invoice":
        return cls(
            number=data["number"],
            issued=parse_date(data["issued"]),
            items=[LineItem(i["description"], int(i["quantity"]), Decimal(str(i["unit_price"])))
                   for i in data.get("items", [])],
            tax_rate=Decimal(str(data.get("tax_rate", "18"))),
        )
