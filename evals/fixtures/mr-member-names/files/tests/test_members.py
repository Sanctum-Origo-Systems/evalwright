import pytest

from src.members import Members


def test_a_new_member_has_a_number_for_a_name():
    members = Members()
    assert members.name(members.join()) == "Member 1"


def test_a_member_can_choose_a_name():
    members = Members()
    number = members.join()
    members.rename(number, "Quick Fox ")
    assert members.name(number) == members.label(number) == "Quick Fox"


@pytest.mark.parametrize("name", ["treasurer", "Swap Desk"])
def test_a_reserved_name_is_refused(name):
    members = Members()
    number = members.join()
    with pytest.raises(ValueError):
        members.rename(number, name)
    assert members.name(number) == "Member 1"


def test_an_offer_without_a_member_has_a_label():
    assert Members().label(0) == "a neighbor"
