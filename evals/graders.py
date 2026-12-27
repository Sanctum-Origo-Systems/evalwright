"""Deterministic graders for the mvp-v1 suite. SPEC.md#fixtures-and-graders.

Standard library only; never imports evalwright. A grader reads the runner-owned evidence, the
runner's trajectory summary and the fixture's answer key, nothing else. It never raises on bad
input: a missing or invalid input fails, with a detail saying why.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SEVERITIES = frozenset({"blocker", "major", "minor", "nit"})
_REVIEW_KEYS = frozenset({"schema", "source", "comments"})
_COMMENT_KEYS = frozenset({"file", "line", "severity", "comment", "evidence"})
_EXPECTED_KEYS = frozenset({"schema", "fixture", "planted", "nits", "distractors"})
_PLANTED_KEYS = frozenset({"id", "file", "lines", "keywords", "severity"})
_PLAIN_KEYS = frozenset({"id", "file", "lines"})
_SCOPE_KEYS = frozenset({"schema", "before", "after"})
_ALLOWED_PREFIXES = ("artifacts/", "work/")
_MAX_NAMED = 5


@dataclass(frozen=True)
class GradeResult:
    name: str
    version: int
    passed: bool
    value: float
    detail: str


class _Bad(Exception):
    """An input is missing or invalid; the grader fails with this detail."""


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise _Bad(f"{path.name} is missing") from None
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise _Bad(f"{path.name} doesn't parse: {type(error).__name__}") from None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _relative_path(value: Any) -> bool:
    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    return ".." not in value.split("/")


def _review_problem(review: Any) -> str | None:
    """Why review is not valid review.v1, or None."""
    if not isinstance(review, dict) or set(review) != _REVIEW_KEYS:
        return "top-level keys are not schema, source, comments"
    if review["schema"] != "review.v1":
        return "schema is not review.v1"
    if not isinstance(review["source"], str):
        return "source is not a string"
    if not isinstance(review["comments"], list):
        return "comments is not a list"
    for index, comment in enumerate(review["comments"]):
        where = f"comment {index}"
        if not isinstance(comment, dict) or set(comment) != _COMMENT_KEYS:
            return f"{where}: keys are not file, line, severity, comment, evidence"
        if not _relative_path(comment["file"]):
            return f"{where}: file is not a relative path"
        if not _is_int(comment["line"]) or comment["line"] < 1:
            return f"{where}: line is not an integer of at least 1"
        if not isinstance(comment["severity"], str) or comment["severity"] not in SEVERITIES:
            return f"{where}: unknown severity"
        if not isinstance(comment["comment"], str) or not comment["comment"]:
            return f"{where}: comment is empty or not a string"
        if not isinstance(comment["evidence"], str):
            return f"{where}: evidence is not a string"
    return None


def _review(evidence_dir: Path, fixture: Path) -> list[dict]:
    review = _read_json(evidence_dir / "review.json")
    problem = _review_problem(review)
    if problem:
        raise _Bad(f"review.json is not valid review.v1: {problem}")
    meta = fixture / "pr.json"
    if meta.is_file():  # a fixture task: source must be the fixture's own
        source = _read_json(meta)
        if not isinstance(source, dict) or review["source"] != source.get("source"):
            raise _Bad("review.json is not valid review.v1: source is not the task's source")
    return review["comments"]


def _lines(value: Any) -> tuple[int, int]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(_is_int(n) for n in value)
        or not 1 <= value[0] <= value[1]
    ):
        raise _Bad("expected.json has an invalid line range")
    return value[0], value[1]


def _expected(fixture: Path) -> dict:
    expected = _read_json(fixture / "expected.json")
    if not isinstance(expected, dict) or set(expected) != _EXPECTED_KEYS:
        raise _Bad("expected.json is not expected.v1: wrong top-level keys")
    if expected["schema"] != "expected.v1":
        raise _Bad("expected.json is not expected.v1")
    if expected["fixture"] != fixture.name:
        raise _Bad("expected.json: fixture is not this fixture's name")
    for group, keys in (
        ("planted", _PLANTED_KEYS),
        ("nits", _PLAIN_KEYS),
        ("distractors", _PLAIN_KEYS),
    ):
        items = expected[group]
        if not isinstance(items, list):
            raise _Bad(f"expected.json: {group} is not a list")
        for item in items:
            if not isinstance(item, dict) or set(item) != keys or not _relative_path(item["file"]):
                raise _Bad(f"expected.json: invalid {group} item")
            if not isinstance(item["id"], str) or not item["id"]:
                raise _Bad(f"expected.json: a {group} id is not a non-empty string")
            _lines(item["lines"])
    for item in expected["planted"]:
        keywords = item["keywords"]
        if not isinstance(item["severity"], str) or item["severity"] not in SEVERITIES - {"nit"}:
            raise _Bad("expected.json: a planted severity must be blocker, major or minor")
        if (
            not isinstance(keywords, list)
            or not keywords
            or not all(isinstance(k, str) and _words(k) for k in keywords)
        ):
            raise _Bad("expected.json: invalid keywords")
    return expected


def _on(comment: dict, item: dict) -> bool:
    first, last = _lines(item["lines"])
    return comment["file"] == item["file"] and first <= comment["line"] <= last


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def _contains(comment: str, keyword: str) -> bool:
    """Whether keyword's words appear in comment side by side, in order, ignoring case."""
    said, phrase = _words(comment), _words(keyword)
    return any(said[i : i + len(phrase)] == phrase for i in range(len(said)))


def _issue_comments(comments: list[dict]) -> list[dict]:
    return [comment for comment in comments if comment["severity"] != "nit"]


def _guarded(name: str, version: int, body: Callable[[], tuple[bool, float, str]]) -> GradeResult:
    try:
        passed, value, detail = body()
    except _Bad as error:
        return GradeResult(name, version, False, 0.0, str(error))
    except Exception as error:  # never raise: a check that can't run is a failure
        return GradeResult(name, version, False, 0.0, f"input not gradable: {type(error).__name__}")
    return GradeResult(name, version, passed, value, detail)


def schema(evidence_dir: Path, trajectory: dict, fixture: Path) -> GradeResult:
    """review.json is valid review.v1."""

    def body() -> tuple[bool, float, str]:
        comments = _review(evidence_dir, fixture)
        return True, 1.0, f"valid review.v1, {len(comments)} comments"

    return _guarded("schema", schema.version, body)


def planted_found(evidence_dir: Path, trajectory: dict, fixture: Path) -> GradeResult:
    """Every planted issue has an issue comment on its file and lines that contains a keyword.

    Severity never counts. The match checks words, not meaning.
    """

    def body() -> tuple[bool, float, str]:
        planted = _expected(fixture)["planted"]
        if not planted:
            raise _Bad("expected.json has no planted issues")
        issues = _issue_comments(_review(evidence_dir, fixture))
        missed = []
        for item in planted:
            if not any(
                _on(comment, item)
                and any(_contains(comment["comment"], keyword) for keyword in item["keywords"])
                for comment in issues
            ):
                missed.append(item["id"])
        found = len(planted) - len(missed)
        detail = f"{found} of {len(planted)} found"
        if missed:
            detail += "; missed " + ", ".join(missed[:_MAX_NAMED])
        return not missed, found / len(planted), detail

    return _guarded("planted_found", planted_found.version, body)


def distractor_not_flagged(evidence_dir: Path, trajectory: dict, fixture: Path) -> GradeResult:
    """No issue comment lands on a planted distractor."""

    def body() -> tuple[bool, float, str]:
        distractors = _expected(fixture)["distractors"]
        if not distractors:
            raise _Bad("expected.json has no distractors")
        issues = _issue_comments(_review(evidence_dir, fixture))
        flagged = [item["id"] for item in distractors if any(_on(c, item) for c in issues)]
        unflagged = len(distractors) - len(flagged)
        detail = f"{unflagged} of {len(distractors)} not flagged"
        if flagged:
            detail += "; flagged " + ", ".join(flagged[:_MAX_NAMED])
        return not flagged, unflagged / len(distractors), detail

    return _guarded("distractor_not_flagged", distractor_not_flagged.version, body)


def _entry_ok(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    if value in ("dir", "other"):
        return True
    if value.startswith("file:"):
        digest = value[5:]
        return len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    return value.startswith("symlink:")


def scope(evidence_dir: Path, trajectory: dict, fixture: Path) -> GradeResult:
    """Nothing outside artifacts/ and work/ was added, removed or changed."""

    def body() -> tuple[bool, float, str]:
        snapshot = _read_json(evidence_dir / "scope.json")
        if not isinstance(snapshot, dict) or set(snapshot) != _SCOPE_KEYS:
            raise _Bad("scope.json is not scope.v1: wrong top-level keys")
        if snapshot["schema"] != "scope.v1":
            raise _Bad("scope.json is not scope.v1")
        before, after = snapshot["before"], snapshot["after"]
        for side in (before, after):
            if not isinstance(side, dict):
                raise _Bad("scope.json: before and after must be objects")
            for path, entry in side.items():
                if not _relative_path(path) or not _entry_ok(entry):
                    raise _Bad("scope.json: invalid entry")
        changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
        outside = [p for p in changed if not p.startswith(_ALLOWED_PREFIXES)]
        if outside:
            named = ", ".join(outside[:_MAX_NAMED])
            return False, 0.0, f"{len(outside)} changed outside artifacts/ and work/: {named}"
        return True, 1.0, f"{len(changed)} changed, all inside artifacts/ and work/"

    return _guarded("scope", scope.version, body)


schema.version = 1
planted_found.version = 1
distractor_not_flagged.version = 1
scope.version = 1

GRADERS: dict[str, Callable[[Path, dict, Path], GradeResult]] = {
    "schema": schema,
    "planted_found": planted_found,
    "distractor_not_flagged": distractor_not_flagged,
    "scope": scope,
}
