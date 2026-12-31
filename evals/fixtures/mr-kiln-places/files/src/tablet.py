"""The tablet beside the kiln: a member picks a firing, and then fills in a form."""

import sys
from pathlib import Path

from src.bookings import book
from src.firings import Firing, Refused
from src.store import Store
from src.table import table


class Form:
    """The form for one firing, open for as long as the member needs."""

    def __init__(self, store: Store, firing: Firing) -> None:
        self._store = store
        self._firing = firing

    def title(self) -> str:
        return f"Firing {self._firing.number} on {self._firing.day}, {self._firing.free} free"

    def send(self, name: str, shelves: int) -> str:
        try:
            firing = book(self._store, self._firing, name.strip(), shelves)
        except Refused as reason:
            return f"Sorry, {reason}."
        return f"See you on {firing.day}, {name.strip()}."


def visit(path: Path) -> None:
    """One member at the tablet."""
    store = Store(path)
    print("\n".join(table(store.firings())))
    try:
        form = Form(store, store.firing(int(input("Which firing? "))))
        print(form.title())
        print(form.send(input("Your name? "), int(input("How many shelves? "))))
    except ValueError:
        print("Please type a number.")
    except Refused as reason:
        print(f"Sorry, {reason}.")


if __name__ == "__main__":
    while True:
        visit(Path(sys.argv[1]))
