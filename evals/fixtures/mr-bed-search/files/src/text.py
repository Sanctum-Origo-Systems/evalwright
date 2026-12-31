"""Small helpers for text."""

import unicodedata


def plain(text: str) -> str:
    """``text`` in lower case and with single spaces, without accents and hyphens."""
    letters = unicodedata.normalize("NFKD", text.replace("-", " "))
    base = "".join(letter for letter in letters if not unicodedata.combining(letter))
    return " ".join(base.split()).casefold()


def days(count: int) -> str:
    """A number of days, in words for the panel."""
    if count == 0:
        return "today"
    return "yesterday" if count == 1 else f"{count} days ago"
