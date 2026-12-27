"""Redacted and truncated argument summaries."""

import ast
import inspect
import re

import pytest
from fake_tokens import FAKE_TOKENS

from evalwright.adapters import redact
from evalwright.adapters.redact import redact_args
from evalwright.security import secrets

VALUE = "fictitious-value"


@pytest.mark.parametrize("text", ["", "work/files/src/app.py", "x" * 200])
def test_text_within_the_limit_and_without_a_secret_is_unchanged(text):
    assert redact_args(text) == text


def test_text_over_the_limit_is_cut_to_its_first_200_characters():
    text = "x" * 199 + "yz"
    assert redact_args(text) == "x" * 199 + "y"


def test_the_limit_counts_characters_not_bytes():
    assert redact_args("\u00e9" * 250) == "\u00e9" * 200


def test_every_shape_is_covered_here():
    assert {shape for shape, _ in FAKE_TOKENS} == set(secrets.TOKEN_SHAPES)


@pytest.mark.parametrize(("shape", "token"), FAKE_TOKENS)
def test_a_token_is_replaced_and_the_text_around_it_kept(shape, token):
    command = f"curl -H 'X-Token: {token}' https://example.com"
    assert redact_args(command) == "curl -H 'X-Token: [REDACTED]' https://example.com"


def test_a_secret_value_is_replaced_at_every_occurrence():
    text = f"login {VALUE} --again={VALUE}"
    assert redact_args(text) == text
    assert redact_args(text, [VALUE]) == "login [REDACTED] --again=[REDACTED]"


def test_an_empty_secret_value_changes_nothing():
    assert redact_args("work/files/src/app.py", [""]) == "work/files/src/app.py"


def test_secret_values_may_be_any_iterable():
    assert redact_args("one two", (value for value in ["one", "two"])) == "[REDACTED] [REDACTED]"


@pytest.mark.parametrize("values", [["fict", VALUE], [VALUE, "fict"]])
def test_no_part_of_a_value_is_left_when_another_is_its_prefix(values):
    assert redact_args(f"login {VALUE} now", values) == "login [REDACTED] now"


@pytest.mark.parametrize("secret", [VALUE, FAKE_TOKENS[0][1]], ids=["value", "token"])
@pytest.mark.parametrize("before_cut", [1, 5, 10, 15])
def test_no_fragment_of_a_secret_is_left_at_the_cut(secret, before_cut):
    padding = "." * (200 - before_cut)
    result = redact_args(f"{padding}{secret} tail", [VALUE])
    assert result == f"{padding}[REDACTED] tail"[:200]


def test_the_shared_scanner_decides_what_a_token_is(monkeypatch):
    text = "run made-up-shape-42 now"
    assert redact_args(text) == text
    monkeypatch.setattr(secrets, "TOKEN_SHAPES", {"new": re.compile(r"made-up-shape-[0-9]+")})
    assert redact_args(text) == "run [REDACTED] now"


def test_the_adapter_has_no_regular_expressions():
    imported = set()
    for node in ast.walk(ast.parse(inspect.getsource(redact))):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    assert imported == {"collections.abc", "evalwright.security.secrets"}
