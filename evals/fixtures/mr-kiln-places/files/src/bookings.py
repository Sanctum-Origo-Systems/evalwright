"""Books, cancels and moves shelves.

The desk and the tablet do this at the same time. So each change takes the lock, reads the file
again, and lets go of the lock once the file is written.
"""

from src.firings import Booking, Firing
from src.lock import WAIT, locked
from src.store import Store


def book(store: Store, firing: Firing, name: str, shelves: int, *, wait: float = WAIT) -> Firing:
    """Book ``shelves`` in ``firing`` for ``name``, and return the firing with the booking."""
    with locked(store.path, wait):
        store.reload()
        changed = firing.with_booking(Booking(name, shelves))
        store.put(changed)
        store.save()
        return changed


def cancel(store: Store, number: int, name: str, *, wait: float = WAIT) -> Firing:
    """Take ``name`` out of a firing, and return what is left of it."""
    with locked(store.path, wait):
        store.reload()
        changed = store.firing(number).without(name)
        store.put(changed)
        store.save()
        return changed


def move(store: Store, name: str, start: int, goal: int, *, wait: float = WAIT) -> Firing:
    """Move ``name`` with all shelves to the firing ``goal``, and return that one."""
    if start == goal:
        return store.firing(goal)
    with locked(store.path, wait):
        store.reload()
        changed = store.firing(goal).with_booking(store.firing(start).booking(name))
        store.put(store.firing(start).without(name))
        store.put(changed)
        store.save()
        return changed
