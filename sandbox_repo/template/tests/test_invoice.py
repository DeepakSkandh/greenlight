from datetime import date
from decimal import Decimal

from acme_invoices import Invoice, LineItem


def make():
    return Invoice("INV-1", date(2026, 11, 1),
                   [LineItem("Widget", 2, Decimal("50.00")), LineItem("Gadget", 1, Decimal("99.99"))])


def test_subtotal():
    assert make().subtotal() == Decimal("199.99")


def test_total_with_gst():
    assert make().total() == Decimal("235.99")


def test_due_date():
    assert make().due() == date(2026, 12, 1)


def test_from_dict():
    inv = Invoice.from_dict({"number": "INV-2", "issued": "2026-11-05",
                             "items": [{"description": "X", "quantity": 3, "unit_price": "10"}]})
    assert inv.subtotal() == Decimal("30.00")


def test_empty_invoice_total_is_zero():
    assert Invoice("INV-3", date(2026, 11, 1)).total() == Decimal("0.00")
