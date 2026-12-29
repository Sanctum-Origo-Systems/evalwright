"""Trajectory-safe argument summaries (SPEC.md#trajectory-format)."""

from collections.abc import Iterable

from evalwright.security.secrets import find_secrets

REDACTED = "[REDACTED]"
MAX_ARGS_CHARS = 200


def redact_args(text: str, secret_values: Iterable[str] = ()) -> str:
    """What ``redact`` returns, cut to 200 characters.

    The cut comes last, because a secret cut in half would no longer be recognized.
    """
    return redact(text, secret_values)[:MAX_ARGS_CHARS]


def redact(text: str, secret_values: Iterable[str] = ()) -> str:
    """``text`` with each secret replaced by ``[REDACTED]``.

    ``secret_values`` holds the values of the configured secret environment variables.
    """
    parts = []
    kept_to = 0
    for start, end in find_secrets(text, secret_values):
        parts += [text[kept_to:start], REDACTED]
        kept_to = end
    parts.append(text[kept_to:])
    return "".join(parts)
