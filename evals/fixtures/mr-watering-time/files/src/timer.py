"""Waters the garden once a day."""

from collections.abc import Callable
from pathlib import Path

from src.settings import load


def water(path: Path, now: str, open_valve: Callable[[int], None]) -> bool:
    """Open the valve if it is time. ``open_valve`` gets the number of seconds."""
    settings = load(path)
    if now != settings["start"]:
        return False
    if settings["seconds"] == 0:
        # Intended: 0 keeps the valve shut for the winter, and the day still counts as done.
        return True
    open_valve(settings["seconds"])
    return True
