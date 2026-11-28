from datetime import date

from .vendor.minidate import add_days


def parse_date(text: str) -> date:
    return date.fromisoformat(text.strip())


def due_date(issued: date, net_days: int = 30) -> date:
    return add_days(issued, days=net_days)


def is_overdue(due: date, today: date) -> bool:
    """An invoice is overdue only after its due date, never on it."""
    return today > due
