"""The source driver protocol of SPEC.md#core-types-and-protocols."""

from pathlib import Path
from typing import Literal, Protocol

from evalwright.core.types import Check, FetchResult

Visibility = Literal["public", "private", "unknown"]


class SourceDriver(Protocol):
    """Reads a PR or MR from one kind of source."""

    def handles(self, url: str) -> bool:
        """Whether this driver serves ``url``."""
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
