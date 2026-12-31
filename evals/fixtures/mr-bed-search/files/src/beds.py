"""The beds of the greenhouse, from ``beds.json``."""

import json
from dataclasses import dataclass
from pathlib import Path

from src.text import plain


@dataclass(frozen=True)
class Bed:
    label: str
    valve: int
    every_days: int
    seconds: int

    @property
    def key(self) -> str:
        """The name of the bed for the program. The spelling of the label may vary a little."""
        return plain(self.label)


def load_beds(home: Path) -> list[Bed]:
    return [Bed(**entry) for entry in json.loads((home / "beds.json").read_text(encoding="utf-8"))]
