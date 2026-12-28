"""A source driver for tests, served from memory. No network and no subprocess."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, FetchResult
from evalwright.drivers.base import Visibility


@dataclass(frozen=True)
class FakeSource:
    """Everything ``FakeDriver`` reports for one URL."""

    title: str
    body: str
    base: str
    head: str
    changed: tuple[str, ...]  # paths relative to files/
    diff: str  # patch text
    files: Mapping[str, str]  # path relative to files/ -> content
    visibility: Visibility


class FakeDriver:
    """Serves exactly the URLs in ``fixtures``, and logs in to exactly their hosts."""

    def __init__(self, fixtures: Mapping[str, FakeSource]) -> None:
        self._fixtures = fixtures

    def handles(self, url: str) -> bool:
        return url in self._fixtures

    def canonical(self, url: str) -> str:
        if not self.handles(url):
            raise ValueError("the fake driver has no fixture for this URL")
        return url

    def check_login(self, host: str) -> Check:
        ok = host in {urlsplit(url).hostname for url in self._fixtures}
        return Check(ok, "login", "" if ok else "add a fixture with a URL on this host")

    def probe(self, url: str) -> Check:
        ok = self.handles(url)
        return Check(ok, "probe", "" if ok else "add a fixture for this URL")

    def visibility(self, url: str) -> Visibility:
        return self._fixtures[url].visibility if self.handles(url) else "unknown"

    def fetch(self, url: str, dest: Path) -> FetchResult:
        probe = self.probe(url)
        if not probe.ok:
            raise EvalwrightError(
                ErrorCode.PREFLIGHT_FAILED,
                "the fake driver has no fixture for this URL",
                {"check": probe.name, "hint": probe.hint},
            )
        source = self._fixtures[url]
        result = FetchResult(dest / "meta.json", dest / "diff.patch", dest / "files")
        meta = {
            "schema": "meta.v1",
            "source": url,
            "title": source.title,
            "body": source.body,
            "base": source.base,
            "head": source.head,
            "changed": list(source.changed),
        }
        result.files.mkdir(parents=True)
        _write(result.meta, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        _write(result.diff, source.diff)
        for name, content in source.files.items():
            path = result.files / name
            path.parent.mkdir(parents=True, exist_ok=True)
            _write(path, content)
        return result


def _write(path: Path, text: str) -> None:
    """Write ``text`` as UTF-8 with its line endings unchanged."""
    path.write_bytes(text.encode("utf-8"))
