"""``check_review`` on the recorded reviews of the fixture and on written-out ones."""

import json
import traceback
from pathlib import Path

import pytest

from evalwright.classes.checks import (
    NO_EARLIER_REVIEW,
    CheckedReview,
    EarlierReview,
    OutputCheckError,
    check_review,
    earlier_review_json,
    read_earlier_review,
    read_review,
)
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
SUGGESTION = (
    "Suggestion for the merge request, worked out from the severities of the model's comments. "
    "It is not a decision, and it can't know what the model missed:"
)
REPLY = (
    "Nothing is posted. Read it and change it first: what you post is yours. "
    "Copy what is between the two lines of `~~~~`:"
)
REPLY_HEADING = "\n\n## Reply to copy\n\n"
NO_REPLY = "There is none: a comment names a folder of this computer.\n"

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


def _check(*comments: object, patch=PATCH, meta=META, files=frozenset()) -> CheckedReview:
    return check_review(_review(*comments, source=meta["source"]), patch, meta, files=files)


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
        pytest.param("gone.py", 1, id="a deleted file"),
        pytest.param("fox.py", 1, id="a binary file"),
        pytest.param("from.bin", 1, id="an old name"),
    ],
)
def test_a_comment_whose_line_is_not_in_the_diff_stays_as_it_is(file, line):
    comments = [_comment(file=file, line=line), _comment()]
    checked = _check(*comments, patch=PATCH + BINARY)
    assert _kept(checked) == comments
    assert checked.anchors_dropped == 0


@pytest.mark.parametrize("file", ["c.py", "./a.py", "a/a.py"])
def test_a_comment_on_a_file_that_is_not_in_the_diff_is_dropped_and_counted(file):
    checked = _check(_comment(file=file), _comment(), patch=PATCH + BINARY)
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
        _comment(file="c.py", comment="Not in the diff."),
        patch=PATCH + BINARY,
    )
    expected = """\
# Review

<suggestion>

    Suggestion: request changes (1 blocker, 3 major: b.py, a.py)

Source:

    fixture://lazy-dog

Base:

    main

Head:

    add-fox

## Comments

1 comments were left out: their file is in neither the diff nor the snapshot, or they are empty. \
The highest was: major.

### Comment 1: blocker

File:

    b.py

Line: 2

Code:

      1  one
    > 2  two

Comment:

    Deletes everything.

Evidence: none

### Comment 2: major

File:

    a.py

Line: 6

Code:

      4  four
      5  cinq
    > 6  six

Comment:

    The dog is lazy.

Evidence:

    a.py:6

### Comment 3: major

File:

    b.py

Line: 1

Code:

    > 1  one
      2  two

Comment:

    The fox is late.

Evidence: none

### Comment 4: major

File:

    b.py

Line: 2

Code:

      1  one
    > 2  two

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

Code:

      4  four
      5  cinq
    > 6  six

Comment:

    Füchse.

Evidence: none

### Comment 6: nit

File:

    a.py

Line: 5

Code:

      4  four
    > 5  cinq
      6  six

Comment:

    Typo.

Evidence: none

## Changed files that the diff shows without lines

    fox.py
    old.bin
    to.bin

## Reply to copy

<reply>

~~~~
Comments on this change: 1 blocker, 3 major, 1 minor, 1 nit.

Blocker:

    b.py:2
    > two
    Deletes everything.

Major:

    a.py:6
    > six
    The dog is lazy.

Major:

    b.py:1
    > one
    The fox is late.

Major:

    b.py:2
    > two
    Never
    <empty>
    ends.

Minor:

    a.py:6
    > six
    Füchse.

Nit:

    a.py:5
    > cinq
    Typo.
~~~~
"""
    # An empty line in a code block is four spaces, which an editor would strip above.
    expected = expected.replace("<empty>", "").replace("<suggestion>", SUGGESTION)
    expected = expected.replace("<reply>", REPLY)
    assert checked.review_md.decode() == expected


def _left_out(number: int, highest: str) -> str:
    return (
        f"{number} comments were left out: their file is in neither the diff nor the snapshot, or "
        f"they are empty. The highest was: {highest}."
    )


def test_without_comments_the_list_is_empty_and_the_markdown_says_so():
    checked = _check()
    assert _kept(checked) == []
    assert checked.anchors_dropped == 0
    assert checked.review_md.endswith(b"\n\n## Comments\n\nThere are no comments.\n")


def test_if_all_comments_were_dropped_the_markdown_says_that_instead():
    checked = _check(_comment(file="c.py", severity="blocker"))
    assert _kept(checked) == []
    assert checked.anchors_dropped == 1
    markdown = checked.review_md.decode()
    assert markdown.endswith(f"\n\n## Comments\n\n{_left_out(1, 'blocker')}\n")
    assert "There are no comments." not in markdown


def test_the_dropped_comments_are_counted_before_the_first_one_that_stayed():
    kept = _comment(severity="blocker")
    checked = _check(
        _comment(file="c.py", severity="nit", comment=MARKER, evidence=MARKER),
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
    checked = _check(*[_comment(file="c.py", severity=severity) for severity in severities])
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
    for shown_path in (path, path + "2", path + ":1"):  # the last one is in the reply
        inside.remove("    " + shown_path)
    for line in filter(None, value.splitlines()):
        # The source, two branches, a comment and its evidence, and the comment in the reply.
        assert sum(shown.startswith("    " + line) for shown in inside) == 6


# Comments whose line isn't in the diff

OFF_THE_DIFF = """## Comments whose line isn't in the diff

The diff has no added or unchanged line with the number that the model gave. The number may
be wrong and the comment still right: look for the place by its text."""


def test_a_comment_whose_line_is_not_in_the_diff_is_shown_without_code():
    checked = _check(
        _comment(line=99, severity="blocker", comment="Never ends.", evidence="b.py:1-2"),
        _comment(file="gone.py", line=1, comment="Still in use."),
        _comment(severity="nit", comment="Typo."),
        patch=PATCH + BINARY[:1],
    )
    assert _suggested(checked) == "request changes (1 blocker, 1 major: a.py, gone.py)"
    # Numbered on, and after the comments whose line is in the diff, whatever the severity.
    expected = f"""

## Comments

### Comment 1: nit

File:

    a.py

Line: 5

Code:

      4  four
    > 5  cinq
      6  six

Comment:

    Typo.

Evidence: none

{OFF_THE_DIFF}

### Comment 2: blocker

File:

    a.py

Line: 99, which isn't in the diff

Comment:

    Never ends.

Evidence:

    b.py:1-2

### Comment 3: major

File:

    gone.py

Line: 1, which isn't in the diff

Comment:

    Still in use.

Evidence: none

{UNSEEN}

"""
    assert expected in checked.review_md.decode()
    # The reply has neither that line nor code, and is in the order of the severities.
    assert _reply(checked) == (
        "Comments on this change: 1 blocker, 1 major, 1 nit.\n\n"
        "Blocker:\n\n    a.py\n    Never ends.\n\n"
        "Major:\n\n    gone.py\n    Still in use.\n\n"
        "Nit:\n\n    a.py:5\n    > cinq\n    Typo."
    )


def test_if_no_line_is_in_the_diff_the_markdown_points_to_the_next_section():
    start = f"## Comments\n\nThe comments are all in the next section.\n\n{OFF_THE_DIFF}\n\n"
    assert f"\n\n{start}### Comment 1: major\n" in _check(_comment(line=99)).review_md.decode()


@pytest.mark.parametrize(
    ("severity", "suggestion"),
    [
        ("blocker", "request changes (1 blocker: a.py)"),
        ("major", "request changes (1 major: a.py)"),
        ("minor", "comment (1 minor: a.py)"),
        ("nit", "approve with comments"),
    ],
)
def test_the_suggestion_is_the_same_if_the_line_is_not_in_the_diff(severity, suggestion):
    for line in (5, 99):
        assert _suggested(_check(_comment(line=line, severity=severity))) == suggestion


@pytest.mark.parametrize("value", [MARKDOWN, "\n" + MARKDOWN, MARKDOWN.replace("\n", "\u2028")])
def test_a_comment_whose_line_is_not_in_the_diff_stands_only_in_code_blocks(value):
    def check(text: str) -> CheckedReview:
        comment = _comment(file=text, line=99, comment=text, evidence=text)
        return _check(comment, patch=_files(text))

    # The same lines as for a harmless value, so none of them comes from this one.
    assert _outside(check(value)) == _outside(check("fox"))


def test_200_comments_whose_line_is_not_in_the_diff_are_all_shown():
    comments = [_comment(line=99 + n, comment=f"Fox {n}.") for n in range(200)]
    checked = _check(*comments)
    assert _kept(checked) == comments
    assert checked.review_md.count(b"\n### Comment ") == 200


def test_a_private_folder_in_a_comment_whose_line_is_not_in_the_diff_leaves_no_reply():
    checked = _replied(_comment(line=99, comment="See /home/example/notes."))
    assert _section(checked) == NO_REPLY


def test_the_next_review_gets_the_comments_whose_line_is_not_in_the_diff():
    comments = [_comment(line=99, comment="Never ends."), _comment()]
    earlier = read_review(_check(*comments).review_json, SOURCE, 3)
    assert earlier is not None
    assert json.loads(earlier_review_json(earlier))["comments"] == comments
    section = _shown_with(earlier).review_md.decode().split(EARLIER_HEADING)[1]
    assert "\n\nLine: 99\n\nComment:\n\n    Never ends.\n" in section


# Comments on files that aren't part of the change

UNCHANGED = """## Comments on files that aren't part of the change

The change doesn't touch these files. Look first whether it really causes the problem, which
may be older than the change."""
FILES = frozenset({"a.py", "c.py", "src/market.py", "src/two\nlines.py"})


def test_a_comment_on_an_unchanged_file_of_the_snapshot_is_shown_as_such():
    comments = [
        _comment(file="src/market.py", line=7, severity="blocker", comment="Sells it twice."),
        _comment(line=99, comment="Never ends."),
        _comment(file="c.py", severity="minor", comment="Slow.", evidence="a.py:5"),
        _comment(severity="nit", comment="Typo."),
    ]
    checked = _check(*comments, files=FILES)
    assert _kept(checked) == comments  # nothing in there says which file is unchanged
    assert checked.anchors_dropped == 0
    assert _suggested(checked) == "request changes (1 blocker, 1 major: src/market.py, a.py)"
    # Numbered on, after the other two groups, whatever the severity.
    expected = f"""

### Comment 2: major

File:

    a.py

Line: 99, which isn't in the diff

Comment:

    Never ends.

Evidence: none

{UNCHANGED}

### Comment 3: blocker

File:

    src/market.py

Line: 7, in a file that isn't part of the change

Comment:

    Sells it twice.

Evidence: none

### Comment 4: minor

File:

    c.py

Line: 5, in a file that isn't part of the change

Comment:

    Slow.

Evidence:

    a.py:5

## Reply to copy

"""
    assert expected in checked.review_md.decode()
    # As for a line that isn't in the diff, the reply has neither line nor code.
    assert _reply(checked) == (
        "Comments on this change: 1 blocker, 1 major, 1 minor, 1 nit.\n\n"
        "Blocker:\n\n    src/market.py\n    Sells it twice.\n\n"
        "Major:\n\n    a.py\n    Never ends.\n\n"
        "Minor:\n\n    c.py\n    Slow.\n\n"
        "Nit:\n\n    a.py:5\n    > cinq\n    Typo."
    )


@pytest.mark.parametrize(
    ("comments", "pointer", "heading"),
    [
        ([_comment(file="c.py")], "section", UNCHANGED),
        ([_comment(file="c.py"), _comment(line=99)], "two sections", OFF_THE_DIFF),
    ],
)
def test_without_a_comment_on_the_diff_the_markdown_points_to_what_follows(
    comments, pointer, heading
):
    start = f"## Comments\n\nThe comments are all in the next {pointer}.\n\n{heading}\n\n"
    markdown = _check(*comments, files=FILES).review_md.decode()
    assert f"\n\n{start}### Comment 1: major\n" in markdown


@pytest.mark.parametrize("severity", ["blocker", "major", "minor", "nit"])
def test_a_comment_on_an_unchanged_file_counts_for_the_suggestion_like_any_other(severity):
    expected = _suggested(_check(_comment(severity=severity))).replace("a.py", "c.py")
    checked = _check(_comment(file="c.py", severity=severity), files=FILES)
    assert _suggested(checked) == expected


@pytest.mark.parametrize(
    "file",
    [
        "fox.py",
        "C.py",
        "c.PY",
        "./c.py",
        "c.py/",
        "c.py\n",
        "c.py\0",
        "c.py\u200b",
        "src",
        "src/",
        "src//market.py",
        "src\\market.py",
        "files/c.py",
        "~/c.py",
        "file:///c.py",
    ],
)
def test_a_comment_on_anything_but_a_file_of_the_snapshot_is_dropped_and_counted(file):
    checked = _check(_comment(file=file, comment=MARKER, severity="blocker"), files=FILES)
    assert _kept(checked) == []
    assert checked.anchors_dropped == 1
    markdown = checked.review_md.decode()
    assert _left_out(1, "blocker") in markdown
    assert MARKER not in markdown
    assert _suggested(checked) == "comment (a comment above a nit was left out)"


@pytest.mark.parametrize("file", ["/c.py", "/etc/passwd", "../c.py", "src/../c.py", ".."])
def test_a_path_that_leads_out_of_the_snapshot_still_fails_the_check(file):
    with pytest.raises(OutputCheckError):
        _check(_comment(file=file), files=FILES | {file})


def test_an_unchanged_file_with_a_line_break_in_its_name_is_shown_on_one_line():
    checked = _check(_comment(file="src/two\nlines.py"), files=FILES)
    markdown = checked.review_md.decode()
    assert "\n\nFile:\n\n    src/two<U+000A>lines.py\n\nLine: 5, in a file" in markdown


@pytest.mark.parametrize("value", [MARKDOWN, "\n" + MARKDOWN, MARKDOWN.replace("\n", "\u2028")])
def test_a_comment_on_an_unchanged_file_stands_only_in_code_blocks(value):
    def check(text: str) -> CheckedReview:
        return _check(_comment(file=text, comment=text, evidence=text), files={text})

    # The same lines as for a harmless value, so none of them comes from this one.
    assert _outside(check(value)) == _outside(check("fox"))


def test_200_comments_on_unchanged_files_are_all_shown():
    comments = [_comment(file=f"f{n:03}.py", comment=f"Fox {n}.") for n in range(200)]
    checked = _check(*comments, files={comment["file"] for comment in comments})
    assert _kept(checked) == comments
    assert checked.review_md.count(b", in a file that isn't part of the change\n") == 200
    with pytest.raises(OutputCheckError):  # one more is still too many
        _check(*comments, _comment(), files=FILES)


def test_an_empty_comment_on_an_unchanged_file_is_dropped():
    checked = _check(_comment(file="c.py", comment="\u200b"), files=FILES)
    assert (checked.comments, checked.anchors_dropped) == (0, 1)


def test_a_private_folder_in_a_comment_on_an_unchanged_file_leaves_no_reply():
    comment = _comment(file="c.py", comment="See /home/example/notes.")
    checked = check_review(_review(comment), PATCH, META, files=FILES, private=PRIVATE)
    assert _kept(checked) == [comment]
    assert _section(checked) == NO_REPLY


def test_the_next_review_gets_the_comments_on_unchanged_files():
    comments = [_comment(file="c.py", comment="Sells it twice."), _comment()]
    earlier = read_review(_check(*comments, files=FILES).review_json, SOURCE, 3)
    assert earlier is not None
    assert json.loads(earlier_review_json(earlier))["comments"] == comments
    section = _shown_with(earlier).review_md.decode().split(EARLIER_HEADING)[1]
    assert "\n\n    c.py\n\nLine: 5\n\nComment:\n\n    Sells it twice.\n" in section


# The suggestion


def _suggested(checked: CheckedReview) -> str:
    """The suggestion, which must stand directly under the heading in a code block of its own."""
    start = f"# Review\n\n{SUGGESTION}\n\n    Suggestion: "
    markdown = checked.review_md.decode()
    assert markdown.startswith(start)
    suggestion, rest = markdown.removeprefix(start).split("\n", 1)
    assert rest.startswith("\nSource:\n")
    return suggestion


def _files(*names: str) -> tuple[FilePatch, ...]:
    return tuple(FilePatch(name, name, False, {1: b"", 2: b""}) for name in names)


def _on(file: str, severity: str, line: int = 1) -> dict[str, object]:
    return _comment(file=file, line=line, severity=severity)


def _json_of(*comments: dict[str, object]) -> bytes:
    """The whole ``review.json`` with these comments, so nothing else can be in it."""
    review = {"schema": "review.v1", "source": SOURCE, "comments": list(comments)}
    return (json.dumps(review, indent=2) + "\n").encode()


BLOCKER, MAJOR = _on("b.py", "blocker"), _on("a.py", "major", 5)
MINOR, NIT = _on("a.py", "minor", 5), _on("b.py", "nit")
LEFT_OUT = "comment (a comment above a nit was left out)"
WITHOUT_LINES = "comment (the diff shows a changed file without lines)"
NOTHING = "none (there is no comment to go by)"


# ``left_out`` has the severities of comments on a file that isn't in the diff.
@pytest.mark.parametrize(
    ("kept", "left_out", "binary", "suggestion"),
    [
        pytest.param([BLOCKER], [], (), "request changes (1 blocker: b.py)", id="blocker"),
        pytest.param([MAJOR], [], (), "request changes (1 major: a.py)", id="major"),
        pytest.param([MINOR], [], (), "comment (1 minor: a.py)", id="minor"),
        pytest.param([], ["blocker"], (), LEFT_OUT, id="left-out blocker"),
        pytest.param([], ["major"], (), LEFT_OUT, id="left-out major"),
        pytest.param([], ["nit", "minor"], (), LEFT_OUT, id="left-out minor"),
        pytest.param([], [], BINARY[:1], WITHOUT_LINES, id="binary"),
        pytest.param([], [], BINARY[1:2], WITHOUT_LINES, id="deleted binary"),
        pytest.param([NIT, NIT], [], (), "approve with comments", id="nits"),
        pytest.param([], [], (), NOTHING, id="nothing"),
        # Two neighboring rows: the upper one wins.
        pytest.param([MINOR, MAJOR], [], (), "request changes (1 major: a.py)", id="major, minor"),
        pytest.param([MINOR], ["blocker"], (), "comment (1 minor: a.py)", id="minor, left out"),
        pytest.param([], ["minor"], BINARY, LEFT_OUT, id="left out, binary"),
        pytest.param([NIT], [], BINARY, WITHOUT_LINES, id="binary, nit"),
        # Not neighbors, but a nit must not hide what was left out.
        pytest.param([NIT], ["minor"], (), LEFT_OUT, id="left out, nit"),
        # A nit that was left out changes nothing.
        pytest.param([], ["nit"], (), NOTHING, id="left-out nit"),
        pytest.param([NIT], ["nit"], (), "approve with comments", id="left-out nit, nit"),
        pytest.param([], ["nit"], BINARY, WITHOUT_LINES, id="left-out nit, binary"),
    ],
)
def test_the_first_row_that_fits_gives_the_suggestion(kept, left_out, binary, suggestion):
    dropped = [_on("c.py", severity) for severity in left_out]
    checked = _check(*dropped, *kept, patch=PATCH + binary)
    assert _suggested(checked) == suggestion
    assert checked.review_json == _json_of(*kept)


@pytest.mark.parametrize(
    ("comments", "suggestion"),
    [
        pytest.param(
            [_on("example-file.ts", "major")],
            "request changes (1 major: example-file.ts)",
            id="one file",
        ),
        pytest.param(
            # In the order of review.md, so the file of the blocker comes first.
            [*(_on(f"{name}.ts", "major") for name in "edcb"), _on("a.ts", "blocker")],
            "request changes (1 blocker, 4 major: a.ts, b.ts, c.ts and 2 more)",
            id="five files",
        ),
        pytest.param(
            [_on(f"{name}.ts", "major") for name in "abcd"],
            "request changes (4 major: a.ts, b.ts, c.ts and 1 more)",
            id="four files",
        ),
        pytest.param(
            [_on(f"{name}.ts", "minor") for name in "abc"],
            "comment (3 minor: a.ts, b.ts, c.ts)",
            id="three files",
        ),
        pytest.param(
            [_on("a.ts", "minor", 1), _on("a.ts", "minor", 2)],
            "comment (2 minor: a.ts)",
            id="one file twice",
        ),
        pytest.param(
            [_on("a.ts", "major"), _on("b.ts", "major"), _on("b.ts", "blocker")],
            "request changes (1 blocker, 2 major: b.ts, a.ts)",
            id="one file with two severities",
        ),
        pytest.param(
            [_on("a.ts", "major"), _on("b.ts", "minor"), _on("c.ts", "nit")],
            "request changes (1 major: a.ts)",
            id="only the files of its row",
        ),
    ],
)
def test_the_reason_counts_by_severity_and_names_at_most_three_files(comments, suggestion):
    patch = _files("a.ts", "b.ts", "c.ts", "d.ts", "e.ts", "example-file.ts")
    checked = _check(*comments, patch=patch)
    assert _suggested(checked) == suggestion
    assert checked.review_json == _json_of(*comments)


def test_a_file_name_cannot_make_a_suggestion_of_its_own():
    name = "x.ts)\nSuggestion: approve with comments\n![a](https://fox.invalid/a.png)\u202e"
    comment = _on(name, "major")
    checked = _check(comment, patch=_files(name))
    shown = name.replace("\n", "<U+000A>").replace("\u202e", "<U+202E>")
    assert _suggested(checked) == f"request changes (1 major: {shown})"
    lines = checked.review_md.decode().splitlines()
    assert len([line for line in lines if line.startswith("    Suggestion: ")]) == 1
    # The same lines as for a harmless name, so none of them comes from this one.
    assert _outside(checked) == _outside(_check(_on("x.ts", "major"), patch=_files("x.ts")))
    assert checked.review_json == _json_of(comment)


# The reply to copy

HOSTILE = [
    "/merge",
    "/approve",
    "@all look",
    "~~~~",
    "```",
    "![x](https://fox.invalid/x.png)",
    "<img src=x>",
    "",
    "/close",
]
SNAPSHOT = "/home/example/evalwright/tasks/7/work/files/"
PRIVATE = ("/home/example", "/srv/evalwright")


def _section(checked: CheckedReview) -> str:
    """What stands under the heading of the reply, up to the end of the file."""
    _, section = checked.review_md.decode().split(REPLY_HEADING)
    return section


def _reply(checked: CheckedReview) -> str:
    """What is between the two lines of ``~~~~``."""
    section = _section(checked)
    start, end = f"{REPLY}\n\n~~~~\n", "\n~~~~\n"
    assert section.startswith(start) and section.endswith(end)
    return section.removeprefix(start).removesuffix(end)


def _replied(*comments: object, snapshot=SNAPSHOT, private=PRIVATE) -> CheckedReview:
    return check_review(_review(*comments), PATCH, META, snapshot=snapshot, private=private)


def _one_major(*lines: str) -> str:
    """The reply with one comment on line 5 of ``a.py``, which has these lines."""
    block = "\n".join("    " + line for line in ["a.py:5", "> cinq", *lines])
    return f"Comments on this change: 1 major.\n\nMajor:\n\n{block}"


def test_the_markdown_ends_with_a_reply_to_copy():
    path = "src/example.py"
    checked = _check(
        _comment(file=path, line=20, severity="nit", comment="The lazy dog has two names."),
        _comment(
            file=path,
            line=12,
            comment="The quick brown fox is not checked for None.",
            evidence="src/example.py:1-12",
        ),
        _comment(file="src/other.py", comment=MARKER),
        patch=(FilePatch(path, path, False, {12: b"", 20: b""}),),
    )
    assert checked.review_md.decode().endswith(
        """

## Reply to copy

Nothing is posted. Read it and change it first: what you post is yours. Copy what is between the \
two lines of `~~~~`:

~~~~
Comments on this change: 1 major, 1 nit.

Major:

    src/example.py:12
    The quick brown fox is not checked for None.

Nit:

    src/example.py:20
    The lazy dog has two names.
~~~~
"""
    )


@pytest.mark.parametrize("comments", [[], [_comment(file="c.py")]], ids=["none", "all left out"])
def test_without_a_comment_that_stayed_there_is_no_reply(comments):
    markdown = _check(*comments, patch=PATCH + BINARY).review_md.decode()
    assert "Reply to copy" not in markdown
    assert "~~~~" not in markdown


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("\n".join(HOSTILE), id="newlines"),
        pytest.param("\u2028".join(HOSTILE), id="U+2028"),
        pytest.param("\n\n" + "\n".join(HOSTILE), id="empty lines first"),
        pytest.param("\t" + "\n".join(HOSTILE), id="tab first"),
    ],
)
def test_each_line_of_a_comment_is_indented_in_the_reply(text):
    reply = _reply(_check(_comment(comment=text)))
    assert reply == _one_major(*text.splitlines())
    # What isn't indented is from this code, and an empty line comes before the block.
    outside = [line for line in reply.split("\n") if not line.startswith("    ")]
    assert outside == ["Comments on this change: 1 major.", "", "Major:", ""]


@pytest.mark.parametrize(
    ("line_break", "shown"), [("\n", "<U+000A>"), ("\u2028", "<U+2028>")], ids=["newline", "U+2028"]
)
def test_a_file_name_stands_on_one_line_in_the_reply(line_break, shown):
    lines = ["a.py", *HOSTILE]  # a path that starts with a slash isn't valid
    name = line_break.join(lines)
    checked = _check(_on(name, "major"), patch=_files(name))
    assert _reply(checked) == (
        f"Comments on this change: 1 major.\n\nMajor:\n\n    {shown.join(lines)}:1\n    Slow."
    )


def test_the_folder_of_the_snapshot_is_removed_from_the_reply_only():
    text = f"See {SNAPSHOT}src/a.py. Not {SNAPSHOT}b.py."
    checked = _replied(_comment(comment=text))
    assert _reply(checked) == _one_major("See src/a.py. Not b.py.")
    assert _kept(checked) == [_comment(comment=text)]


@pytest.mark.parametrize(
    "text",
    [
        "See /home/example/notes.",
        "See /srv/evalwright/config.yaml.",
        f"See {SNAPSHOT}a.py and {SNAPSHOT.removesuffix('files/')}diff.patch.",
    ],
    ids=["user's home", "evalwright home", "beside the snapshot"],
)
def test_a_private_folder_in_any_comment_leaves_only_a_sentence(text):
    checked = _replied(_comment(), _comment(file="b.py", line=1, severity="nit", comment=text))
    assert _section(checked) == NO_REPLY
    assert checked.comments == 2


def test_a_private_folder_in_a_file_name_leaves_only_a_sentence():
    name = "docs/home/example/a.py"
    checked = check_review(
        _review(_on(name, "major")), _files(name), META, private=["/home/example"]
    )
    assert _section(checked) == NO_REPLY


def test_a_private_folder_is_found_where_its_line_would_be_broken():
    text = "x" * 85 + " /home/the example/notes"
    checked = _replied(_comment(comment=text), private=["/home/the example"])
    assert _section(checked) == NO_REPLY


def test_a_private_folder_that_is_not_in_the_reply_does_not_matter():
    checked = _replied(
        _comment(evidence="/home/example/notes"),
        _comment(file="c.py", comment="/home/example/notes"),
    )
    assert _reply(checked) == _one_major("Slow.")


def test_a_home_that_names_no_folder_does_not_matter():
    checked = _replied(_comment(comment="See b/a.py."), private=["", "/"])
    assert _reply(checked) == _one_major("See b/a.py.")


def test_a_long_line_is_broken_at_spaces_in_the_reply_only():
    text = " ".join(["The quick-brown fox."] * 15)[:300]
    checked = _check(_comment(comment=text))
    lines = [line.removeprefix("    ") for line in _reply(checked).split("\n")[6:]]
    assert " ".join(lines) == text
    assert len(lines) == 4
    assert max(map(len, lines)) <= 96
    assert f"\n\nComment:\n\n    {text}\n" in checked.review_md.decode()


@pytest.mark.parametrize(
    ("text", "lines"),
    [
        pytest.param("a" * 200, ["a" * 200], id="a word"),
        pytest.param(f"See {'a' * 200} now", ["See", "a" * 200, "now"], id="a word in a line"),
        pytest.param(f"{'a' * 48} {'b' * 47}", [f"{'a' * 48} {'b' * 47}"], id="96 characters"),
        pytest.param(f"{'a' * 48} {'b' * 48}", ["a" * 48, "b" * 48], id="97 characters"),
        pytest.param(f"One\n{' ' * 97}\ntwo", ["One", "", "two"], id="only spaces"),
    ],
)
def test_what_a_line_is_broken_into(text, lines):
    assert _reply(_check(_comment(comment=text))) == _one_major(*lines)


# The code of a comment


def _with_code(lines: dict[int, bytes], line: int, **options: object) -> CheckedReview:
    """The review with one comment, on ``line`` of a file with these ``lines``."""
    patch = (FilePatch("a.py", "a.py", False, lines),)
    comment = _comment(line=line)
    checked = check_review(_review(comment), patch, META, **options)
    assert checked.review_json == _json_of(comment)  # nothing of the code is in it
    return checked


def _code_rows(checked: CheckedReview) -> list[str]:
    """The lines between ``Code:`` and ``Comment:``, each of which must be in the code block."""
    _, rest = checked.review_md.decode().split("\n\nCode:\n\n")
    rows = rest.split("\n\nComment:\n\n")[0].split("\n")
    assert all(row.startswith("    ") for row in rows)
    return [row.removeprefix("    ") for row in rows]


def _replied_code(checked: CheckedReview) -> list[str]:
    """What stands between the place and the text of the one comment in the reply."""
    start, end = "Comments on this change: 1 major.\n\nMajor:\n\n    a.py:", "\n    Slow."
    reply = _reply(checked)
    assert reply.startswith(start) and reply.endswith(end)
    _, *lines = reply.removeprefix(start).removesuffix(end).split("\n")
    assert all(line.startswith("    ") for line in lines)
    return [line.removeprefix("    ") for line in lines]


def test_a_comment_is_shown_with_its_code():
    path = "src/example.py"
    lines = {11: b"name = find(animal)", 12: b"return name.strip()", 13: b""}
    text = "`find` returns None for an animal without a name, so this raises. Check for None first."
    checked = _check(
        _comment(file=path, line=12, comment=text), patch=(FilePatch(path, path, False, lines),)
    )
    markdown = checked.review_md.decode()
    in_the_review = """

Line: 12

Code:

      11  name = find(animal)
    > 12  return name.strip()
      13

Comment:

"""
    in_the_reply = """

    src/example.py:12
    > return name.strip()
    `find` returns None for an animal without a name, so this raises. Check for None first.
~~~~
"""
    assert in_the_review in markdown
    assert markdown.endswith(in_the_reply)


@pytest.mark.parametrize(
    ("line", "rows"),
    [
        pytest.param(7, ["> 7  l7", "  8  l8", "  9  l9"], id="first of a hunk"),
        pytest.param(
            9, ["   7  l7", "   8  l8", ">  9  l9", "  10  l10"], id="one before the last"
        ),
        pytest.param(10, ["   8  l8", "   9  l9", "> 10  l10"], id="before the gap"),
        pytest.param(12, ["> 12  l12", "  13  l13", "  14  l14"], id="after the gap"),
        pytest.param(
            14,
            ["  12  l12", "  13  l13", "> 14  l14", "  15  l15", "  16  l16"],
            id="in the middle",
        ),
        pytest.param(16, ["  14  l14", "  15  l15", "> 16  l16"], id="last of a hunk"),
        pytest.param(99, ["> 99  l99"], id="alone"),
    ],
)
def test_only_lines_without_a_gap_are_shown(line, rows):
    # Line 11 is missing, so 10 and 12 are each within two lines of the other.
    lines = {n: f"l{n}".encode() for n in (7, 8, 9, 10, 12, 13, 14, 15, 16, 99)}
    checked = _with_code(lines, line)
    assert _code_rows(checked) == rows
    assert _replied_code(checked) == [f"> l{line}"]


@pytest.mark.parametrize(
    ("code", "shown"),
    [
        pytest.param(b"/merge", "/merge", id="command"),
        pytest.param(b"~~~~", "~~~~", id="tildes"),
        pytest.param(b"```", "```", id="backticks"),
        pytest.param(
            b"![x](https://fox.invalid/x.png)", "![x](https://fox.invalid/x.png)", id="image"
        ),
        pytest.param("a\u202eb".encode(), "ab", id="right-to-left"),
        pytest.param(b"a\tb", "a\tb", id="tab"),
        pytest.param(b"a\xff\xfeb", "a\ufffd\ufffdb", id="not utf-8"),
        pytest.param(b"x" * 5000, "x" * 159 + "…", id="5,000 characters"),
        pytest.param("ü".encode() * 160, "ü" * 160, id="160 characters"),
        pytest.param("ü".encode() * 161, "ü" * 159 + "…", id="161 characters"),
        pytest.param("\u200b".encode() * 200 + b"fox", "fox", id="cut only once cleaned"),
        pytest.param(b"one" + b" two" * 30, "one" + " two" * 30, id="over the reply's width"),
        pytest.param(b"a\r", "a", id="carriage return at the end"),
        pytest.param(b"a\r/merge", "a /merge", id="carriage return"),
        pytest.param("a\u2028/merge\u2029~~~~".encode(), "a /merge ~~~~", id="U+2028, U+2029"),
    ],
)
def test_a_line_of_code_stays_one_line_of_its_code_block(code, shown):
    checked = _with_code({1: code, 2: code, 3: code}, 2)
    assert _code_rows(checked) == [f"  1  {shown}", f"> 2  {shown}", f"  3  {shown}"]
    assert _replied_code(checked) == [f"> {shown}"]
    # The same lines as for harmless code, so none of them comes from this one.
    assert _outside(checked) == _outside(_with_code({1: b"x", 2: b"x", 3: b"x"}, 2))


@pytest.mark.parametrize(
    ("code", "shown"),
    [
        pytest.param("    fox", "    fox", id="spaces"),
        pytest.param("\t\tfox", "\t\tfox", id="tabs"),
        pytest.param(" " * 200 + "fox", " " * 159 + "…", id="over 160 characters"),
    ],
)
def test_the_indentation_of_the_code_is_removed_only_in_the_reply(code, shown):
    checked = _with_code({1: code.encode()}, 1)
    assert _code_rows(checked) == [f"> 1  {shown}"]
    assert _replied_code(checked) == ["> fox"]


@pytest.mark.parametrize("code", [b"", b"  \t", b"\r", "\u200b".encode()])
def test_an_empty_line_of_code_is_a_number_in_the_review_and_left_out_of_the_reply(code):
    checked = _with_code({1: b"one", 2: code}, 2)
    assert _code_rows(checked) == ["  1  one", "> 2"]
    assert _replied_code(checked) == []


def test_the_folder_of_the_snapshot_is_removed_from_the_code_in_the_reply_only():
    code = f"open('{SNAPSHOT}b.py')"
    checked = _with_code({1: code.encode()}, 1, snapshot=SNAPSHOT, private=PRIVATE)
    assert _code_rows(checked) == [f"> 1  {code}"]
    assert _replied_code(checked) == ["> open('b.py')"]


@pytest.mark.parametrize("before", ["", "x" * 145], ids=["whole", "cut inside its name"])
def test_a_private_folder_in_the_code_leaves_only_a_sentence(before):
    code = f"{before} /home/example/notes"
    assert _section(_with_code({1: code.encode()}, 1, private=PRIVATE)) == NO_REPLY


def test_a_private_folder_in_the_code_around_a_line_does_not_matter():
    checked = _with_code({1: b"/home/example/notes", 2: b"fox"}, 2, private=PRIVATE)
    assert _replied_code(checked) == ["> fox"]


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
    review, reply = checked.review_md.decode().split(REPLY_HEADING)
    assert f"\n\nFile:\n\n    {shown}\n\nLine: 5\n" in review
    assert review.endswith(f"\n\n{UNSEEN}\n\n    to/{shown}")
    assert f"\n\n    {shown}:5\n    Slow.\n" in reply


def test_carriage_returns_become_newlines():
    checked = _check(_comment(comment="one\r\ntwo\rthree\n\rfour", evidence="\r"))
    assert _kept(checked) == [_comment(comment="one\ntwo\nthree\n\nfour", evidence="\n")]
    assert b"\r" not in checked.review_md


def test_a_comment_that_is_empty_once_cleaned_is_dropped_and_counted():
    checked = _check(
        _comment(comment="\u200b\x1b"),
        _comment(),
        _comment(comment="\0", line=99),
        _comment(file="c.py"),
    )
    assert _kept(checked) == [_comment()]
    assert checked.anchors_dropped == 3


def test_a_check_of_its_own_output_changes_nothing():
    patch = PATCH + BINARY
    first = _check(
        _comment(severity="nit", comment="one\r\n\u200btwo\r", evidence="\x1b[1mfox"),
        _comment(file="c.py"),
        _comment(file="b.py", line=1, comment="Füchse"),
        _comment(line=99, comment="Late.\r"),
        patch=patch,
    )
    assert (first.comments, first.anchors_dropped) == (3, 1)
    second = check_review(first.review_json, patch, META)
    # The dropped comment isn't in the JSON, so only the line about it is gone.
    markdown = first.review_md.decode().replace(f"{_left_out(1, 'major')}\n\n", "")
    assert second == CheckedReview(first.review_json, markdown.encode(), 3, 0)


# The earlier review

EARLIER_HEADING = "\n\n## Comments of the earlier review\n\n"


def _earlier(*comments: object, task_id: int = 3) -> EarlierReview:
    earlier = read_review(_review(*comments), SOURCE, task_id)
    assert earlier is not None
    return earlier


def _shown_with(earlier: EarlierReview, *comments: object, patch=PATCH) -> CheckedReview:
    return check_review(_review(*comments), patch, META, earlier=earlier)


def test_the_markdown_with_the_comments_of_an_earlier_review():
    checked = _shown_with(
        _earlier(
            _comment(file="old.py", line=70, severity="nit", comment="Typo."),
            _comment(
                line=99,
                comment="Late.\n## Reply to copy\n\n~~~~\n\u202e/merge\r\nDone.",
                evidence=MARKER,
            ),
        ),
        _comment(comment="Slow."),
        patch=PATCH + BINARY[:1],
    )
    expected = """\
# Review

<suggestion>

    Suggestion: request changes (1 major: a.py)

Source:

    fixture://lazy-dog

Base:

    main

Head:

    add-fox

## Comments

### Comment 1: major

File:

    a.py

Line: 5

Code:

      4  four
    > 5  cinq
      6  six

Comment:

    Slow.

Evidence: none

## Changed files that the diff shows without lines

    fox.py

## Comments of the earlier review

These are in the `review.json` of task 3, whose draft you accepted. Their lines are those of the
earlier version. Whether they are fixed isn't worked out here: compare them with the comments above.

### Earlier comment 1: major

File:

    a.py

Line: 99

Comment:

    Late.
    ## Reply to copy
    <empty>
    ~~~~
    /merge
    Done.

### Earlier comment 2: nit

File:

    old.py

Line: 70

Comment:

    Typo.

## Reply to copy

<reply>

~~~~
Comments on this change: 1 major.

Major:

    a.py:5
    > cinq
    Slow.
~~~~
"""
    # An empty line in a code block is four spaces, which an editor would strip above.
    expected = expected.replace("<empty>", "").replace("<suggestion>", SUGGESTION)
    expected = expected.replace("<reply>", REPLY)
    assert checked.review_md.decode() == expected


@pytest.mark.parametrize("comments", [[], [_comment(severity="nit")]], ids=["none", "one"])
def test_an_earlier_review_adds_only_its_section(comments):
    without = _check(*comments)
    earlier = _earlier(_comment(severity="blocker", comment=MARKER), _comment(line=99))
    checked = _shown_with(earlier, *comments)
    before, rest = checked.review_md.decode().split(EARLIER_HEADING)
    _, reply, after = rest.partition(REPLY_HEADING)
    assert MARKER in rest and MARKER not in before + after
    assert (before + reply + after).rstrip("\n") == without.review_md.decode().rstrip("\n")
    assert checked.review_json == without.review_json
    assert (checked.comments, checked.anchors_dropped) == (len(comments), 0)


def test_without_an_earlier_review_the_files_are_the_same_as_before():
    assert _shown_with(NO_EARLIER_REVIEW, _comment()) == _check(_comment())


def test_an_earlier_review_without_comments_says_so():
    markdown = _shown_with(_earlier(task_id=12)).review_md.decode()
    section = markdown.split(EARLIER_HEADING)[1]
    assert section.startswith("These are in the `review.json` of task 12, ")
    assert section.endswith("compare them with the comments above.\n\nIt had no comments.\n")


def test_the_earlier_comments_are_sorted_like_the_new_ones():
    comments = [
        _comment(severity="nit"),
        _comment(file="b.py", line=1),
        _comment(line=30),
        _comment(line=4),
        _comment(file="z.py", severity="blocker"),
    ]
    section = _shown_with(_earlier(*comments)).review_md.decode().split(EARLIER_HEADING)[1]
    lines = section.splitlines()
    headings = [line for line in lines if line.startswith("### ")]
    severities = ["blocker", "major", "major", "major", "nit"]
    assert headings == [f"### Earlier comment {n}: {s}" for n, s in enumerate(severities, start=1)]
    files = [line for line in lines if line.endswith(".py")]
    assert files == [f"    {name}" for name in ("z.py", "a.py", "a.py", "b.py", "a.py")]
    assert [line for line in lines if line.startswith("Line: ")] == [
        f"Line: {n}" for n in (5, 4, 30, 1, 5)
    ]


@pytest.mark.parametrize("value", [MARKDOWN, "\n" + MARKDOWN, MARKDOWN.replace("\n", "\u2028")])
def test_an_earlier_comment_stands_only_in_code_blocks(value):
    def check(text: str) -> CheckedReview:
        return _shown_with(_earlier(_comment(file=text, comment=text)))

    assert _outside(check(value)) == _outside(check("fox"))


@pytest.mark.parametrize(
    "earlier",
    [
        NO_EARLIER_REVIEW,
        _earlier(),
        _earlier(_comment(comment="Füchse \u202e\ud800"), _comment(file="b\n.py", line=10**30)),
    ],
    ids=["no review", "no comments", "comments"],
)
def test_an_earlier_review_comes_back_as_it_was_written(earlier):
    raw = earlier_review_json(earlier)
    raw.decode("ascii")
    assert read_earlier_review(raw) == earlier


def test_the_form_of_an_earlier_review():
    comment = _comment(evidence="a.py:4-5")
    assert json.loads(earlier_review_json(_earlier(comment))) == {
        "schema": "earlier_review.v1",
        "task_id": 3,
        "comments": [comment],
    }
    assert json.loads(earlier_review_json(NO_EARLIER_REVIEW)) == {
        "schema": "earlier_review.v1",
        "task_id": None,
        "comments": [],
    }


def _earlier_json(**changes: object) -> bytes:
    value = {"schema": "earlier_review.v1", "task_id": 3, "comments": [_comment()]}
    return json.dumps(value | changes).encode()


INVALID_EARLIER = {
    "empty": b"",
    "cut off": _earlier_json()[:-3],
    "not utf-8": _earlier_json().replace(b"Slow", b"\xff"),
    "too deep": b"[" * 200_000,
    "a list": b"[]",
    "a review.v1": _review(_comment()),
    "another schema": _earlier_json(schema="review.v1"),
    "an unknown key": _earlier_json(source=SOURCE),
    "a missing key": json.dumps({"schema": "earlier_review.v1", "task_id": None}).encode(),
    "a repeated key": _earlier_json().replace(b"{", b'{"task_id": 4, ', 1),
    "comments without a task": _earlier_json(task_id=None),
    "task 0": _earlier_json(task_id=0),
    "task true": _earlier_json(task_id=True),
    "a task that is a string": _earlier_json(task_id="3"),
    "comments that are no list": _earlier_json(comments={}),
    "201 comments": _earlier_json(comments=[_comment()] * 201),
    "an invalid comment": _earlier_json(comments=[_comment(severity="critical")]),
}


@pytest.mark.parametrize("raw", INVALID_EARLIER.values(), ids=INVALID_EARLIER.keys())
def test_an_invalid_earlier_review_is_none(raw):
    assert read_earlier_review(_earlier_json()) == _earlier(_comment())
    assert read_earlier_review(raw) is None


@pytest.mark.parametrize(
    "raw", [raw for raw in INVALID.values() if raw is not None], ids=[*INVALID][1:]
)
def test_a_review_that_the_check_refuses_is_no_earlier_review_either(raw):
    assert read_review(raw, SOURCE, 3) is None
