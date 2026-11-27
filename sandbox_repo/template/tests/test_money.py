from decimal import Decimal

from acme_invoices.money import add_tax, format_inr, to_money


def test_to_money_rounds_half_up():
    assert to_money("2.345") == Decimal("2.35")


def test_add_tax():
    assert add_tax("100", 18) == Decimal("118.00")


def test_add_tax_rounding():
    assert add_tax("99.99", 18) == Decimal("117.99")


def test_format_inr():
    assert format_inr(1234567.5) == "\u20b91,234,567.50"
