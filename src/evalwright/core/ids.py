"""ULIDs. The caller passes in the time and the random source; this module reads neither."""

from collections.abc import Callable

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_LENGTH = 26


def new_ulid(now_ms: int, rand: Callable[[int], bytes]) -> str:
    """A ULID: 10 characters of Unix milliseconds, then 16 encoding the bytes of ``rand(10)``.

    IDs sort by time. A time that doesn't fit in 48 bits raises ``OverflowError``.
    """
    value = int.from_bytes(now_ms.to_bytes(6) + rand(10))
    return "".join(_CROCKFORD[(value >> 5 * i) & 31] for i in reversed(range(_LENGTH)))
