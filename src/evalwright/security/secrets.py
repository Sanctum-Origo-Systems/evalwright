"""The one secret scanner: known token shapes and the values of configured secrets.

See SPEC.md#layout-and-dependencies. The caller looks up the values: nothing here reads the
environment.
"""

import re
from collections.abc import Iterable, Iterator, Mapping
from types import MappingProxyType

# Right after an escape sequence: `\n`, `\x0a`, `\u000a` or `%0A`. Its last character is not part
# of a word, so a token can start there.
_AFTER_ESCAPE = (
    r"(?<=\\[A-Za-z0-9])|(?<=\\x[0-9A-Fa-f]{2})|(?<=\\u[0-9A-Fa-f]{4})|(?<=%[0-9A-Fa-f]{2})"
)

# A shape has a left boundary only where its prefix can end an ordinary word, as in `task-`.
# A shape that has to match text before the token names the token's own part `token`.
TOKEN_SHAPES: Mapping[str, re.Pattern[str]] = MappingProxyType(
    {
        "github": re.compile(r"gh[oprsu]_[A-Za-z0-9]{36,}"),
        "github-fine-grained": re.compile(r"github_pat_[A-Za-z0-9_]{36,}"),
        "gitlab": re.compile(
            r"gl(?:pat|oas|dt|rt|rtr|cbt|ptt|ft|imt|agent|soat|ffct)-[A-Za-z0-9_-]{20,}"
            r"(?:\.[0-9a-z]{2}\.[0-9a-z]{7,})?"
        ),
        "anthropic": re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),
        "openai": re.compile(
            r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}"
            rf"|(?:(?<![A-Za-z0-9])|{_AFTER_ESCAPE})sk-[A-Za-z0-9]{{32,}}"
        ),
        "aws-access-key-id": re.compile(
            rf"(?:(?<![A-Z0-9])|{_AFTER_ESCAPE})(?:AKIA|ASIA)[A-Z0-9]{{16}}(?![A-Z0-9])"
        ),
        "google-api-key": re.compile(r"AIza[A-Za-z0-9_-]{35,}"),
        "google-oauth": re.compile(r"ya29\.(?:[a-z]\.)?[A-Za-z0-9_-]{20,}"),
        "slack": re.compile(r"(?:xox[abceoprs]|xapp)-[A-Za-z0-9-]{10,}"),
        "stripe": re.compile(r"[rs]k_(?:live|test)_[A-Za-z0-9]{16,}"),
        "npm": re.compile(r"npm_[A-Za-z0-9]{36,}"),
        "pypi": re.compile(r"pypi-AgE[A-Za-z0-9_-]{50,}"),
        "hugging-face": re.compile(r"hf_[A-Za-z0-9]{30,}"),
        # Tried once for each run of token characters, from the first `eyJ` in it. Trying every
        # `eyJ` would scan the rest of the run each time, which is quadratic. The atomic group
        # keeps a failed try from going on to a later `eyJ`.
        "jwt": re.compile(
            r"(?<![A-Za-z0-9_-])(?>[A-Za-z0-9_-]*?(?=eyJ))"
            r"(?P<token>eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+)"
        ),
        # The whole block. One without its end line runs to the end of the text.
        "private-key": re.compile(
            r"-----BEGIN (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----[\s\S]*?"
            r"(?:-----END (?:[A-Z0-9]+ ){0,3}PRIVATE KEY(?: BLOCK)?-----|\Z)"
        ),
    }
)


def find_secrets(text: str, secret_values: Iterable[str] = ()) -> list[tuple[int, int]]:
    """The ``(start, end)`` of every secret in ``text``, in order.

    A secret is a match of a token shape or an occurrence of a non-empty value in
    ``secret_values``. Secrets that overlap are returned as one span, so spans never do.
    """
    spans = []
    for shape in TOKEN_SHAPES.values():
        token = "token" if "token" in shape.groupindex else 0
        spans.extend(match.span(token) for match in shape.finditer(text))
    for value in secret_values:
        spans.extend(_occurrences(text, value))
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _occurrences(text: str, value: str) -> Iterator[tuple[int, int]]:
    """Every occurrence of ``value``, also those that overlap each other."""
    if not value:
        return
    start = text.find(value)
    while start != -1:
        yield start, start + len(value)
        start = text.find(value, start + 1)
