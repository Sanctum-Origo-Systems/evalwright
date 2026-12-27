"""ULIDs from an injected time and random source."""

import pytest

from evalwright.core.ids import new_ulid

CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
NOW_MS = 1_800_000_000_000


class FakeRand:
    """Returns the same bytes on every call and records the sizes it was asked for."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.sizes: list[int] = []

    def __call__(self, size: int) -> bytes:
        self.sizes.append(size)
        return self.data


def test_a_ulid_is_26_crockford_characters():
    ulid = new_ulid(NOW_MS, FakeRand(bytes(range(200, 210))))
    assert len(ulid) == 26
    assert set(ulid) <= set(CROCKFORD)


def test_the_same_inputs_give_the_same_ulid():
    rand = FakeRand(bytes(range(10)))
    assert new_ulid(NOW_MS, rand) == new_ulid(NOW_MS, rand)


def test_ten_random_bytes_are_asked_for_once():
    rand = FakeRand(bytes(10))
    new_ulid(NOW_MS, rand)
    assert rand.sizes == [10]


@pytest.mark.parametrize(
    ("now_ms", "random", "expected"),
    [
        (0, bytes(10), "0" * 26),
        (2**48 - 1, b"\xff" * 10, "7" + "Z" * 25),
        # Time and randomness each stay in their own part.
        (2**48 - 1, bytes(10), "7" + "Z" * 9 + "0" * 16),
        (0, b"\xff" * 10, "0" * 10 + "Z" * 16),
        # Random bytes that hold the 5-bit values 0 to 15, then 16 to 31: the whole alphabet.
        (1, bytes.fromhex("00443214c74254b635cf"), "0000000001" + CROCKFORD[:16]),
        (32, bytes.fromhex("84653a56d7c675be77df"), "0000000010" + CROCKFORD[16:]),
    ],
)
def test_known_ulids(now_ms, random, expected):
    assert new_ulid(now_ms, FakeRand(random)) == expected


def test_a_later_time_sorts_later_with_the_same_random_bytes():
    rand = FakeRand(bytes(range(10)))
    assert new_ulid(NOW_MS, rand) < new_ulid(NOW_MS + 1, rand)


def test_ulids_sort_by_time_whatever_the_random_bytes():
    times = [0, 1, 31, 32, 1023, 1024, NOW_MS, NOW_MS + 1, 2**48 - 1]
    # The random bytes shrink as time grows, so only the timestamp can give this order.
    ulids = [new_ulid(t, FakeRand(bytes([255 - i] * 10))) for i, t in enumerate(times)]
    assert ulids == sorted(ulids)
    assert len(set(ulids)) == len(times)
