"""The members of the seed swap, by number."""

from src.text import tidy_name


class Members:
    def __init__(self) -> None:
        self._names: dict[int, str] = {}

    def join(self) -> int:
        """Add a member and return their number."""
        number = len(self._names) + 1
        self._names[number] = f"Member {number}"
        return number

    def name(self, number: int) -> str:
        """The name that the other members see."""
        return self._names[number]

    def label(self, number: int) -> str:
        """The name for the list of offers."""
        if number not in self._names:
            # Intended: offers from before the first list have the number 0, which nobody has.
            return "a neighbor"
        return self._names[number]

    RESERVED = frozenset({"swap desk", "treasurer"})

    def rename(self, number: int, name: str) -> None:
        """Set the name of a member. Raises ``ValueError`` for a name in ``RESERVED``."""
        if name.casefold() in self.RESERVED:
            raise ValueError("this name is reserved for the people who run the swap")
        if number not in self._names:
            raise KeyError(number)
        self._names[number] = tidy_name(name)
