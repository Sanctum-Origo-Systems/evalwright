"""``check_review`` on the recorded reviews of the fixture and on written-out ones."""

import json
import traceback
from pathlib import Path

import pytest

from evalwright.classes.checks import CheckedReview, OutputCheckError, check_review
from evalwright.core.patch import FilePatch, parse_patch

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "evals" / "fixtures" / "mr-none-check"
CASES = ROOT / "tests" / "evals" / "cases" / "mr-none-check"

MARKER = "brown-fox"  # stands for content, which no exception may hold
SOURCE = "fixture://lazy-dog"
META = {"schema": "meta.v1", "source": SOURCE, "base": "main", "head": "add-fox"}
PATCH = parse_patch(
    b"""\
diff --git a/a.py b/a.py
index 1111111..2222222 100644
--- a/a.py
+++ b/a.py
@@ -4,2 +4,3 @@
 four
-five
+cinq
+six
diff --git a/b.py b/b.py
new file mode 100644
index 0000000..2222222
--- /dev/null
+++ b/b.py
@@ -0,0 +1,2 @@
+one
+two
diff --git a/gone.py b/gone.py
deleted file mode 100644
index 1111111..0000000
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-one
"""
)
BINARY = (
    FilePatch("fox.py", "fox.py", True, {}),
    FilePatch("old.bin", None, True, {}),
    FilePatch("from.bin", "to.bin", True, {}),
)
UNSEEN = "## Changed files that the diff shows without lines"

# A line of it that isn't in a code block would do something in Markdown.
MARKDOWN = "\n".join(
    [
        "![fox](https://fox.invalid/a.png)",
        "",
        "[dog](https://dog.invalid/)",
        "<img src='https://fox.invalid/b.png'>",
        "```",
        "# Fox",
        "",
        "    ![fox](https://fox.invalid/c.png)",
        "\t- dog",
        "~~~",
    ]
)
INVISIBLE = {
    "escape": "\x1b",
    "nul": "\0",
    "c1": "\x9b",
    "zero-width": "\u200b",
    "right-to-left": "\u202e",
    "surrogate": "\ud800",
    "private": "\ue000",
}


def _comment(**changes: object) -> dict[str, object]:
    comment = {"file": "a.py", "line": 5, "severity": "major", "comment": "Slow.", "evidence": ""}
    return comment | changes


def _review(*comments: object, **changes: object) -> bytes:
    review = {"schema": "review.v1", "source": SOURCE, "comments": list(comments)}
    return json.dumps(review | changes).encode()


def _check(*comments: object, patch=PATCH, meta=META) -> CheckedReview:
    return check_review(_review(*comments, source=meta["source"]), patch, meta)


def _kept(checked: CheckedReview) -> list[dict[str, object]]:
    comments = json.loads(checked.review_json)["comments"]
    assert checked.comments == len(comments)
    return comments


def _without(key: str) -> dict[str, object]:
    return {name: value for name, value in _comment().items() if name != key}


# What is valid


def test_the_known_pass_of_the_fixture_keeps_all_its_comments():
    raw = (CASES / "known-pass" / "review.json").read_bytes()
    patch = parse_patch((FIXTURE / "diff.patch").read_bytes())
    checked = check_review(raw, patch, json.loads((FIXTURE / "pr.json").read_bytes()))
    assert json.loads(checked.review_json) == json.loads(raw)
    assert (checked.comments, checked.anchors_dropped) == (2, 0)


def test_the_fail_schema_case_of_the_fixture_raises():
    raw = (CASES / "fail-schema" / "review.json").read_bytes()
    patch = parse_patch((FIXTURE / "diff.patch").read_bytes())
    with pytest.raises(OutputCheckError):
        check_review(raw, patch, json.loads((FIXTURE / "pr.json").read_bytes()))


INVALID = {
    "no file": None,
    "empty file": b"",
    "not json": MARKER.encode(),
    "not utf-8": _review(_comment(comment="?")).replace(b"?", b"\xff"),
    "utf-16": _review().decode().encode("utf-16"),
    "byte order mark": b"\xef\xbb\xbf" + _review(),
    "too deep": b"[" * 200_000 + b"]" * 200_000,
    "too deep in a comment": _review(_comment(evidence=0)).replace(
        b'"evidence": 0', b'"evidence": ' + b"[" * 200_000 + b"]" * 200_000
    ),
    "a list": b"[]",
    "a missing key": json.dumps({"schema": "review.v1", "comments": []}).encode(),
    "an unknown key": _review(**{MARKER: 1}),
    "a repeated key": _review().replace(b"{", b'{"source": "fixture://brown-fox", ', 1),
    "another schema": _review(schema="review.v2"),
    "another source": _review(source="fixture://brown-fox"),
    "a source that is no string": _review(source=None),
    "comments that are no list": _review(comments={}),
    "201 comments": _review(*[_comment()] * 201),
    "a comment that is no object": _review(MARKER),
    **{f"a comment without {key}": _review(_without(key)) for key in _comment()},
    "an unknown key in a comment": _review(_comment(**{MARKER: 1})),
    "a repeated key in a comment": _review(_comment()).replace(b'"line"', b'"line": 4, "line"'),
    "line 0": _review(_comment(line=0)),
    "a negative line": _review(_comment(line=-1)),
    "line true": _review(_comment(file="b.py", line=True)),
    "line 1.0": _review(_comment(file="b.py", line=1.0)),
    "line NaN": _review(_comment(line=float("nan"))),
    "line Infinity": _review(_comment(line=float("inf"))),
    "a line that is a string": _review(_comment(line="5")),
    "a line with too many digits": _review(_comment(line=0)).replace(b": 0", b": " + b"9" * 5000),
    "an empty path": _review(_comment(file="")),
    "a path that is no string": _review(_comment(file=None)),
    "a leading slash": _review(_comment(file="/a.py")),
    "only ..": _review(_comment(file="..")),
    ".. in a path": _review(_comment(file="brown-fox/../a.py")),
    "an empty comment": _review(_comment(comment="")),
    "a comment text that is no string": _review(_comment(comment=[MARKER])),
    "evidence that is no string": _review(_comment(evidence=None)),
    "an unknown severity": _review(_comment(severity=MARKER)),
    "a severity that is no string": _review(_comment(severity=[MARKER])),
}


@pytest.mark.parametrize("raw", INVALID.values(), ids=INVALID.keys())
def test_an_invalid_review_raises_and_the_exception_holds_nothing_of_it(raw):
    with pytest.raises(OutputCheckError) as caught:
        check_review(raw, PATCH, META)
    error = caught.value
    assert error.check == "review_schema"
    assert str(error) == "review_schema"
    assert error.args == ("review_schema",)
    # A parser's error in the chain would hold the whole review.
    assert error.__context__ is None and error.__cause__ is None
    assert MARKER not in "".join(traceback.format_exception_only(error))


def test_an_invalid_comment_raises_even_if_it_is_not_on_the_diff():
    with pytest.raises(OutputCheckError):
        _check(_comment(), _comment(file="c.py", severity="critical"))


def test_200_comments_pass():
    assert _check(*[_comment()] * 200).comments == 200


def test_two_dots_inside_a_name_are_valid():
    patch = (FilePatch("a..b/..c", "a..b/..c", False, {1: b""}),)
    assert _check(_comment(file="a..b/..c", line=1), patch=patch).comments == 1


# What is on the diff


@pytest.mark.parametrize(
    ("file", "line"), [("a.py", 4), ("a.py", 5), ("a.py", 6), ("b.py", 1), ("b.py", 2)]
)
def test_a_comment_on_a_context_or_an_added_line_stays(file, line):
    comment = _comment(file=file, line=line)
    checked = _check(comment)
    assert _kept(checked) == [comment]
    assert checked.anchors_dropped == 0


@pytest.mark.parametrize(
    ("file", "line"),
    [
        pytest.param("a.py", 3, id="before the hunk"),
        pytest.param("a.py", 7, id="after the hunk"),
        pytest.param("a.py", 10**30, id="a huge line"),
        pytest.param("c.py", 1, id="a file that isn't in the diff"),
        pytest.param("./a.py", 5, id="another spelling"),
        pytest.param("gone.py", 1, id="a deleted file"),
        pytest.param("fox.py", 1, id="a binary file"),
        pytest.param("from.bin", 1, id="an old name"),
    ],
)
def test_a_comment_that_is_not_on_the_diff_is_dropped_and_counted(file, line):
    checked = _check(_comment(file=file, line=line), _comment(), patch=PATCH + BINARY)
    assert _kept(checked) == [_comment()]
    assert checked.anchors_dropped == 1


def test_the_comments_that_stay_keep_their_order_and_values_in_the_json():
    comments = [
        _comment(file="b.py", line=2, severity="nit", comment=" Füchse \n\n\tand dogs\n"),
        _comment(file="c.py"),
        _comment(severity="blocker", evidence="a.py:4-5"),
        _comment(severity="blocker", evidence="a.py:4-5"),
    ]
    checked = _check(*comments)
    assert json.loads(checked.review_json) == {
        "schema": "review.v1",
        "source": SOURCE,
        "comments": [comments[0], *comments[2:]],
    }
    assert checked.review_json.endswith(b"}\n")


# The text for the reader


def test_the_markdown_of_a_fixed_input():
    checked = _check(
        _comment(severity="nit", comment="Typo."),
        _comment(file="b.py", line=2, comment="Never\n\nends.", evidence="b.py:1-2"),
        _comment(file="b.py", line=1, comment="The fox is late."),
        _comment(line=6, severity="minor", comment="Füchse."),
        _comment(line=6, comment="The dog is lazy.", evidence="a.py:6"),
        _comment(file="b.py", line=2, severity="blocker", comment="Deletes everything."),
        _comment(line=99, comment="Not on the diff."),
        patch=PATCH + BINARY,
    )
    expected = """\
# Review

Source:

    fixture://lazy-dog

Base:

    main

Head:

    add-fox

## Comments

1 comments were left out: their line isn't in the diff, or they are empty. The highest was: major.

### Comment 1: blocker

File:

    b.py

Line: 2

Comment:

    Deletes everything.

Evidence: none

### Comment 2: major

File:

    a.py

Line: 6

Comment:

    The dog is lazy.

Evidence:

    a.py:6

### Comment 3: major

File:

    b.py

Line: 1

Comment:

    The fox is late.

Evidence: none

### Comment 4: major

File:

    b.py

Line: 2

Comment:

    Never
    <empty>
    ends.

Evidence:

    b.py:1-2

### Comment 5: minor

File:

    a.py

Line: 6

Comment:

    Füchse.

Evidence: none

### Comment 6: nit

File:

    a.py

Line: 5

Comment:

    Typo.

Evidence: none

## Changed files that the diff shows without lines

    fox.py
    old.bin
    to.bin
"""
    # An empty line in a code block is four spaces, which an editor would strip above.
    assert checked.review_md.decode() == expected.replace("<empty>", "")


def _left_out(number: int, highest: str) -> str:
    return (
        f"{number} comments were left out: their line isn't in the diff, or they are empty. "
        f"The highest was: {highest}."
    )


def test_without_comments_the_list_is_empty_and_the_markdown_says_so():
    checked = _check()
    assert _kept(checked) == []
    assert checked.anchors_dropped == 0
    assert checked.review_md.endswith(b"\n\n## Comments\n\nThere are no comments.\n")


def test_if_all_comments_were_dropped_the_markdown_says_that_instead():
    checked = _check(_comment(line=99, severity="blocker"))
    assert _kept(checked) == []
    assert checked.anchors_dropped == 1
    markdown = checked.review_md.decode()
    assert markdown.endswith(f"\n\n## Comments\n\n{_left_out(1, 'blocker')}\n")
    assert "There are no comments." not in markdown


def test_the_dropped_comments_are_counted_before_the_first_one_that_stayed():
    kept = _comment(severity="blocker")
    checked = _check(
        _comment(line=99, severity="nit", comment=MARKER, evidence=MARKER),
        kept,
        _comment(file=f"{MARKER}.py", severity="minor", comment=MARKER, evidence=MARKER),
    )
    assert checked.anchors_dropped == 2
    markdown = checked.review_md.decode()
    line = _left_out(2, "minor")  # the highest of those left out, not of all
    assert f"\n\n## Comments\n\n{line}\n\n### Comment 1: blocker\n" in markdown
    assert MARKER not in markdown
    # Without that line it is the review that never had them.
    assert markdown.replace(f"{line}\n\n", "") == _check(kept).review_md.decode()


@pytest.mark.parametrize(
    ("severities", "highest"),
    [
        (["nit", "blocker", "major"], "blocker"),
        (["minor", "major", "nit"], "major"),
        (["nit", "nit"], "nit"),
    ],
)
def test_the_highest_severity_of_the_dropped_comments_is_named(severities, highest):
    checked = _check(*[_comment(line=99, severity=severity) for severity in severities])
    assert _left_out(len(severities), highest) in checked.review_md.decode()


def test_a_comment_dropped_because_it_is_empty_counts_in_the_markdown():
    checked = _check(_comment(comment="\u200b", severity="blocker"))
    assert _left_out(1, "blocker") in checked.review_md.decode()


def test_binary_files_are_listed_only_if_there_are_any():
    assert UNSEEN not in _check().review_md.decode()
    listed = _check(patch=PATCH + BINARY[:1]).review_md.decode()
    assert listed.endswith(f"\n\nThere are no comments.\n\n{UNSEEN}\n\n    fox.py\n")


def _outside(checked: CheckedReview) -> list[str]:
    """The lines that aren't in a code block. Each block must have an empty line before it."""
    lines = checked.review_md.decode().splitlines()
    for before, line in zip(lines, lines[1:], strict=False):
        if line.startswith("    "):
            assert before == "" or before.startswith("    ")
    return [line for line in lines if not line.startswith("    ")]


@pytest.mark.parametrize("value", [MARKDOWN, "\n" + MARKDOWN, MARKDOWN.replace("\n", "\u2028")])
def test_every_value_stands_only_in_code_blocks(value):
    def check(text: str) -> CheckedReview:
        patch = (FilePatch(text, text, False, {1: b""}), FilePatch(text, text + "2", True, {}))
        meta = {"source": text, "base": text, "head": text}
        return _check(
            _comment(file=text, line=1, comment=text, evidence=text), patch=patch, meta=meta
        )

    checked = check(value)
    assert checked.comments == 1
    # The same lines as for a harmless value, so none of them comes from this one.
    assert _outside(checked) == _outside(check("fox"))
    inside = [line for line in checked.review_md.decode().splitlines() if line.startswith("    ")]
    # A path is on one line: the comment's and the binary file's.
    path = value.replace("\n", "<U+000A>").replace("\u2028", "<U+2028>")
    for shown_path in (path, path + "2"):
        inside.remove("    " + shown_path)
    for line in filter(None, value.splitlines()):
        # The source, two branches, a comment and its evidence.
        assert sum(shown.startswith("    " + line) for shown in inside) == 5


# Characters


@pytest.mark.parametrize("char", INVISIBLE.values(), ids=INVISIBLE.keys())
def test_invisible_characters_are_in_neither_file(char):
    comment = _comment(comment=f"one{char}\n\ttwo", evidence=f"a{char}.py")
    meta = {"source": f"fixture://{char}fox", "base": f"ma{char}in", "head": f"{char}dog"}
    path = f"to{char}.bin"
    patch = (*PATCH, FilePatch(path, path, True, {}))
    checked = _check(comment, patch=patch, meta=meta)
    assert _kept(checked) == [_comment(comment="one\n\ttwo", evidence="a.py")]
    markdown = checked.review_md.decode()
    assert char not in markdown
    assert char not in checked.review_json.decode()
    shown_path = f"to<U+{ord(char):04X}>.bin"
    for shown in ("fixture://fox", "main", "dog", "one\n    \ttwo", "a.py", shown_path):
        assert f"\n\n    {shown}\n" in markdown


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        pytest.param("a\u202e.py", "a<U+202E>.py", id="right-to-left"),
        pytest.param("a\u200b.py", "a<U+200B>.py", id="zero-width"),
        pytest.param("a\n# Fox.py", "a<U+000A># Fox.py", id="newline"),
        pytest.param("a\r\n.py", "a<U+000D><U+000A>.py", id="carriage return"),
        pytest.param("a\u2028b\u2029.py", "a<U+2028>b<U+2029>.py", id="unicode line breaks"),
        pytest.param("a\U000e0001.py", "a<U+E0001>.py", id="five digits"),
        pytest.param("\u200b", "<U+200B>", id="nothing else"),
        pytest.param("ä\tb c.py", "ä\tb c.py", id="nothing to replace"),
    ],
)
def test_a_path_is_shown_with_the_code_points_of_what_a_text_would_lose(path, shown):
    binary = "to/" + path
    patch = (FilePatch(path, path, False, {5: b""}), FilePatch(binary, binary, True, {}))
    checked = _check(_comment(file=path), patch=patch)
    assert [comment["file"] for comment in _kept(checked)] == [path]  # still the file's own name
    assert checked.review_json.isascii()
    markdown = checked.review_md.decode()
    assert f"\n\nFile:\n\n    {shown}\n\nLine: 5\n" in markdown
    assert markdown.endswith(f"\n\n{UNSEEN}\n\n    to/{shown}\n")


def test_carriage_returns_become_newlines():
    checked = _check(_comment(comment="one\r\ntwo\rthree\n\rfour", evidence="\r"))
    assert _kept(checked) == [_comment(comment="one\ntwo\nthree\n\nfour", evidence="\n")]
    assert b"\r" not in checked.review_md


def test_a_comment_that_is_empty_once_cleaned_is_dropped_and_counted():
    checked = _check(_comment(comment="\u200b\x1b"), _comment(), _comment(comment="\0", line=99))
    assert _kept(checked) == [_comment()]
    assert checked.anchors_dropped == 2


def test_a_check_of_its_own_output_changes_nothing():
    patch = PATCH + BINARY
    first = _check(
        _comment(severity="nit", comment="one\r\n\u200btwo\r", evidence="\x1b[1mfox"),
        _comment(line=99),
        _comment(file="b.py", line=1, comment="Füchse"),
        patch=patch,
    )
    assert (first.comments, first.anchors_dropped) == (2, 1)
    second = check_review(first.review_json, patch, META)
    # The dropped comment isn't in the JSON, so only the line about it is gone.
    markdown = first.review_md.decode().replace(f"{_left_out(1, 'major')}\n\n", "")
    assert second == CheckedReview(first.review_json, markdown.encode(), 2, 0)
