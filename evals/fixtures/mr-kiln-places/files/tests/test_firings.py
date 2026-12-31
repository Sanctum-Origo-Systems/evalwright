import pytest

from src.firings import Booking, Firing, Refused

FIRING = Firing(1, "2026-04-03", 4, (Booking("Ola", 3),))


def test_a_booking_takes_shelves():
    assert FIRING.free == 1
    assert FIRING.with_booking(Booking("Ines", 1)).free == 0


@pytest.mark.parametrize("booking", [Booking("Ines", 2), Booking("Ines", 0), Booking("Ola", 1)])
def test_a_booking_that_does_not_fit_is_refused(booking):
    with pytest.raises(Refused):
        FIRING.with_booking(booking)


def test_only_a_name_with_a_booking_can_leave():
    assert FIRING.without("Ola").bookings == ()
    with pytest.raises(Refused):
        FIRING.without("Ines")
