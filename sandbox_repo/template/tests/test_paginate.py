import pytest

from acme_invoices.paginate import page_count, paginate


def test_first_page():
    assert paginate(list(range(25)), 1, 10) == list(range(10))


def test_last_partial_page():
    assert paginate(list(range(25)), 3, 10) == [20, 21, 22, 23, 24]


def test_page_past_end_is_empty():
    assert paginate(list(range(5)), 2, 10) == []


def test_invalid_page_rejected():
    with pytest.raises(ValueError):
        paginate([1], 0)


def test_page_count_exact():
    assert page_count(20, 10) == 2


def test_page_count_rounds_up():
    assert page_count(25, 10) == 3


def test_page_count_zero():
    assert page_count(0, 10) == 0
