from src.text import days, plain


def test_plain_ignores_case_and_spaces():
    assert plain("  Cherry   Tomatoes ") == "cherry tomatoes"


def test_plain_ignores_accents_and_hyphens():
    assert plain("Jalapeño") == "jalapeno"
    assert plain("Pak-choi") == plain("pak choi")


def test_days_in_words():
    assert [days(count) for count in (0, 1, 5)] == ["today", "yesterday", "5 days ago"]
