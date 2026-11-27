from datetime import date

from acme_invoices.dates import due_date, is_overdue, parse_date


def test_parse_date_strips_spaces():
    assert parse_date(" 2026-11-28 ") == date(2026, 11, 28)


def test_due_date_default_net_30():
    assert due_date(date(2026, 11, 28)) == date(2026, 12, 28)


def test_due_date_custom_terms():
    assert due_date(date(2026, 11, 28), 15) == date(2026, 12, 13)


def test_overdue_after_due_date():
    assert is_overdue(date(2026, 12, 1), date(2026, 12, 2))


def test_not_overdue_on_due_date():
    assert not is_overdue(date(2026, 12, 1), date(2026, 12, 1))
