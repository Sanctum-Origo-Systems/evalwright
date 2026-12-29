"""Text for the terminal, shared by the commands."""

import unicodedata

MAX_COLUMNS = 100
"""The width that output fits in (SPEC.md#versions-and-the-cli)."""


def one_line(text: str) -> str:
    """``text`` with each character that isn't printable replaced by its escape.

    A path or an answer of the daemon may hold anything: line breaks, escape codes, characters
    that change the direction of the text, and bytes that aren't UTF-8 and can't print.
    """
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def columns(text: str) -> int:
    """How many columns ``text`` takes. A wide character takes two."""
    return sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)


def fitting(line: str, limit: int = MAX_COLUMNS) -> int:
    """How many characters of ``line`` fit in ``limit`` columns."""
    taken = 0
    for index, char in enumerate(line):
        taken += columns(char)
        if taken > limit:
            return index
    return len(line)
