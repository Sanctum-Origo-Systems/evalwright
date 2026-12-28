"""``parse_patch`` on written-out patches, on a fixture and on what git itself writes."""

import hashlib
import os
import subprocess
from io import BytesIO
from pathlib import Path

import pytest

from evalwright.core import patch
from evalwright.core.patch import FilePatch, PatchError, parse_patch

FIXTURE = Path(__file__).resolve().parents[2] / "evals" / "fixtures" / "mr-none-check"
MARKER = b"brown-fox"  # stands for content, which no message may hold


def _patch(*lines: bytes) -> bytes:
    return b"".join(line + b"\n" for line in lines)


def _changed(*lines: bytes, name: bytes = b"x.txt") -> bytes:
    """A patch of the one file ``name``, with ``lines`` as its hunks."""
    return _patch(
        b"diff --git a/%b b/%b" % (name, name),
        b"index 1111111..2222222 100644",
        b"--- a/" + name,
        b"+++ b/" + name,
        *lines,
    )


# Written-out patches


def test_an_empty_patch_has_no_files():
    assert parse_patch(b"") == ()


def test_a_changed_file_with_two_hunks():
    data = _changed(
        b"@@ -1,3 +1,4 @@",
        b" one",
        b"-two",
        b"+zwei",
        b"+drei",
        b" three",
        b"@@ -10,2 +11,2 @@ def lazy_dog():",
        b" ten",
        b"-eleven",
        b"+elf",
    )
    lines = {1: b"one", 2: b"zwei", 3: b"drei", 4: b"three", 11: b"ten", 12: b"elf"}
    assert parse_patch(data) == (FilePatch("x.txt", "x.txt", False, lines),)


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"new file mode 100644",
                b"index 0000000..1111111",
                b"--- /dev/null",
                b"+++ b/x",
                b"@@ -0,0 +1,2 @@",
                b"+one",
                b"+two",
            ),
            FilePatch(None, "x", False, {1: b"one", 2: b"two"}),
            id="added",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"deleted file mode 100644",
                b"index 1111111..0000000",
                b"--- a/x",
                b"+++ /dev/null",
                b"@@ -1,2 +0,0 @@",
                b"-one",
                b"-two",
            ),
            FilePatch("x", None, False, {}),
            id="deleted",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"new file mode 100644",
                b"index 0000000..e69de29",
            ),
            FilePatch(None, "x", False, {}),
            id="added-empty",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"deleted file mode 100644",
                b"index e69de29..0000000",
            ),
            FilePatch("x", None, False, {}),
            id="deleted-empty",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"old mode 100644",
                b"new mode 100755",
            ),
            FilePatch("x", "x", False, {}),
            id="mode",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"old mode 100644",
                b"new mode 100755",
                b"index 1111111..2222222",
                b"--- a/x",
                b"+++ b/x",
                b"@@ -1 +1 @@",
                b"-one",
                b"+two",
            ),
            FilePatch("x", "x", False, {1: b"two"}),
            id="mode-and-lines",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/dir/y",
                b"similarity index 100%",
                b"rename from x",
                b"rename to dir/y",
            ),
            FilePatch("x", "dir/y", False, {}),
            id="rename",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/y",
                b"old mode 100644",
                b"new mode 100755",
                b"similarity index 90%",
                b"rename from x",
                b"rename to y",
                b"index 1111111..2222222",
                b"--- a/x",
                b"+++ b/y",
                b"@@ -4 +4 @@",
                b"-one",
                b"+two",
            ),
            FilePatch("x", "y", False, {4: b"two"}),
            id="rename-mode-and-lines",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"index 1111111..2222222 100644",
                b"Binary files a/x and b/x differ",
            ),
            FilePatch("x", "x", True, {}),
            id="binary",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"new file mode 100644",
                b"index 0000000..1111111",
                b"Binary files /dev/null and b/x differ",
            ),
            FilePatch(None, "x", True, {}),
            id="binary-added",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/x",
                b"deleted file mode 100644",
                b"index 1111111..0000000",
                b"Binary files a/x and /dev/null differ",
            ),
            FilePatch("x", None, True, {}),
            id="binary-deleted",
        ),
        pytest.param(
            _patch(
                b"diff --git a/x b/y",
                b"similarity index 90%",
                b"rename from x",
                b"rename to y",
                b"index 1111111..2222222 100644",
                b"Binary files a/x and b/y differ",
            ),
            FilePatch("x", "y", True, {}),
            id="binary-renamed",
        ),
    ],
)
def test_each_kind_of_change(data, expected):
    # A second file after it shows that the first one ends where it should.
    after = _changed(b"@@ -1 +1 @@", b"-a", b"+b", name=b"after")
    assert parse_patch(data) == (expected,)
    assert parse_patch(data + after) == (expected, FilePatch("after", "after", False, {1: b"b"}))


def test_a_file_that_became_a_symlink_is_a_deletion_and_an_addition():
    data = _patch(
        b"diff --git a/x b/x",
        b"deleted file mode 100644",
        b"index 1111111..0000000",
        b"--- a/x",
        b"+++ /dev/null",
        b"@@ -1 +0,0 @@",
        b"-one",
        b"diff --git a/x b/x",
        b"new file mode 120000",
        b"index 0000000..2222222",
        b"--- /dev/null",
        b"+++ b/x",
        b"@@ -0,0 +1 @@",
        b"+target",
        b"\\ No newline at end of file",
    )
    assert parse_patch(data) == (
        FilePatch("x", None, False, {}),
        FilePatch(None, "x", False, {1: b"target"}),
    )


def test_lines_that_look_like_headers_are_lines():
    data = _changed(
        b"@@ -1,4 +1,4 @@",
        b"--- x",
        b"-diff --git a/y b/y",
        b"+++ x",
        b"+@@ -1 +1 @@",
        b" \\ No newline at end of file",
        b" @@ -1 +1 @@",
    )
    lines = {1: b"++ x", 2: b"@@ -1 +1 @@", 3: b"\\ No newline at end of file", 4: b"@@ -1 +1 @@"}
    assert parse_patch(data) == (FilePatch("x.txt", "x.txt", False, lines),)


def test_only_the_line_feed_is_no_part_of_a_line():
    data = _changed(b"@@ -0,0 +1,5 @@", b"+a\r", b"+\r", b"+", b"+\xff\x00", b"+a\rb\x0b\x0c\x85")
    assert parse_patch(data)[0].new_lines == {
        1: b"a\r",
        2: b"\r",
        3: b"",
        4: b"\xff\x00",
        5: b"a\rb\x0b\x0c\x85",
    }


@pytest.mark.parametrize(
    ("hunk", "lines"),
    [
        ([b"@@ -1 +1 @@", b"-a", b"\\ No newline at end of file", b"+b"], {1: b"b"}),
        ([b"@@ -1 +1 @@", b"-a", b"+b", b"\\ No newline at end of file"], {1: b"b"}),
        (
            [
                b"@@ -1 +1,2 @@",
                b"-a",
                b"\\ No newline at end of file",
                b"+a",
                b"+b",
                b"\\ No newline at end of file",
            ],
            {1: b"a", 2: b"b"},
        ),
        ([b"@@ -0,0 +1 @@", b"+b", b"\\ No newline at end of file"], {1: b"b"}),
        (
            [b"@@ -1,2 +1 @@", b"-a", b" b", b"\\ No newline at end of file"],
            {1: b"b"},
        ),
    ],
)
def test_a_missing_newline_at_the_end_is_no_line(hunk, lines):
    assert parse_patch(_changed(*hunk))[0].new_lines == lines


def test_hunks_without_context_count_from_the_line_before():
    data = _changed(b"@@ -2,2 +1,0 @@", b"-b", b"-c", b"@@ -4,0 +3,2 @@", b"+e", b"+f")
    assert parse_patch(data)[0].new_lines == {3: b"e", 4: b"f"}


@pytest.mark.parametrize("algorithm", ["sha1", "sha256"])
@pytest.mark.parametrize("length", [4, 7, None])
def test_an_empty_file_is_known_by_its_id(algorithm, length):
    blob = hashlib.new(algorithm, b"blob 0\0", usedforsecurity=False).hexdigest()[:length].encode()
    none = b"0" * len(blob)
    start = b"diff --git a/x b/x"
    added = _patch(start, b"new file mode 100644", b"index %b..%b" % (none, blob))
    deleted = _patch(start, b"deleted file mode 100644", b"index %b..%b" % (blob, none))
    assert parse_patch(added) == (FilePatch(None, "x", False, {}),)
    assert parse_patch(deleted) == (FilePatch("x", None, False, {}),)


def test_a_renamed_file_whose_lines_only_changed_places():
    data = _patch(
        b"diff --git a/x b/y",
        b"similarity index 100%",
        b"rename from x",
        b"rename to y",
        b"index 1111111..2222222 100644",
        b"--- a/x",
        b"+++ b/y",
        b"@@ -1,2 +1,2 @@",
        b"-one",
        b" two",
        b"+one",
    )
    assert parse_patch(data) == (FilePatch("x", "y", False, {1: b"two", 2: b"one"}),)


# Paths


@pytest.mark.parametrize(
    ("written", "path"),
    [
        (b'"%b\\303\\251 y.txt"', "é y.txt"),
        (b'"%ba\\"b"', 'a"b'),
        (b'"%ba\\\\b"', "a\\b"),
        (b'"%ba\\\\303"', "a\\303"),
        (b'"%ba\\tb"', "a\tb"),
        (b'"%b\\a\\b\\n\\v\\f\\r\\001\\177"', "\a\b\n\v\f\r\x01\x7f"),
        (b'"%b\\" b/"', '" b/'),
        (b"%ba b", "a b"),
        (b"%ba b/a b/a", "a b/a b/a"),
        (b"%b/dev/null", "/dev/null"),
        (b"%ba/b", "a/b"),
        ("%bé".encode(), "é"),  # as with core.quotePath=false
    ],
)
def test_a_path_is_read_wherever_it_stands(written, path):
    old, new = written % b"a/", written % b"b/"
    tab = b"\t" if b" " in written else b""
    start = b"diff --git %b %b" % (old, new)
    index = b"index 1111111..2222222 100644"
    lines = _patch(start, index, b"--- " + old + tab, b"+++ " + new + tab, b"@@ -0,0 +1 @@", b"+a")
    assert parse_patch(lines) == (FilePatch(path, path, False, {1: b"a"}),)
    binary = _patch(start, index, b"Binary files %b and %b differ" % (old, new))
    assert parse_patch(binary) == (FilePatch(path, path, True, {}),)
    mode = _patch(start, b"old mode 100644", b"new mode 100755")
    assert parse_patch(mode) == (FilePatch(path, path, False, {}),)
    empty = _patch(start, b"new file mode 100644", b"index 0000000..e69de29")
    assert parse_patch(empty) == (FilePatch(None, path, False, {}),)
    renamed = _patch(
        b"diff --git a/x y " + new,
        b"similarity index 100%",
        b"rename from x y",
        b"rename to " + written % b"",
    )
    assert parse_patch(renamed) == (FilePatch("x y", path, False, {}),)


# Refused patches

_START = b"diff --git a/brown-fox b/brown-fox"
_HEAD = (_START, b"--- a/brown-fox", b"+++ b/brown-fox")
_MODES = (b"old mode 100644", b"new mode 100755")
_RENAME = (b"similarity index 100%", b"rename from brown-fox", b"rename to y")
_EOF = b"\\ No newline at end of file"
_ADDED = (_START, b"new file mode 100644", b"index 0000000..1111111")
_DELETED = (_START, b"deleted file mode 100644", b"index 1111111..0000000")
_NEXT = (b"diff --git a/brown-cat b/brown-cat", *_MODES)
_ALTERED = (
    b"diff --git a/brown-fox b/y",
    b"similarity index 57%",
    b"rename from brown-fox",
    b"rename to y",
)


@pytest.mark.parametrize(
    ("line", "data"),
    [
        # A hunk with too few lines or too many
        pytest.param(6, _patch(*_HEAD, b"@@ -1,2 +1,2 @@", b" brown-fox"), id="cut-off"),
        pytest.param(5, _patch(*_HEAD, b"@@ -1 +1 @@"), id="cut-off-at-once"),
        pytest.param(
            6, _patch(*_HEAD, b"@@ -1,2 +1,2 @@", b" a", _START, *_MODES), id="cut-off-by-a-file"
        ),
        pytest.param(6, _patch(*_HEAD, b"@@ -1,3 +1,3 @@", b" a", b"", b" b"), id="blank-line"),
        pytest.param(5, _patch(*_HEAD, b"@@ -1 +1 @@", b"-brown-fox")[:-1], id="cut-off-line"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1 +1 @@", b" a", b"+brown-fox"), id="one-more-added"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1 +1 @@", b" a", b"-brown-fox"), id="one-more-gone"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1 +1 @@", b" a", b" brown-fox"), id="one-more"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1 +1 @@", b"-a", b"-brown-fox"), id="too-many-gone"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1 +1 @@", b"+a", b"+brown-fox"), id="too-many-added"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1 +1 @@", b"-a", b" brown-fox"), id="too-many-both"),
        # A misplaced end of the file
        pytest.param(5, _patch(*_HEAD, b"@@ -1 +1 @@", _EOF, b" brown-fox"), id="eof-first"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1,2 +1 @@", b"-a", _EOF, b"-b", b"+a"), id="eof-old"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1 +1,2 @@", b"+a", _EOF, b"+b", b"-a"), id="eof-new"),
        pytest.param(6, _patch(*_HEAD, b"@@ -1,2 +1,2 @@", b" a", _EOF, b" b"), id="eof-both"),
        pytest.param(
            7, _patch(*_HEAD, b"@@ -1 +1 @@", b"-a", _EOF, _EOF, b"+brown-fox"), id="eof-twice"
        ),
        pytest.param(
            7, _patch(*_HEAD, b"@@ -1 +1 @@", b" a", _EOF, _EOF), id="eof-twice-at-the-end"
        ),
        # A hunk in an impossible place
        pytest.param(4, _patch(*_HEAD, b"@@ -0 +1 @@", b"-a", b"+b"), id="old-line-0"),
        pytest.param(4, _patch(*_HEAD, b"@@ -1 +0 @@", b"-a", b"+b"), id="new-line-0"),
        pytest.param(4, _patch(*_HEAD, b"@@ -1,0 +1,0 @@ brown-fox"), id="no-lines"),
        pytest.param(
            6, _patch(*_HEAD, b"@@ -5 +5 @@", b" a", b"@@ -6 +5 @@", b" b"), id="new-overlap"
        ),
        pytest.param(
            6, _patch(*_HEAD, b"@@ -5 +5 @@", b" a", b"@@ -5 +6 @@", b" b"), id="old-overlap"
        ),
        pytest.param(4, _patch(*_HEAD, b"@@ -1 +500 @@", b"-a", b"+brown-fox"), id="first-gap"),
        pytest.param(
            7,
            _patch(*_HEAD, b"@@ -1 +1 @@", b"-a", b"+b", b"@@ -10 +90 @@", b"-a", b"+brown-fox"),
            id="longer-new-gap",
        ),
        pytest.param(
            7,
            _patch(*_HEAD, b"@@ -1 +1 @@", b"-a", b"+b", b"@@ -90 +10 @@", b"-a", b"+brown-fox"),
            id="longer-old-gap",
        ),
        pytest.param(
            6,
            _patch(*_HEAD, b"@@ -2 +1,0 @@", b"-a", b"@@ -4,0 +5 @@", b"+brown-fox"),
            id="gap-without-context",
        ),
        pytest.param(
            6,
            _patch(*_ADDED, b"--- /dev/null", _HEAD[2], b"@@ -0,0 +7 @@", b"+brown-fox"),
            id="added-after-a-gap",
        ),
        pytest.param(
            8,
            _patch(
                *_HEAD, b"@@ -1 +1 @@", b"-a", b"+b", _EOF, b"@@ -9 +9 @@", b"-a", b"+brown-fox"
            ),
            id="hunk-after-the-new-end",
        ),
        pytest.param(
            8,
            _patch(
                *_HEAD, b"@@ -1 +1 @@", b"-a", _EOF, b"+b", b"@@ -9 +9 @@", b"-a", b"+brown-fox"
            ),
            id="hunk-after-the-old-end",
        ),
        pytest.param(
            5,
            _patch(
                _START, b"new file mode 100644", b"--- /dev/null", _HEAD[2], b"@@ -1 +1 @@", b" a"
            ),
            id="added-with-old-lines",
        ),
        pytest.param(
            5,
            _patch(
                _START,
                b"deleted file mode 100644",
                _HEAD[1],
                b"+++ /dev/null",
                b"@@ -1 +1 @@",
                b" a",
            ),
            id="deleted-with-new-lines",
        ),
        # A header of a hunk that isn't one
        pytest.param(4, _patch(*_HEAD), id="no-hunk"),
        pytest.param(4, _patch(*_HEAD, b"@@ -1 +1 @@brown-fox", b" a"), id="hunk-header"),
        pytest.param(
            4, _patch(*_HEAD, b"@@ -1 +%b @@" % (b"1" * 5000), b" a"), id="hunk-huge-number"
        ),
        # Text of no file
        pytest.param(1, b"\n", id="blank"),
        pytest.param(1, _patch(MARKER), id="text"),
        pytest.param(1, _patch(MARKER, _START, *_MODES), id="text-before"),
        pytest.param(4, _patch(_START, *_MODES, MARKER), id="text-after"),
        pytest.param(1, _patch(b"--- a/brown-fox", b"+++ b/brown-fox"), id="no-diff-line"),
        pytest.param(1, _patch(b"* Unmerged path brown-fox"), id="unmerged"),
        # Combined diffs
        pytest.param(1, _patch(b"diff --cc brown-fox"), id="cc"),
        pytest.param(1, _patch(b"diff --combined brown-fox"), id="combined"),
        pytest.param(4, _patch(*_HEAD, b"@@@ -1,1 -1,1 +1,1 @@@", b"  brown-fox"), id="@@@"),
        # Headers that are cut off, or that git doesn't write
        pytest.param(2, _patch(_START), id="nothing"),
        pytest.param(3, _patch(_START, b"index 1111111..2222222 100644"), id="only-index"),
        pytest.param(5, _patch(_START, *_MODES, b"index 1111111..2222222"), id="mode-and-index"),
        pytest.param(4, _patch(*_ADDED), id="added-without-lines"),
        pytest.param(4, _patch(*_ADDED, *_NEXT), id="added-without-lines-before-a-file"),
        pytest.param(4, _patch(*_DELETED), id="deleted-without-lines"),
        pytest.param(4, _patch(*_DELETED, *_NEXT), id="deleted-without-lines-before-a-file"),
        pytest.param(3, _patch(*_ADDED[:2]), id="added-without-index"),
        pytest.param(3, _patch(*_DELETED[:2], *_NEXT), id="deleted-without-index"),
        pytest.param(
            3,
            _patch(*_ADDED[:2], b"--- /dev/null", _HEAD[2], b"@@ -0,0 +1 @@", b"+brown-fox"),
            id="added-lines-without-index",
        ),
        pytest.param(
            3,
            _patch(*_ADDED[:2], b"Binary files /dev/null and b/brown-fox differ"),
            id="added-binary-without-index",
        ),
        pytest.param(5, _patch(*_ALTERED), id="altered-rename-without-index"),
        pytest.param(5, _patch(*_ALTERED, *_NEXT), id="altered-rename-before-a-file"),
        pytest.param(
            5,
            _patch(*_ALTERED, _HEAD[1], b"+++ b/y", b"@@ -1 +1 @@", b"-a", b"+brown-fox"),
            id="altered-rename-lines-without-index",
        ),
        pytest.param(
            6,
            _patch(*_ALTERED, b"index 1111111..2222222 100644", *_NEXT),
            id="altered-rename-without-lines",
        ),
        pytest.param(3, _patch(_START, b"old mode 100644"), id="one-mode"),
        pytest.param(3, _patch(_START, b"similarity index 100%"), id="no-rename"),
        pytest.param(
            3,
            _patch(
                b"diff --git a/brown-fox b/y",
                b"similarity index 100%",
                b"copy from brown-fox",
                b"copy to y",
            ),
            id="copy",
        ),
        pytest.param(4, _patch(b"diff --git a/brown-fox b/y", *_RENAME[:2]), id="half-rename"),
        pytest.param(3, _patch(*_HEAD[:2]), id="no-new-name"),
        pytest.param(2, _patch(_START, b"GIT binary patch", b"literal 9"), id="binary-patch"),
        pytest.param(3, _patch(_START, *_MODES)[:-1], id="cut-off-header"),
        # Names that don't agree
        pytest.param(1, _patch(b"diff --git a/brown-fox b/brown-cat", *_MODES), id="two-names"),
        pytest.param(1, _patch(b"diff --git a/brown-fox", *_MODES), id="one-name"),
        pytest.param(1, _patch(b"diff --git a/brown-fox b/z", *_RENAME), id="rename-other-name"),
        pytest.param(2, _patch(_START, b"--- a/brown-cat", _HEAD[2]), id="other-old-name"),
        pytest.param(3, _patch(*_HEAD[:2], b"+++ b/brown-cat"), id="other-new-name"),
        pytest.param(3, _patch(*_HEAD[:2], b"+++ /dev/null"), id="deleted-without-a-mode"),
        pytest.param(
            2, _patch(_START, b"Binary files a/brown-cat and b/y differ"), id="other-binary-name"
        ),
        # Paths that can't be read
        pytest.param(1, _patch(b"diff --git brown-fox brown-fox", *_MODES), id="no-prefix"),
        pytest.param(1, _patch(b"diff --git a/ b/", *_MODES), id="empty-path"),
        pytest.param(1, _patch(_START.replace(b"fox", b"fox\xff"), *_MODES), id="not-utf-8"),
        pytest.param(
            1,
            _patch(b'diff --git "a/brown-fox\\377" "b/brown-fox\\377"', *_MODES),
            id="quoted-not-utf-8",
        ),
        pytest.param(
            1, _patch(b'diff --git "a/brown-fox\\q" "b/brown-fox\\q"', *_MODES), id="escape"
        ),
        pytest.param(
            1, _patch(b'diff --git "a/brown-fox\\477" "b/brown-fox\\477"', *_MODES), id="octal"
        ),
        pytest.param(
            1, _patch(b'diff --git "a/brown-fox\\000" "b/brown-fox\\000"', *_MODES), id="nul"
        ),
        pytest.param(1, _patch(b'diff --git "a/brown-fox "b/brown-fox', *_MODES), id="open-quote"),
        pytest.param(
            1, _patch(_START.replace(b"fox", b"fox\r"), *_MODES), id="unquoted-control-character"
        ),
        # Two files with one new path
        pytest.param(4, _patch(_START, *_MODES, _START, *_MODES), id="same-path"),
        pytest.param(
            4,
            _patch(
                _START,
                *_MODES,
                b"diff --git a/y b/brown-fox",
                b"similarity index 100%",
                b"rename from y",
                b"rename to brown-fox",
            ),
            id="renamed-to-the-same-path",
        ),
    ],
)
def test_anything_unexpected_is_refused_by_line_number_alone(line, data):
    with pytest.raises(PatchError) as caught:
        parse_patch(data)
    assert caught.value.line == line
    assert str(caught.value).startswith(f"line {line} of the patch: ")
    for text in (str(caught.value), repr(caught.value)):
        assert "brown" not in text and "fox" not in text


NAMES = b"diff --git a/x b/x\n"
CHANGED = NAMES + b"index 1111111..2222222 100644\n--- a/x\n+++ b/x\n"
ADDED = NAMES + b"new file mode 100644\nindex 0000000..1111111\n"
DELETED = NAMES + b"deleted file mode 100644\nindex 1111111..0000000\n"
NEXT = b"diff --git a/y b/y\nold mode 100644\nnew mode 100755\n"
RENAMED = b"diff --git a/x b/z\nsimilarity index 57%\nrename from x\nrename to z\n"
EOF = b"\\ No newline at end of file\n"


@pytest.mark.parametrize(
    "data",
    [
        CHANGED + b"@@ -1 +500 @@\n-a\n+b\n",
        CHANGED + b"@@ -1 +1 @@\n-a\n+b\n@@ -10 +90 @@\n-a\n+b\n",
        CHANGED + b"@@ -1 +1 @@\n-a\n+b\n" + EOF + b"@@ -9 +9 @@\n-a\n+b\n",
        ADDED + b"--- /dev/null\n+++ b/x\n@@ -0,0 +7 @@\n+a\n",
        ADDED,
        ADDED + NEXT,
        DELETED + NEXT,
        NAMES + b"new file mode 100644\n",
        RENAMED + NEXT,
    ],
)
def test_what_git_never_writes_is_refused(data):
    with pytest.raises(PatchError):
        parse_patch(data)


def test_the_new_path_of_a_deleted_file_may_come_back():
    deleted = _patch(b"diff --git a/x b/x", b"deleted file mode 100644", b"index e69de29..0000000")
    renamed = _patch(
        b"diff --git a/y b/x", b"similarity index 100%", b"rename from y", b"rename to x"
    )
    paths = [(file.old_path, file.new_path) for file in parse_patch(deleted + renamed)]
    assert paths == [("x", None), ("y", "x")]


# Size


def test_a_patch_of_5_mib_is_read_in_one_pass(monkeypatch):
    reads = 0

    class CountingBytesIO(BytesIO):
        def readline(self, *args):
            nonlocal reads
            reads += 1
            return super().readline(*args)

        def _refuse(self, *args):
            raise AssertionError("the patch was read in another way")

        read = readlines = seek = getvalue = getbuffer = _refuse

    monkeypatch.setattr(patch, "BytesIO", CountingBytesIO)
    count = 5 * 1024 * 1024 // len(b"+x\n")
    data = _changed(b"@@ -0,0 +1,%d @@" % count, *[b"+x"] * count)
    assert len(data) >= 5 * 1024 * 1024
    (file,) = parse_patch(data)
    assert len(file.new_lines) == count
    assert file.new_lines[1] == file.new_lines[count] == b"x"
    assert reads == data.count(b"\n") + 1  # and the end


# Real patches


def test_the_lines_of_a_fixture_are_those_of_its_files():
    files = parse_patch((FIXTURE / "diff.patch").read_bytes())
    assert [file.new_path for file in files] == ["src/greet.py", "tests/test_greet.py"]
    assert [file.old_path for file in files] == ["src/greet.py", None]
    assert [sorted(file.new_lines) for file in files] == [[*range(8, 28)], [*range(1, 12)]]
    for file in files:
        content = (FIXTURE / "files" / file.new_path).read_bytes().split(b"\n")
        assert file.new_lines == {number: content[number - 1] for number in file.new_lines}


class _Repo:
    """A repository made of index entries alone, so a path may hold what a disk refuses."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self.git("init", "--quiet", "--template=")

    def git(self, *args: str, stdin: bytes = b"") -> bytes:
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Quick Fox",
            "GIT_AUTHOR_EMAIL": "fox@example.test",
            "GIT_COMMITTER_NAME": "Quick Fox",
            "GIT_COMMITTER_EMAIL": "fox@example.test",
        }
        done = subprocess.run(
            ["git", "-c", "core.attributesFile=/dev/null", *args],
            cwd=self._folder,
            env=env,
            input=stdin,
            capture_output=True,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    def commit(self, tree: dict[str, tuple[str, bytes]]) -> str:
        """Commit exactly ``tree``: the mode and the content of each path."""
        self.git("read-tree", "--empty")
        for path, (mode, content) in tree.items():
            if mode == SUBMODULE:
                blob = content.decode()
            else:
                blob = self.git("hash-object", "-w", "--stdin", stdin=content).decode().strip()
            self.git("update-index", "--add", "--cacheinfo", mode, blob, path)
        written = self.git("write-tree").decode().strip()
        return self.git("commit-tree", written, "-m", "Change files").decode().strip()


FILE, PROGRAM, SYMLINK, SUBMODULE = "100644", "100755", "120000", "160000"


def _text(*changes: tuple[int, bytes]) -> bytes:
    """Thirty lines, with ``changes`` in place of some."""
    lines = {number: b"line %d" % number for number in range(1, 31)} | dict(changes)
    return b"".join(line + b"\n" for line in lines.values())


OLD_TREE = {
    "changed.txt": (FILE, _text()),
    "changed \u00e9.txt": (FILE, b"one\r\ntwo\xff\r\nthree"),
    "dashes.sql": (FILE, b"-- x\nselect 1;\n"),
    "deleted.txt": (FILE, b"gone\n"),
    "deleted-empty.txt": (FILE, b""),
    "mode.sh": (FILE, b"echo fox\n"),
    "mode b/mode.sh": (FILE, b"echo dog\n"),
    "moved.txt": (FILE, _text((3, b"moved"))),
    "moved and changed.txt": (FILE, _text((3, b"moved and changed"))),
    "reordered.txt": (FILE, b"quick\nbrown\nfox\nlazy\ndog\n"),
    "noise b/noise.bin": (FILE, b"\0old"),
    "noise-gone.bin": (FILE, b"\0gone"),
    "same.txt": (FILE, b"same\n"),
    "submodule": (SUBMODULE, b"ab" * 20),
    "to-link": (FILE, b"a file\n"),
    "to-file": (SYMLINK, b"changed.txt"),
    "to-submodule": (FILE, b"a file\n"),
    "link": (SYMLINK, b"changed.txt"),
}
NEW_TREE = {
    "changed.txt": (FILE, _text((2, b"zwei"), (15, b"a\nb"), (30, b"end"))),
    "changed \u00e9.txt": (FILE, b"one\r\ndos\xff\r\nthree\n"),
    "dashes.sql": (FILE, b"++ x\nselect 1;\n"),
    "added.txt": (FILE, b"new\n\nfile"),
    'added "\\\t.txt': (FILE, b"new\n"),
    "added-empty.txt": (FILE, b""),
    "mode.sh": (PROGRAM, b"echo fox\n"),
    "mode b/mode.sh": (PROGRAM, b"echo dog\n"),
    "new/moved.txt": (FILE, _text((3, b"moved"))),
    "new/moved \u00fc.txt": (PROGRAM, _text((3, b"moved and changed"), (20, b"zwanzig"))),
    "new/reordered.txt": (FILE, b"brown\nfox\nlazy\ndog\nquick\n"),
    "noise b/noise.bin": (FILE, b"\0new"),
    "noise-new.bin": (FILE, b"\0a new one"),
    "same.txt": (FILE, b"same\n"),
    "submodule": (SUBMODULE, b"cd" * 20),
    "submodule-new": (SUBMODULE, b"ef" * 20),
    "to-link": (SYMLINK, b"same.txt"),
    "to-file": (FILE, b"now a file\n"),
    "to-submodule": (SUBMODULE, b"ef" * 20),
    "link": (SYMLINK, b"same.txt"),
    "link-new": (SYMLINK, b"same.txt"),
}


def _name_status(output: bytes) -> list[tuple[str | None, str | None]]:
    """The old and new path of each entry of ``git diff --name-status -z``."""
    fields = iter(output.decode("utf-8").split("\0")[:-1])
    paths: list[tuple[str | None, str | None]] = []
    for status in fields:
        path = next(fields)
        match status[0]:
            case "A":
                paths.append((None, path))
            case "D":
                paths.append((path, None))
            case "M":
                paths.append((path, path))
            case "R":
                paths.append((path, next(fields)))
            case "T":  # a patch shows it as two files
                paths += [(path, None), (None, path)]
            case _:
                raise AssertionError(status)
    return paths


@pytest.mark.parametrize("options", [[], ["--unified=0"], ["--no-renames"]], ids=" ".join)
def test_what_git_writes_is_read(tmp_path, options):
    repo = _Repo(tmp_path)
    commits = repo.commit(OLD_TREE), repo.commit(NEW_TREE)
    diff = ["diff", "--find-renames", *options]
    data = repo.git(*diff, *commits)
    files = parse_patch(data)
    status = repo.git(*diff, "--name-status", "-z", *commits)

    assert [(file.old_path, file.new_path) for file in files] == _name_status(status)
    kinds = {field[:1] for field in status.split(b"\0") if field[:1].isupper()}  # no path is
    renames = set() if "--no-renames" in options else {b"R"}
    assert kinds == {b"A", b"D", b"M", b"T"} | renames
    reordered = b"100%\nrename from reordered.txt\nrename to new/reordered.txt\nindex "
    assert (reordered in data) == bool(renames)
    assert {file.new_path or file.old_path for file in files if file.binary} == {
        "noise b/noise.bin",
        "noise-gone.bin",
        "noise-new.bin",
    }
    for file in files:
        if file.new_path is None:
            assert file.new_lines == {}
            continue
        mode, content = NEW_TREE[file.new_path]
        if mode == SUBMODULE:
            content = b"Subproject commit " + content
        lines = content.split(b"\n")
        assert file.new_lines == {number: lines[number - 1] for number in file.new_lines}

    shown = {file.new_path: set(file.new_lines) for file in files if file.new_path is not None}
    assert shown["added.txt"] == {1, 2, 3}
    assert shown["to-link"] == shown["link-new"] == shown["submodule-new"] == {1}
    assert shown["mode.sh"] == shown["added-empty.txt"] == set()
    if options == []:
        assert shown["changed.txt"] == {*range(1, 6), *range(12, 20), *range(28, 32)}
        assert shown["new/moved.txt"] == set()
        assert shown["new/reordered.txt"] == {*range(1, 6)}
        assert shown["new/moved \u00fc.txt"] == {*range(17, 24)}
