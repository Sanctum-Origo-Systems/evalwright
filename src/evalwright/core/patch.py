"""Reads the output of ``git diff``: the files it names, and the lines it shows of the new ones.

git writes the names of a file in up to four places, always in the same way. So the first place
decides, and the others must hold exactly what git would write there. A patch that isn't what git
writes is refused, never guessed at.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from io import BytesIO

_DIFF = re.compile(rb"diff --git (?P<names>.+)")
_ADDED = re.compile(rb"new file mode [0-7]{6}")
_DELETED = re.compile(rb"deleted file mode [0-7]{6}")
_OLD_MODE = re.compile(rb"old mode [0-7]{6}")
_NEW_MODE = re.compile(rb"new mode [0-7]{6}")
_SIMILARITY = re.compile(rb"similarity index (?P<percent>[0-9]{1,3})%")
_RENAME_FROM = re.compile(rb"rename from (?P<name>.+)")
_RENAME_TO = re.compile(rb"rename to (?P<name>.+)")
_INDEX = re.compile(rb"index (?P<old>[0-9a-f]+)\.\.(?P<new>[0-9a-f]+)(?: [0-7]{6})?")
_HUNK = re.compile(
    rb"@@ -(?P<old>[0-9]{1,10})(?:,(?P<old_count>[0-9]{1,10}))?"
    rb" \+(?P<new>[0-9]{1,10})(?:,(?P<new_count>[0-9]{1,10}))? @@(?: .*)?"
)
_NO_NEWLINE = b"\\ No newline at end of file"
_NO_FILE = b"/dev/null"
# The IDs of an empty file, with SHA-1 and with SHA-256. git shortens them.
_EMPTY_BLOBS = (
    b"e69de29bb2d1d6434b8b29ae775ad8c2e48c5391",
    b"473a0f4c3be8a93681a267e3b1e9a7dcda1185436fe141f7749120a303721813",
)

# git puts a path with any of the excluded bytes in quotes.
_PLAIN = re.compile(rb'[^\x00-\x1f\x7f"\\]+')
_QUOTED = re.compile(rb'"(?P<text>(?:[^\x00-\x1f\x7f"\\]|\\(?:[abtnvfr"\\]|[0-3][0-7]{2}))++)"')
_ESCAPE = re.compile(rb"\\(?:(?P<octal>[0-7]{3})|(?P<letter>.))")
_LETTERS = dict(zip(b'abtnvfr"\\', b'\a\b\t\n\v\f\r"\\', strict=True))


class PatchError(Exception):
    """A patch that isn't what ``git diff`` writes. It holds a line number and no content."""

    def __init__(self, line: int, reason: str) -> None:
        super().__init__(line, reason)
        self.line = line
        self.reason = reason

    def __str__(self) -> str:
        return f"line {self.line} of the patch: {self.reason}"


@dataclass(frozen=True)
class FilePatch:
    """One file of a patch. One that changed its type, as to a symlink, is two: old and new."""

    old_path: str | None  # None for an added file
    new_path: str | None  # None for a deleted file
    binary: bool  # git showed it without lines
    new_lines: Mapping[int, bytes]  # every added and context line, by its number in the new file


class _Lines:
    """The lines of a patch, each read once. ``line`` is the current one, or None at the end."""

    def __init__(self, data: bytes) -> None:
        self._data = BytesIO(data)
        self.number = 0
        self.line: bytes | None = None
        self.advance()

    def advance(self) -> None:
        line = self._data.readline()
        self.number += 1
        if line and not line.endswith(b"\n"):
            raise self.error("the line is cut off")
        self.line = line[:-1] if line else None

    def accept(self, pattern: re.Pattern[bytes]) -> re.Match[bytes] | None:
        """Go past the current line if all of it matches ``pattern``."""
        match = None if self.line is None else pattern.fullmatch(self.line)
        if match is not None:
            self.advance()
        return match

    def expect(self, pattern: re.Pattern[bytes], what: str) -> re.Match[bytes]:
        match = self.accept(pattern)
        if match is None:
            raise self.error(f"expected {what}")
        return match

    def error(self, reason: str) -> PatchError:
        return PatchError(self.number, reason)


def parse_patch(data: bytes) -> tuple[FilePatch, ...]:
    """The files of ``data``, the output of ``git diff``, in its order.

    Anything git doesn't write there raises ``PatchError``.
    """
    lines = _Lines(data)
    files: list[FilePatch] = []
    new_paths: set[str] = set()
    while lines.line is not None:
        start = lines.number
        file = _file(lines)
        if file.new_path is not None:
            if file.new_path in new_paths:
                raise PatchError(start, "a second file has the same new path")
            new_paths.add(file.new_path)
        files.append(file)
    return tuple(files)


def _file(lines: _Lines) -> FilePatch:
    start = lines.number
    names = lines.expect(_DIFF, "the start of a file or a hunk")["names"]
    added = lines.accept(_ADDED) is not None
    deleted = not added and lines.accept(_DELETED) is not None
    changed_mode = renamed = altered = False
    if not added and not deleted:
        changed_mode = lines.accept(_OLD_MODE) is not None
        if changed_mode:
            lines.expect(_NEW_MODE, "the new mode")
        similarity = lines.accept(_SIMILARITY)
        renamed = similarity is not None
        altered = similarity is not None and similarity["percent"] != b"100"
    if renamed:
        old_name = _prefixed(b"a/", lines.expect(_RENAME_FROM, "the old name")["name"])
        new_name = _prefixed(b"b/", lines.expect(_RENAME_TO, "the new name")["name"])
    else:
        # Both names are the same, so the space between them is in the middle.
        middle = len(names) // 2
        old_name, new_name = names[:middle], names[middle + 1 :]
    old_path, new_path = _path(b"a/", old_name, start), _path(b"b/", new_name, start)
    if names != old_name + b" " + new_name or (not renamed and old_path != new_path):
        raise PatchError(start, "the names of the file don't agree")

    if added:
        old_path, old_name = None, _NO_FILE
    if deleted:
        new_path, new_name = None, _NO_FILE
    index_at = lines.number
    index = lines.accept(_INDEX)
    binary = lines.line == b"Binary files " + old_name + b" and " + new_name + b" differ"
    new_lines: dict[int, bytes] = {}
    if binary:
        lines.advance()
    elif lines.line == _marked(b"--- ", old_name):
        lines.advance()
        if lines.line != _marked(b"+++ ", new_name):
            raise lines.error("expected +++ and the new name of the file")
        lines.advance()
        new_lines = _hunks(lines, added=added, deleted=deleted)
    elif added or deleted:
        # Only an empty file, a mode and a name can change without a line to show.
        if index is not None and not _is_empty(index["old" if deleted else "new"]):
            raise lines.error("expected the lines of the file")
    elif index is not None or not (changed_mode or renamed):
        raise lines.error("expected the change of the file")
    if index is None and (added or deleted or altered):
        raise PatchError(index_at, "expected the index line of the file")
    return FilePatch(old_path, new_path, binary, new_lines)


def _hunks(lines: _Lines, *, added: bool, deleted: bool) -> dict[int, bytes]:
    """The new side of every hunk of one file."""
    found: dict[int, bytes] = {}
    old_end = new_end = 1  # the first line after the hunks so far
    ended = False  # a hunk so far showed the end of the file
    start = lines.number
    header = lines.expect(_HUNK, "a hunk")
    while header is not None:
        old_count, new_count = _count(header["old_count"]), _count(header["new_count"])
        # A side without lines names the line before it.
        old_at = int(header["old"]) + (old_count == 0)
        new_at = int(header["new"]) + (new_count == 0)
        # Nothing changed between two hunks, so as many lines lie there on both sides.
        if (
            ended
            or old_at < old_end
            or new_at - new_end != old_at - old_end
            or old_count == new_count == 0
            or (added and old_count)
            or (deleted and new_count)
        ):
            raise PatchError(start, "the hunk can't be in this place")
        old_end, new_end = old_at + old_count, new_at + new_count
        ended = _hunk(lines, old_count, new_at, new_count, found)
        start = lines.number
        header = lines.accept(_HUNK)
    return found


def _hunk(
    lines: _Lines, old_left: int, new_at: int, new_left: int, found: dict[int, bytes]
) -> bool:
    """Read as many lines as the header says, and add those of the new side to ``found``.

    True if the hunk shows that the file ends there, on either side, without a newline.
    """
    ended = False
    kind = b""
    while old_left or new_left:
        line = lines.line
        if line is None:
            raise lines.error("the hunk is cut off")
        if line == _NO_NEWLINE:
            # It says that the line before it is the last one of its side.
            if (kind, old_left) != (b"-", 0) and (kind, new_left) != (b"+", 0):
                raise lines.error("the end of the file can't be here")
            ended = True
        elif line[:1] not in (b" ", b"+", b"-"):
            raise lines.error("the hunk is cut off")
        kind = line[:1]
        old_left -= kind in b" -"
        new_left -= kind in b" +"
        if old_left < 0 or new_left < 0:
            raise lines.error("the hunk has too many lines")
        if kind in b" +":
            found[new_at] = line[1:]
            new_at += 1
        lines.advance()
    if lines.line == _NO_NEWLINE:
        ended = True
        lines.advance()
    return ended


def _is_empty(blob: bytes) -> bool:
    """Whether ``blob``, an ID as git shortened it, is that of an empty file."""
    return any(empty.startswith(blob) for empty in _EMPTY_BLOBS)


def _count(digits: bytes | None) -> int:
    return 1 if digits is None else int(digits)


def _marked(mark: bytes, name: bytes) -> bytes:
    """The line with ``mark`` and ``name``. git ends it with a tab if the name holds a space."""
    return mark + name + (b"\t" if b" " in name else b"")


def _prefixed(prefix: bytes, name: bytes) -> bytes:
    """``name`` as git writes it with ``prefix``, which goes inside the quotes."""
    return b'"' + prefix + name[1:] if name.startswith(b'"') else prefix + name


def _path(prefix: bytes, name: bytes, number: int) -> str:
    """The path that ``name`` stands for, without its quotes and ``prefix``."""
    quoted = _QUOTED.fullmatch(name)
    if quoted is not None:
        name = _ESCAPE.sub(_unescaped, quoted["text"])
    elif _PLAIN.fullmatch(name) is None:
        raise PatchError(number, "a path can't be read")
    path = name.removeprefix(prefix)
    if path in (b"", name) or b"\0" in path:
        raise PatchError(number, "a path can't be read")
    try:
        return path.decode("utf-8")
    except UnicodeDecodeError:
        raise PatchError(number, "a path isn't UTF-8") from None


def _unescaped(escape: re.Match[bytes]) -> bytes:
    octal = escape["octal"]
    return bytes([_LETTERS[escape["letter"][0]] if octal is None else int(octal, 8)])
