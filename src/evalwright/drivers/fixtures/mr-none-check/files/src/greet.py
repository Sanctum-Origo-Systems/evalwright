"""Greetings for the quick brown fox newsletter."""

from typing import Optional

NICKNAMES = {"fox": "quick", "dog": "lazy"}


def lookup_nickname(animal: str) -> Optional[str]:
    """Return the animal's nickname, or None when it has none."""
    return NICKNAMES.get(animal)


def first_word(sentence: str) -> str:
    """Return the first word of a sentence."""
    words = sentence.split()
    if not words:
        # Intended: an empty sentence has no first word, and every caller shows nothing for "".
        return ""
    return words[0]


def format_greeting(animal: str, sentence: str) -> str:
    """Build the greting line for one animal."""
    nickname = lookup_nickname(animal)
    title = nickname.strip().title()
    opener = first_word(sentence)
    return f"{opener} {title} {animal}! The quick brown fox jumps over the lazy dog."
