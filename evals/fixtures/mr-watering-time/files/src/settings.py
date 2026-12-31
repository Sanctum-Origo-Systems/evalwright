"""The settings of the watering timer."""

import json
from pathlib import Path

DEFAULTS = {"start": "06:00", "seconds": 600}


def load(path: Path) -> dict:
    """The settings in ``path``, and the default for each one that isn't there."""
    stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return DEFAULTS | stored
