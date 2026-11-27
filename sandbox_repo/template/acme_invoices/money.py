from decimal import ROUND_HALF_UP, Decimal


def to_money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def add_tax(amount, rate_percent) -> Decimal:
    rate = Decimal(1) + Decimal(str(rate_percent)) / Decimal(100)
    return to_money(to_money(amount) * rate)


def format_inr(amount) -> str:
    return f"\u20b9{to_money(amount):,.2f}"
