"""Gives a bed its dose."""

from collections.abc import Callable
from datetime import date

from src.beds import Bed
from src.history import History

OpenValve = Callable[[int, int], None]


def is_due(bed: Bed, history: History, today: date) -> bool:
    """Whether it is the bed's turn. A new bed gets its first dose at once."""
    last = history.last(bed)
    return last is None or (today - last).days >= bed.every_days


def feed(bed: Bed, history: History, today: date, open_valve: OpenValve) -> None:
    """Note the dose first: if the valve sticks, one dose is missed and none is given twice."""
    history.note(bed, today)
    open_valve(bed.valve, bed.seconds)
