"""A firing of the kiln and who has shelves in it."""

from dataclasses import dataclass, replace


class Refused(Exception):
    """A booking can't be made or changed. The text is for the member."""


@dataclass(frozen=True)
class Booking:
    name: str
    shelves: int


@dataclass(frozen=True)
class Firing:
    number: int
    day: str
    shelves: int
    bookings: tuple[Booking, ...] = ()

    @property
    def free(self) -> int:
        return self.shelves - sum(booking.shelves for booking in self.bookings)

    def booking(self, name: str) -> Booking:
        for booking in self.bookings:
            if booking.name == name:
                return booking
        raise Refused(f"{name} has no shelf in firing {self.number}")

    def with_booking(self, new: Booking) -> "Firing":
        """This firing and one more booking. Raises ``Refused`` if it doesn't fit."""
        if any(booking.name == new.name for booking in self.bookings):
            raise Refused(f"{new.name} is in firing {self.number} already")
        if not 0 < new.shelves <= self.free:
            raise Refused(f"firing {self.number} has {self.free} free shelves")
        return replace(self, bookings=(*self.bookings, new))

    def without(self, name: str) -> "Firing":
        gone = self.booking(name)
        return replace(self, bookings=tuple(b for b in self.bookings if b != gone))
