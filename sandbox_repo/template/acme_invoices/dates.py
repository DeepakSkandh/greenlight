from datetime import date, timedelta


def parse_date(text: str) -> date:
    return date.fromisoformat(text.strip())


def due_date(issued: date, net_days: int = 30) -> date:
    return issued + timedelta(days=net_days)


def is_overdue(due: date, today: date) -> bool:
    return today > due
