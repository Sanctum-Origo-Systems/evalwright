"""The source driver protocol of SPEC.md#core-types-and-protocols, and how a driver refuses."""

from pathlib import Path
from typing import Literal, NoReturn, Protocol

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, FetchResult

Visibility = Literal["public", "private", "unknown"]


class SourceDriver(Protocol):
    """Reads a PR or MR from one kind of source."""

    def handles(self, url: str) -> bool:
        """Whether this driver serves ``url``."""
        ...

    def canonical(self, url: str) -> str:
        """The one spelling of ``url``. Its own result comes back unchanged. Does no I/O.

        Raises ``ValueError``, whose message doesn't hold the URL, if ``handles`` refuses it.
        """
        ...

    def check_login(self, host: str) -> Check:
        """Whether the driver can log in to ``host``."""
        ...

    def probe(self, url: str) -> Check:
        """Whether the exact PR or MR at ``url`` can be read."""
        ...

    def visibility(self, url: str) -> Visibility:
        """Who can see the source, or ``unknown`` when the driver can't tell."""
        ...

    def fetch(self, url: str, dest: Path) -> FetchResult:
        """Write ``meta.json``, ``diff.patch`` and ``files/`` under ``dest``.

        Raises, and writes nothing, for a URL the driver doesn't serve.
        """
        ...


def refuse(check: str, hint: str) -> NoReturn:
    """Fail the check named ``check``. The hint must hold no text or file path from the source."""
    raise EvalwrightError(
        ErrorCode.PREFLIGHT_FAILED,
        "the source can't be served",
        {"check": check, "hint": hint},
    ) from None
