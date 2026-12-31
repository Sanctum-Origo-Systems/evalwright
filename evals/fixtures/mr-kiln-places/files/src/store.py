"""The firings, kept in one JSON file."""

import json
import os
from dataclasses import asdict
from pathlib import Path

from src.firings import Booking, Firing, Refused


def _firing(entry: dict) -> Firing:
    bookings = tuple(Booking(**booking) for booking in entry["bookings"])
    return Firing(entry["number"], entry["day"], entry["shelves"], bookings)


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.reload()

    def reload(self) -> None:
        """Read the file again. It needs no lock, because ``save`` replaces the file as a whole."""
        text = self.path.read_text(encoding="utf-8") if self.path.exists() else "[]"
        entries = json.loads(text)
        self._firings = {entry["number"]: _firing(entry) for entry in entries}

    def firings(self) -> list[Firing]:
        return sorted(self._firings.values(), key=lambda firing: (firing.day, firing.number))

    def firing(self, number: int) -> Firing:
        if number not in self._firings:
            raise Refused(f"there is no firing {number}")
        return self._firings[number]

    def put(self, firing: Firing) -> None:
        """Keep ``firing`` in place of the one with the same number."""
        self._firings[firing.number] = firing

    def save(self) -> None:
        """Write a new file and put it in place of the old one. Only for who holds the lock."""
        text = json.dumps([asdict(firing) for firing in self.firings()], indent=1)
        new = self.path.with_suffix(".new")
        new.write_text(text, encoding="utf-8")
        os.replace(new, self.path)
