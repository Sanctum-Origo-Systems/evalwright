"""What the panel at the door shows."""

from collections.abc import Iterable
from datetime import date

from src.beds import Bed
from src.history import History
from src.text import days


def table(beds: Iterable[Bed], history: History, today: date) -> list[str]:
    lines = []
    for bed in beds:
        last = history.last(bed)
        fed = "not fed yet" if last is None else f"fed {days((today - last).days)}"
        lines.append(f"{bed.label}: {fed}, every {bed.every_days} days")
    return lines
