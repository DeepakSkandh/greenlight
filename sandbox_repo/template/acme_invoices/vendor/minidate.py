"""minidate (vendored copy). Tiny date helpers."""
from datetime import date, timedelta

__version__ = "1.4"


def add_days(d: date, days: int) -> date:
    return d + timedelta(days=days)
