"""When each bed was last fed, kept in ``fed.json``."""

import json
from datetime import date
from pathlib import Path

from src.beds import Bed


class History:
    def __init__(self, home: Path) -> None:
        self._path = home / "fed.json"
        self._days: dict[str, str] = {}
        if self._path.exists():
            self._days = json.loads(self._path.read_text(encoding="utf-8"))

    def last(self, bed: Bed) -> date | None:
        """The day of the bed's last dose, or ``None`` if it never had one."""
        day = self._days.get(bed.key)
        return None if day is None else date.fromisoformat(day)

    def note(self, bed: Bed, day: date) -> None:
        self._days[bed.key] = day.isoformat()
        self._path.write_text(json.dumps(self._days, indent=1), encoding="utf-8")
