"""The shared secret scanner."""

import time

import pytest
from fake_tokens import FAKE_TOKENS, TOKEN_PREFIXES

from evalwright.security.secrets import TOKEN_SHAPES, find_secrets

VALUE = "fictitious-value"
JWT = next(token for shape, token in FAKE_TOKENS if shape == "jwt")

# What can stand right before a token: escape sequences as they are typed, then real characters.
BEFORE_A_TOKEN = [
    *(r"\n", r"\t", r"\r", r"\0", r"\N"),
    *(r"\x0a", r"\x0A", r"\u000a", r"\u000A"),
    *("%0a", "%0A", "%3d", "%3D"),
    *("\n", "=", '"', "'"),
]


def _found(text: str, *secret_values: str) -> list[str]:
    return [text[start:end] for start, end in find_secrets(text, secret_values)]


def test_every_shape_has_a_fictitious_token():
    assert {shape for shape, _ in FAKE_TOKENS} == set(TOKEN_SHAPES)


def test_every_shape_has_a_prefix():
    assert {shape for shape, _ in TOKEN_PREFIXES} == set(TOKEN_SHAPES)


@pytest.mark.parametrize(("shape", "token"), FAKE_TOKENS)
def test_a_token_is_matched_whole_by_its_own_shape(shape, token):
    match = TOKEN_SHAPES[shape].search(f"TOKEN='{token}' run")
    assert match is not None
    assert match.group() == token


@pytest.mark.parametrize(("shape", "token"), FAKE_TOKENS)
def test_a_token_is_found_once_and_without_its_surroundings(shape, token):
    assert _found(f"TOKEN='{token}' run") == [token]


@pytest.mark.parametrize("before", BEFORE_A_TOKEN)
@pytest.mark.parametrize(("shape", "token"), FAKE_TOKENS)
def test_a_token_is_found_right_after_an_escape_or_a_delimiter(shape, token, before):
    assert _found(f"printf 'one{before}{token}'") == [token]


def test_a_jwt_is_found_right_after_a_word():
    assert _found(f"session_{JWT}") == [JWT]


def test_a_jwt_with_a_long_payload_is_found_whole():
    header, payload, signature = JWT.split(".")
    token = ".".join([header, payload + "A" * 11_000, signature])  # 8 KB before base64
    assert _found(f"echo {token} run") == [token]


def _seconds(text: str) -> float:
    """The least CPU time of a few scans: other work on the machine can only add to it."""
    times = []
    for _ in range(3):
        start = time.process_time()
        find_secrets(text)
        times.append(time.process_time() - start)
    return min(times)


@pytest.mark.parametrize(
    ("prefix", "joint"),
    [
        *((prefix, "") for _, prefix in TOKEN_PREFIXES),
        # Two of a JWT's three parts, both made of its prefix.
        ("eyJ", "."),
    ],
)
def test_the_time_grows_in_proportion_to_the_length(prefix, joint):
    def hostile(size: int) -> str:
        half = prefix * (size // 2 // len(prefix))
        return half + joint + half

    # Four times the text: linear takes about 4 times as long, quadratic about 16 times.
    assert _seconds(hostile(400_000)) < 8 * _seconds(hostile(100_000))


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
