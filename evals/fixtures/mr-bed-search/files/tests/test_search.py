import pytest

from src.beds import Bed
from src.search import find, not_found, suggest

LABELS = ["Basil", "Basil, purple", "Jalapeño", "Pak-choi", "Cherry tomatoes", "Cherry radish"]
BEDS = [Bed(label, valve, 14, 20) for valve, label in enumerate(LABELS, start=1)]


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("jalapeno", ["Jalapeño"]),
        ("JALAPEÑO", ["Jalapeño"]),
        ("pak choi", ["Pak-choi"]),
        ("choi", ["Pak-choi"]),
        ("cherry", ["Cherry tomatoes", "Cherry radish"]),
        ("ch to", ["Cherry tomatoes"]),
        ("tomatoes cherry", []),
        ("omatoes", []),
        ("-", []),
        ("  ", []),
    ],
)
def test_the_start_of_a_word_is_enough(typed, found):
    assert [bed.label for bed in find(BEDS, typed)] == found


def test_an_exact_name_is_the_only_answer():
    assert [bed.label for bed in find(BEDS, "basil")] == ["Basil"]


def test_nothing_typed_means_every_bed():
    assert find(BEDS, "") == BEDS


def test_suggestions_are_labels_as_they_are_written():
    assert suggest(BEDS, "halapeno") == ["Jalapeño"]


def test_no_suggestion_if_nothing_is_close():
    assert not_found(BEDS, "xyz") == "there is no bed xyz"
