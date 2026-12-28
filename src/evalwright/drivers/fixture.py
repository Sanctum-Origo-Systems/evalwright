"""The source driver for the fixture suite of SPEC.md#fixture-folders-and-the-manifest.

It serves ``fixture://<name>`` from the folder ``<name>`` under a root, once every file in that
folder matches the root's ``manifest.json``. It reads local files only.
"""

import errno
import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import NamedTuple, NoReturn

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Check, FetchResult
from evalwright.drivers.base import Visibility

_URL = re.compile(r"fixture://([a-z0-9-]+)")
_CHECK = "fixture_manifest"  # data.check in SPEC.md


class _File(NamedTuple):
    content: bytes
    sha256: str  # from the manifest


class FixtureDriver:
    """Serves the fixture folders directly under ``root``.

    With ``installed``, bytecode that the manifest doesn't list is ignored and never copied: an
    installer such as pip compiles every ``.py`` file of a package, the fixture's too.
    """

    def __init__(self, root: Path, *, installed: bool = False) -> None:
        self._root = root
        self._installed = installed

    def handles(self, url: str) -> bool:
        """Whether ``url`` names a fixture. ``probe`` tells whether that fixture exists."""
        return _URL.fullmatch(url) is not None

    def canonical(self, url: str) -> str:
        """``url`` itself, because a fixture has only one spelling."""
        if not self.handles(url):
            raise ValueError("the URL isn't of the form fixture://<name>")
        return url

    def check_login(self, host: str) -> Check:
        """Always ok: a fixture needs no login."""
        return Check(True, "login", "")

    def probe(self, url: str) -> Check:
        try:
            self._read(url)
        except EvalwrightError as error:
            return Check(False, _CHECK, error.data["hint"])
        return Check(True, _CHECK, "")

    def visibility(self, url: str) -> Visibility:
        return "public" if self.handles(url) else "unknown"

    def fetch(self, url: str, dest: Path) -> FetchResult:
        """Copy the fixture into ``dest``, without its answer key.

        Raises ``PREFLIGHT_FAILED``, and writes nothing, for a fixture that ``probe`` refuses.
        Raises it too for a written file that doesn't match the manifest.
        """
        sources = self._read(url)
        result = FetchResult(dest / "meta.json", dest / "diff.patch", dest / "files")
        result.files.mkdir(parents=True)
        for name, source in sources.items():
            if name == "pr.json":
                target = result.meta
            elif name == "diff.patch" or name.startswith("files/"):
                target = dest / name
            else:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.content)
            if _sha256(target.read_bytes()) != source.sha256:
                _refuse(f"the copy of {name} doesn't match manifest.json")
        return result

    def _read(self, url: str) -> dict[str, _File]:
        """Every file of the fixture by its path in the folder, checked against the manifest."""
        match = _URL.fullmatch(url)
        if match is None:
            _refuse("use a URL of the form fixture://<name>")
        fixture = match[1]
        folder = self._root / fixture
        try:
            is_folder = stat.S_ISDIR(folder.lstat().st_mode)
        except PermissionError:
            _refuse(f"the fixture folder {fixture} can't be read")
        except OSError:  # missing, or a name too long for any folder
            is_folder = False
        if not is_folder:
            _refuse(f"there is no fixture folder named {fixture}")
        prefix = f"{fixture}/"
        listed = {
            path.removeprefix(prefix): sha256
            for path, sha256 in self._manifest().items()
            if path.startswith(prefix)
        }
        found = _walk(folder)
        if self._installed:
            found = {
                name: path
                for name, path in found.items()
                if name in listed or not _is_bytecode(path)
            }
        for name in sorted(listed.keys() | found.keys() | {"pr.json", "diff.patch"}):
            if name not in found:
                _refuse(f"{prefix}{name} is missing")
            if name not in listed:
                _refuse(f"{prefix}{name} isn't listed in manifest.json")
        files = {
            name: _File(_read_regular(path, f"{prefix}{name}"), listed[name])
            for name, path in found.items()
        }
        for name, file in files.items():
            if _sha256(file.content) != file.sha256:
                _refuse(f"{prefix}{name} doesn't match its sha256 in manifest.json")
        return files

    def _manifest(self) -> dict[str, str]:
        content = _read_regular(self._root / "manifest.json", "manifest.json")
        try:
            manifest = json.loads(content.decode("utf-8"))
        except ValueError:
            _refuse("manifest.json isn't valid JSON")
        except RecursionError:
            _refuse("manifest.json is nested too deeply")
        if (
            not isinstance(manifest, dict)
            or manifest.keys() != {"schema", "files"}
            or manifest["schema"] != "manifest.v1"
            or not isinstance(manifest["files"], dict)
        ):
            _refuse("manifest.json isn't in the manifest.v1 shape")
        return manifest["files"]


def _is_bytecode(path: Path) -> bool:
    return path.suffix == ".pyc" and path.parent.name == "__pycache__"


def _walk(folder: Path, parent: str = "") -> dict[str, Path]:
    """The regular files under ``folder`` by relative path. Follows no symlink.

    Refuses every entry a fixture may not hold: anything but a file or folder, a ``.git``, and
    an ``expected.json`` below the fixture's top level, where ``fetch`` would copy it.
    """
    files: dict[str, Path] = {}
    try:
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda entry: entry.name):
                name = parent + entry.name
                if entry.name.casefold() == ".git" or (parent and entry.name == "expected.json"):
                    _refuse(f"{name} may not be in a fixture")
                if entry.is_dir(follow_symlinks=False):
                    files |= _walk(Path(entry.path), f"{name}/")
                elif entry.is_file(follow_symlinks=False):
                    files[name] = Path(entry.path)
                else:
                    _refuse(f"{name} isn't a regular file or folder")
    except OSError:
        _refuse(f"{parent.removesuffix('/') or 'the fixture folder'} can't be read")
    return files


def _read_regular(path: Path, name: str) -> bytes:
    """The content of ``path``, which hints call ``name``.

    Refuses anything but a regular file. Follows no symlink and doesn't wait on a FIFO.
    """

    def opener(file: str, flags: int) -> int:
        return os.open(file, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        with open(path, "rb", opener=opener) as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                _refuse(f"{name} isn't a regular file")
            return file.read()
    except FileNotFoundError:
        _refuse(f"{name} is missing")
    except OSError as error:
        if error.errno == errno.ELOOP:  # O_NOFOLLOW met a symlink
            _refuse(f"{name} isn't a regular file")
        _refuse(f"{name} can't be read")


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _refuse(hint: str) -> NoReturn:
    """Fail with a one-line hint that may name a file but never holds any of its content."""
    raise EvalwrightError(
        ErrorCode.PREFLIGHT_FAILED,
        "the fixture can't be served",
        {"check": _CHECK, "hint": " ".join(hint.splitlines())},  # a file name may hold a newline
    ) from None
