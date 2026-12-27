"""The shared secret scanner."""

import pytest
from fake_tokens import FAKE_TOKENS

from evalwright.security.secrets import TOKEN_SHAPES, find_secrets

VALUE = "fictitious-value"


def _found(text: str, *secret_values: str) -> list[str]:
    return [text[start:end] for start, end in find_secrets(text, secret_values)]


def test_every_shape_has_a_fictitious_token():
    assert {shape for shape, _ in FAKE_TOKENS} == set(TOKEN_SHAPES)


@pytest.mark.parametrize(("shape", "token"), FAKE_TOKENS)
def test_a_token_is_matched_whole_by_its_own_shape(shape, token):
    match = TOKEN_SHAPES[shape].search(f"TOKEN='{token}' run")
    assert match is not None
    assert match.group() == token


@pytest.mark.parametrize(("shape", "token"), FAKE_TOKENS)
def test_a_token_is_found_once_and_without_its_surroundings(shape, token):
    assert _found(f"TOKEN='{token}' run") == [token]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "work/files/src/app.py",
        "git log --oneline 0123456789abcdef0123456789abcdef01234567",
        # Words that end like a token's prefix.
        "cat work/task-0123456789abcdef0123456789abcdef.json",
        "ls global-navigation-component-with-a-long-name",
        "echo " + "A" * 60 + "AK" + "IA" + "A" * 16,
        # Prefixes with nothing secret after them.
        "grep -rE 'ghp_|glpat-|sk-ant-|npm_|hf_|xoxb-' src",
        "pytest tests/test_github_pat_parser.py",
    ],
)
def test_ordinary_text_has_no_secret(text):
    assert find_secrets(text) == []


def test_a_private_key_without_its_end_line_runs_to_the_end_of_the_text():
    block = next(token for shape, token in FAKE_TOKENS if shape == "private-key")
    cut = block[: block.index("-----END")]
    assert _found(f"echo {cut}") == [cut]


def test_two_private_keys_are_two_secrets():
    block = next(token for shape, token in FAKE_TOKENS if shape == "private-key")
    assert _found(f"{block} and {block}") == [block, block]


def test_a_value_is_found_at_every_occurrence():
    assert find_secrets(f"{VALUE} {VALUE}", [VALUE]) == [(0, 16), (17, 33)]


def test_values_side_by_side_stay_separate():
    assert _found("onetwo", "two", "one") == ["one", "two"]


def test_a_value_is_literal_text_not_a_pattern():
    assert _found("a.c abc", "a.c") == ["a.c"]


def test_an_empty_value_is_ignored():
    assert find_secrets("work/files/src/app.py", [""]) == []


@pytest.mark.parametrize(
    ("text", "values", "secret"),
    [
        ("x abcdef y", ["abc", "abcdef"], "abcdef"),
        ("x abcdef y", ["abcdef", "abc"], "abcdef"),
        ("x abcdef y", ["cd", "abcdef"], "abcdef"),
        ("x abcdef y", ["abcd", "cdef"], "abcdef"),
        ("x ababa y", ["aba"], "ababa"),
    ],
)
def test_overlapping_values_are_one_secret(text, values, secret):
    assert _found(text, *values) == [secret]


def test_a_value_that_overlaps_a_token_is_one_secret_with_it():
    token = FAKE_TOKENS[0][1]
    assert _found(f"x{token}", f"x{token[:10]}") == [f"x{token}"]
