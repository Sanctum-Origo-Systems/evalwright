"""Finds beds by what a gardener types on the panel."""

import difflib
from collections.abc import Sequence

from src.beds import Bed
from src.text import plain

SUGGESTIONS = 3


def _starts(typed: list[str], label: list[str]) -> bool:
    """Whether each typed word is the start of a word of the label, in the same order."""
    if not typed:
        return False
    words = iter(label)
    return all(any(word.startswith(start) for word in words) for start in typed)


def find(beds: Sequence[Bed], text: str) -> list[Bed]:
    """The beds that ``text`` may mean, in the order of ``beds``.

    A bed with exactly this name is the only answer, so that "basil" isn't also "Basil, purple".
    """
    if not text:
        # Nothing typed is no mistake: ``show`` lists every bed, and ``feed`` refuses more than one.
        return list(beds)
    typed = plain(text)
    exact = [bed for bed in beds if plain(bed.label) == typed]
    return exact or [bed for bed in beds if _starts(typed.split(), plain(bed.label).split())]


def suggest(beds: Sequence[Bed], text: str) -> list[str]:
    """The labels that look most like ``text``, the closest first."""
    labels = {plain(bed.label): bed.label for bed in beds}
    close = difflib.get_close_matches(plain(text), labels, n=SUGGESTIONS)
    return [labels[name] for name in close]


def not_found(beds: Sequence[Bed], text: str) -> str:
    """What the panel says if no bed fits."""
    labels = suggest(beds, text)
    if not labels:
        return f"there is no bed {text}"
    return f"there is no bed {text}. Did you mean {' or '.join(labels)}?"
