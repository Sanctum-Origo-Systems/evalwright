import pytest

from src.bookings import book, cancel, move
from src.firings import Firing, Refused
from src.lock import Busy, locked
from src.store import Store


@pytest.fixture
def path(tmp_path):
    store = Store(tmp_path / "firings.json")
    store.put(Firing(1, "2026-04-03", 4))
    store.put(Firing(2, "2026-04-10", 4))
    store.save()
    return store.path


def _names(path, number):
    return [booking.name for booking in Store(path).firing(number).bookings]


def test_a_booking_is_kept(path):
    store = Store(path)
    book(store, store.firing(1), "Ola", 3)
    assert _names(path, 1) == ["Ola"]


def test_a_cancelled_booking_is_gone(path):
    store = Store(path)
    book(store, store.firing(1), "Ola", 3)
    cancel(store, 1, "Ola")
    assert _names(path, 1) == []


def test_a_booking_moves_with_its_shelves(path):
    store = Store(path)
    book(store, store.firing(1), "Ola", 3)
    assert move(store, "Ola", 1, 2).free == 1
    assert (_names(path, 1), _names(path, 2)) == ([], ["Ola"])


def test_a_move_into_a_full_firing_changes_nothing(path):
    store = Store(path)
    book(store, store.firing(1), "Ola", 3)
    book(store, store.firing(2), "Ines", 2)
    with pytest.raises(Refused):
        move(store, "Ola", 1, 2)
    assert (_names(path, 1), _names(path, 2)) == (["Ola"], ["Ines"])


def test_two_programs_keep_each_others_bookings(path):
    desk, tablet = Store(path), Store(path)
    book(desk, desk.firing(1), "Ola", 3)
    book(tablet, tablet.firing(2), "Ines", 2)
    cancel(desk, 2, "Ines")
    move(tablet, "Ola", 1, 2)
    assert (_names(path, 1), _names(path, 2)) == ([], ["Ola"])


def test_the_last_shelf_goes_to_whoever_moves_first(path):
    desk, tablet = Store(path), Store(path)
    book(desk, desk.firing(1), "Ola", 3)
    book(desk, desk.firing(2), "Ines", 3)
    with pytest.raises(Refused):
        move(tablet, "Ola", 1, 2)
    assert (_names(path, 1), _names(path, 2)) == (["Ola"], ["Ines"])


@pytest.mark.parametrize(
    "change",
    [
        lambda store: book(store, store.firing(1), "Ines", 1, wait=0),
        lambda store: cancel(store, 1, "Ola", wait=0),
        lambda store: move(store, "Ola", 1, 2, wait=0),
    ],
)
def test_nothing_changes_while_another_program_writes(path, change):
    store = Store(path)
    book(store, store.firing(1), "Ola", 3)
    with locked(path), pytest.raises(Busy):
        change(store)
    assert (_names(path, 1), _names(path, 2)) == (["Ola"], [])
