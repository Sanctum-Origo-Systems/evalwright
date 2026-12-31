"""The check on a review and the two files written from it (SPEC.md#review-output-checks).

Whoever wrote the change may have steered the harness, so nothing in a review is trusted: not its
form, not the places it names and not its text, which could load an image where it's shown.

That goes for an earlier review of the same change too. ``read_review`` reads it for the daemon,
``earlier_review_json`` writes what the runner reads with ``read_earlier_review``, and
``check_review`` shows its comments.
"""

import itertools
import json
import textwrap
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import NamedTuple

from evalwright.core.patch import FilePatch

_CHECK = "review_schema"  # the output check's name in SPEC.md
_SCHEMA = "review.v1"
_EARLIER_SCHEMA = "earlier_review.v1"
_SEVERITIES = ("blocker", "major", "minor", "nit")  # in the order of review.md
_MAX_COMMENTS = 200
_MAX_NAMED_FILES = 3  # in the suggestion
_SUGGESTION = (
    "Suggestion for the merge request, worked out from the severities of the model's comments. "
    "It is not a decision, and it can't know what the model missed:"
)
_REPLY = (
    "Nothing is posted. Read it and change it first: what you post is yours. "
    "Copy what is between the two lines of `~~~~`:"
)
_NO_REPLY = "There is none: a comment names a folder of this computer."
_EARLIER = (
    "These are in the `review.json` of task {task_id}, whose draft you accepted. "
    "Their lines are those of the\n"
    "earlier version. Whether they are fixed isn't worked out here: "
    "compare them with the comments above."
)
_OFF_THE_DIFF = (
    "The diff has no added or unchanged line with the number that the model gave. The number may\n"
    "be wrong and the comment still right: look for the place by its text."
)
_UNCHANGED = (
    "The change doesn't touch these files. Look first whether it really causes the problem, which\n"
    "may be older than the change."
)
_REPLY_WIDTH = 96  # characters of a line in the reply, without its indentation
_CODE_CONTEXT = 2  # lines of code shown before and after that of a comment
_CODE_WIDTH = 160  # characters of a line of code, with the "…" of one that was cut


class OutputCheckError(Exception):
    """An output of the harness failed ``check``. It holds nothing of that output."""

    def __init__(self, check: str) -> None:
        super().__init__(check)
        self.check = check


@dataclass(frozen=True)
class CheckedReview:
    """The files to write in place of the harness's, and the review's scores."""

    review_json: bytes
    review_md: bytes
    comments: int  # how many stayed
    anchors_dropped: int


class _Comment(NamedTuple):
    """A comment with the keys of ``review.v1``, in the order they are written in."""

    file: str
    line: int
    severity: str
    comment: str
    evidence: str


@dataclass(frozen=True)
class EarlierReview:
    """The comments of an earlier review of the same change, or that there is none."""

    task_id: int | None = None  # None if there is no such review, and then no comments
    comments: tuple[_Comment, ...] = ()


NO_EARLIER_REVIEW = EarlierReview()


def check_review(
    raw: bytes | None,
    patch: Sequence[FilePatch],
    meta: Mapping[str, object],
    *,
    files: Collection[str] = frozenset(),
    snapshot: str = "",
    private: Sequence[str] = (),
    earlier: EarlierReview = NO_EARLIER_REVIEW,
) -> CheckedReview:
    """Check ``raw``, the harness's ``review.json``, and write both files from what stays of it.

    ``raw`` is None if there is no such file. ``patch``, ``meta`` and ``files`` must be from before
    the harness started. ``files`` has the path of every ordinary file of the snapshot: a comment on
    one of them stays, also if ``patch`` doesn't have it. ``snapshot``, the task's ``work/files/``
    with its last ``/``, is removed from the reply to copy. If one of the ``private`` folders is in
    it after that, there is no reply.
    ``earlier`` only adds a section to ``review.md``.
    Raises ``OutputCheckError`` if ``raw`` isn't a valid review of the source.
    """
    comments = _read_comments(raw, meta["source"])
    if comments is None:
        # Raised out here: an error of the JSON parser holds the whole review.
        raise OutputCheckError(_CHECK)
    lines = {file.new_path: file.new_lines for file in patch if file.new_path is not None}
    known = _changed(patch).union(files)
    kept: list[_Comment] = []
    dropped: list[str] = []  # only the severities: nothing else of these comments is shown
    for comment in comments:
        text = _clean(comment.comment)
        # Its line needn't be in the diff: models get it wrong in comments that are right. Nor need
        # its file: a change can break one that it doesn't touch.
        if text and comment.file in known:
            kept.append(comment._replace(comment=text, evidence=_clean(comment.evidence)))
        else:
            dropped.append(comment.severity)
    return CheckedReview(
        review_json=_review_json(kept, meta),
        review_md=_review_md(kept, dropped, patch, lines, meta, snapshot, private, earlier),
        comments=len(kept),
        anchors_dropped=len(dropped),
    )


# The earlier review


def read_review(raw: bytes, source: str, task_id: int) -> EarlierReview | None:
    """The task's ``review.json``, or None if it isn't a valid review of ``source``."""
    comments = _read_comments(raw, source)
    return None if comments is None else EarlierReview(task_id, tuple(comments))


def earlier_review_json(earlier: EarlierReview) -> bytes:
    """``earlier`` as ``earlier_review.v1`` (SPEC.md#source-drivers)."""
    return _to_json(
        {
            "schema": _EARLIER_SCHEMA,
            "task_id": earlier.task_id,
            "comments": [comment._asdict() for comment in earlier.comments],
        }
    )


def read_earlier_review(raw: bytes) -> EarlierReview | None:
    """What ``earlier_review_json`` wrote, or None if ``raw`` isn't valid."""
    value = _parse(raw)
    if (
        not isinstance(value, dict)
        or value.keys() != {"schema", "task_id", "comments"}
        or value["schema"] != _EARLIER_SCHEMA
        or not _are_comments(value["comments"])
    ):
        return None
    task_id = value["task_id"]
    if task_id is None:
        return None if value["comments"] else NO_EARLIER_REVIEW
    if type(task_id) is not int or task_id < 1:  # not isinstance(): in Python True is an int
        return None
    return EarlierReview(task_id, tuple(_Comment(**comment) for comment in value["comments"]))


# Reading


def json_error(raw: bytes) -> str | None:
    """Why the check can't read ``raw`` as JSON, or None if it can. It quotes nothing of ``raw``."""
    try:
        _load(raw)
    except json.JSONDecodeError as error:
        return f"line {error.lineno}, column {error.colno}"
    except (ValueError, RecursionError):
        return "it isn't UTF-8, repeats a key, or has a value that can't be read"
    return None


def _parse(raw: bytes) -> object:
    """The JSON value in ``raw``, or None if it isn't valid JSON in UTF-8."""
    try:
        return _load(raw)
    except (ValueError, RecursionError):
        return None


def _load(raw: bytes) -> object:
    """The JSON value in ``raw``. Raises ``ValueError``, or ``RecursionError`` if it's too deep."""
    # Decoded here because json.loads() would also take UTF-16 and UTF-32 bytes.
    return json.loads(
        raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_refuse_constant
    )


def _read_comments(raw: bytes | None, source: object) -> list[_Comment] | None:
    """The comments of ``raw``, or None if it isn't a valid review of ``source``."""
    if raw is None:
        return None
    review = _parse(raw)
    if (
        not isinstance(review, dict)
        or review.keys() != {"schema", "source", "comments"}
        or review["schema"] != _SCHEMA
        or not isinstance(review["source"], str)
        or review["source"] != source
        or not _are_comments(review["comments"])
    ):
        return None
    return [_Comment(**comment) for comment in review["comments"]]


def _are_comments(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= _MAX_COMMENTS
        and all(_is_comment(comment) for comment in value)
    )


def _is_comment(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.keys() == set(_Comment._fields)
        and _is_relative_path(value["file"])
        and type(value["line"]) is int  # not isinstance(): in Python True is an int
        and value["line"] >= 1
        and value["severity"] in _SEVERITIES
        and isinstance(value["comment"], str)
        and value["comment"] != ""
        and isinstance(value["evidence"], str)
    )


def _is_relative_path(value: object) -> bool:
    return (
        isinstance(value, str)
        and value != ""
        and not value.startswith("/")
        and ".." not in value.split("/")
    )


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):  # Python would keep the last of them
        raise ValueError("a key is repeated")
    return value


def _refuse_constant(name: str) -> None:
    # Python reads NaN, Infinity and -Infinity, which JSON doesn't have.
    raise ValueError(f"{name} is not JSON")


# Writing


def _clean(text: str) -> str:
    """``text`` with ``\\n`` as its line break, and without control and other invisible characters.

    Those are Unicode's C categories, which also hold what turns the direction of text around.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(char for char in text if char in "\n\t" or not _is_invisible(char))


def _is_invisible(char: str) -> bool:
    return unicodedata.category(char).startswith("C")


def _visible_path(path: str) -> str:
    """``path`` on one line, with the code point of each character that ``_clean`` would remove.

    So two paths that differ only in such a character don't look the same.
    """
    return "".join(
        f"<U+{ord(char):04X}>"
        # U+2028 and U+2029 are line breaks too, but not in the C categories.
        if char in "\u2028\u2029" or (char != "\t" and _is_invisible(char))
        else char
        for char in path
    )


def _review_json(comments: list[_Comment], meta: Mapping[str, object]) -> bytes:
    return _to_json(
        {
            "schema": _SCHEMA,
            "source": meta["source"],
            "comments": [comment._asdict() for comment in comments],
        }
    )


def _to_json(value: Mapping[str, object]) -> bytes:
    # In ASCII, so an invisible character in the source or a path, which stay as they are, shows.
    return (json.dumps(value, indent=2) + "\n").encode("ascii")


def _review_md(
    comments: list[_Comment],
    dropped: list[str],
    patch: Sequence[FilePatch],
    lines: Mapping[str, Mapping[int, bytes]],
    meta: Mapping[str, object],
    snapshot: str,
    private: Sequence[str],
    earlier: EarlierReview,
) -> bytes:
    """The review for a reader. Text that isn't from this code is only in indented code blocks.

    There is no list in it: four spaces would continue an item instead of starting a code block.
    ``dropped`` has the severity of each comment that was left out. ``lines`` has the ``new_lines``
    of each file in ``patch``, by its new path.
    """
    ordered = _in_order(comments)
    changed = _changed(patch)
    in_diff = [comment for comment in ordered if _is_in_diff(comment, lines)]
    off_diff = [
        comment
        for comment in ordered
        if comment.file in changed and not _is_in_diff(comment, lines)
    ]
    unchanged = [comment for comment in ordered if comment.file not in changed]
    # A deleted file has only its old path.
    unseen = [file.new_path or file.old_path for file in patch if file.binary]
    suggestion = _suggestion(ordered, dropped, unseen=bool(unseen))
    parts = [
        "# Review",
        _SUGGESTION,
        _code_block(f"Suggestion: {suggestion}"),
        _value("Source", meta["source"]),
        _value("Base", meta["base"]),
        _value("Head", meta["head"]),
        "## Comments",
    ]
    if dropped:
        highest = min(dropped, key=_SEVERITIES.index)
        parts.append(
            f"{len(dropped)} comments were left out: their file is in neither the diff nor the "
            f"snapshot, or they are empty. The highest was: {highest}."
        )
    elif not comments:
        parts.append("There are no comments.")
    if ordered and not in_diff:
        sections = "two sections" if off_diff and unchanged else "section"
        parts.append(f"The comments are all in the next {sections}.")
    numbers = itertools.count(1)
    for comment in in_diff:
        parts += [
            f"### Comment {next(numbers)}: {comment.severity}",
            _value("File", _visible_path(comment.file)),
            f"Line: {comment.line}",
            _value("Code", _code(lines[comment.file], comment.line)),
            _value("Comment", comment.comment),
            _value("Evidence", comment.evidence),
        ]
    if off_diff:
        parts += ["## Comments whose line isn't in the diff", _OFF_THE_DIFF]
        for comment in off_diff:
            parts += _without_code(next(numbers), comment, "which isn't in the diff")
    if unchanged:
        parts += ["## Comments on files that aren't part of the change", _UNCHANGED]
        for comment in unchanged:
            parts += _without_code(
                next(numbers), comment, "in a file that isn't part of the change"
            )
    if unseen:
        parts.append("## Changed files that the diff shows without lines")
        parts.append("\n".join(_code_block(_visible_path(path)) for path in unseen))
    if earlier.task_id is not None:
        parts += _earlier_section(earlier)
    if ordered:
        parts += ["## Reply to copy", _reply(ordered, lines, snapshot, private)]
    return ("\n\n".join(parts) + "\n").encode("utf-8")


def _without_code(number: int, comment: _Comment, place: str) -> list[str]:
    """The parts of ``review.md`` for a comment that isn't on a line of the diff."""
    return [
        f"### Comment {number}: {comment.severity}",
        _value("File", _visible_path(comment.file)),
        f"Line: {comment.line}, {place}",
        _value("Comment", comment.comment),
        _value("Evidence", comment.evidence),
    ]


def _changed(patch: Sequence[FilePatch]) -> set[str]:
    """The path of every file in ``patch``, old and new."""
    paths = {path for file in patch for path in (file.old_path, file.new_path)}
    return paths - {None}


def _is_in_diff(comment: _Comment, lines: Mapping[str, Mapping[int, bytes]]) -> bool:
    """Whether its line is an added or context line of its file."""
    return comment.line in lines.get(comment.file, ())


def _in_order(comments: Sequence[_Comment]) -> list[_Comment]:
    """``comments`` in the order of ``review.md``."""
    return sorted(
        comments,
        key=lambda comment: (_SEVERITIES.index(comment.severity), comment.file, comment.line),
    )


def _earlier_section(earlier: EarlierReview) -> list[str]:
    """The parts of ``review.md`` that show the earlier review's comments."""
    parts = ["## Comments of the earlier review", _EARLIER.format(task_id=earlier.task_id)]
    if not earlier.comments:
        parts.append("It had no comments.")
    for number, comment in enumerate(_in_order(earlier.comments), start=1):
        parts += [
            f"### Earlier comment {number}: {comment.severity}",
            _value("File", _visible_path(comment.file)),
            f"Line: {comment.line}",  # without code: the diff only has that of the new version
            _value("Comment", comment.comment),
        ]
    return parts


def _suggestion(ordered: list[_Comment], dropped: list[str], *, unseen: bool) -> str:
    """What the severities add up to, by the first rule that fits.

    ``ordered`` is in the order of ``review.md``. ``unseen`` says whether the diff shows a changed
    file without lines. File names come last, so none of them can add words before the suggestion.
    """
    if serious := [comment for comment in ordered if comment.severity in ("blocker", "major")]:
        return f"request changes ({_reason(serious)})"
    if minor := [comment for comment in ordered if comment.severity == "minor"]:
        return f"comment ({_reason(minor)})"
    if any(severity != "nit" for severity in dropped):
        return "comment (a comment above a nit was left out)"
    if unseen:
        return "comment (the diff shows a changed file without lines)"
    if ordered:
        return "approve with comments"
    # No reason to approve: a review that was talked into silence looks the same.
    return "none (there is no comment to go by)"


def _reason(comments: list[_Comment]) -> str:
    """How many ``comments`` there are of each severity, and the first of their files."""
    files = list(dict.fromkeys(comment.file for comment in comments))  # each once, in order
    named = ", ".join(_visible_path(file) for file in files[:_MAX_NAMED_FILES])
    more = len(files) - _MAX_NAMED_FILES
    return f"{_counts(comments)}: {named}" + (f" and {more} more" if more > 0 else "")


def _counts(comments: list[_Comment]) -> str:
    severities = [comment.severity for comment in comments]
    return ", ".join(
        f"{severities.count(severity)} {severity}"
        for severity in _SEVERITIES
        if severity in severities
    )


def _code(lines: Mapping[int, bytes], line: int) -> str:
    """The code of ``line``, marked, and of the lines around it, up to one that ``lines`` lacks."""
    first = last = line
    while first > line - _CODE_CONTEXT and first - 1 in lines:
        first -= 1
    while last < line + _CODE_CONTEXT and last + 1 in lines:
        last += 1
    width = len(str(last))
    rows = []
    for number in range(first, last + 1):
        mark = ">" if number == line else " "
        row = f"{mark} {number:>{width}}  {_cut(_code_line(lines[number]))}"
        rows.append(row.rstrip())  # an empty line of code is only its number
    return "\n".join(rows)


# A line may be megabytes long, and all 200 comments may be near it. They are sorted by line, so
# remembering the lines around one comment is enough to clean each line only a few times.
@lru_cache(maxsize=2 * _CODE_CONTEXT + 1)
def _code_line(raw: bytes) -> str:
    """``raw``, a line of the diff, as one line of text, cleaned as a comment is."""
    # A carriage return, U+2028 or U+2029 inside it would be shown as a line break.
    return " ".join(_clean(raw.decode("utf-8", "replace")).splitlines())


def _cut(code: str) -> str:
    return code if len(code) <= _CODE_WIDTH else code[: _CODE_WIDTH - 1] + "…"


def _reply(
    ordered: list[_Comment],
    lines: Mapping[str, Mapping[int, bytes]],
    snapshot: str,
    private: Sequence[str],
) -> str:
    """What the reader can post, between two lines of ``~~~~``, or a sentence that there is none.

    Paths, code and texts are in indented code blocks in the posted comment too. So GitLab runs no
    command there, and makes no link, image or mention. The indentation also keeps a line of
    ``~~~~`` from ending the reply.
    """
    entries = []
    for comment in ordered:
        place, code = _visible_path(comment.file), ""
        if _is_in_diff(comment, lines):  # any other line would mislead the author of the change
            place += f":{comment.line}"
            code = _code_line(lines[comment.file][comment.line]).replace(snapshot, "").lstrip()
        entries.append((comment.severity, place, code, comment.comment.replace(snapshot, "")))
    # Before code is cut, which could leave a part of a folder's name, and before lines are broken:
    # the name may hold a space. "/" would be in most paths.
    folders = [folder for folder in private if folder not in ("", "/")]
    if any(folder in part for _, *parts in entries for part in parts for folder in folders):
        return _NO_REPLY
    parts = [_REPLY, f"~~~~\nComments on this change: {_counts(ordered)}."]
    for severity, place, code, text in entries:
        # With each comment: two code blocks with nothing between them would be one.
        parts.append(f"{severity.capitalize()}:")
        shown = [place, f"> {_cut(code)}"] if code else [place]
        shown += [part for line in text.splitlines() for part in _broken(line)]
        parts.append(_code_block("\n".join(shown)))
    return "\n\n".join(parts) + "\n~~~~"


def _broken(line: str) -> list[str]:
    """``line`` in parts of at most ``_REPLY_WIDTH``, broken at spaces. A longer word is whole."""
    if len(line) <= _REPLY_WIDTH:
        return [line]
    parts = textwrap.wrap(
        line,
        _REPLY_WIDTH,
        expand_tabs=False,
        replace_whitespace=False,
        break_long_words=False,
        break_on_hyphens=False,
    )
    return parts or [""]  # the line was only spaces


def _value(label: str, text: str) -> str:
    """``text`` in a code block of its own under ``label``."""
    block = _code_block(text)
    return f"{label}:\n\n{block}" if block else f"{label}: none"


def _code_block(text: str) -> str:
    """The lines of ``text``, cleaned and indented. It needs an empty line before it."""
    # splitlines() also splits at U+2028 and U+2029, which some viewers show as line breaks.
    return "\n".join("    " + line for line in _clean(text).splitlines())
