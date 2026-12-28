from src.greet import first_word, format_greeting


def test_greets_the_fox():
    assert format_greeting("fox", "Hello there") == (
        "Hello Quick fox! The quick brown fox jumps over the lazy dog."
    )


def test_first_word_of_an_empty_sentence_is_empty():
    assert first_word("") == ""
