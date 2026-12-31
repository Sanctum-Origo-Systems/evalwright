"""The nightly run."""

import sys
from datetime import date
from pathlib import Path

from src.beds import load_beds
from src.feeding import OpenValve, feed, is_due
from src.history import History
from src.valves import open_valve


def run(home: Path, today: date, valve: OpenValve = open_valve) -> int:
    """Feed every bed whose turn it is, and return how many that were."""
    history = History(home)
    due = [bed for bed in load_beds(home) if is_due(bed, history, today)]
    for bed in due:
        feed(bed, history, today, valve)
    return len(due)


if __name__ == "__main__":
    run(Path(sys.argv[1]), date.today())
