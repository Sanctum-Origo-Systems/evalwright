"""Text that people type into the form."""

import unicodedata


def tidy_name(text: str) -> str:
    """The name as it is stored: ordinary letters for full-width ones, and single spaces.

    Phones add a space after a word, and some keyboards type full-width letters. Raises
    ``ValueError`` if nothing is left.
    """
    name = " ".join(unicodedata.normalize("NFKC", text).split())
    if not name:
        raise ValueError("the name is empty")
    return name
