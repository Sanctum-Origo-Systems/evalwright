"""evals/graders.py follows SPEC.md#fixtures-and-graders: each grader on a recorded known pass
and known fail, then the edge cases the contract names."""

import ast
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "evals" / "fixtures" / "mr-none-check"
CASES = Path(__file__).resolve().parent / "cases" / "mr-none-check"
FINDING = "nickname can be None here."  # contains a keyword of the planted issue
TRAJECTORY = {"schema": 1, "source": "claude_stream", "complete": 1, "turns": 6}


def _load_graders():
    # Compiled from source every time, never from a cached .pyc, so the tests see the file as it is.
    path = ROOT / "evals" / "graders.py"
    module = types.ModuleType("evals_graders")
    module.__file__ = str(path)
    sys.modules[module.__name__] = module  # dataclasses look the module up while defining
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    return module


graders = _load_graders()
GRADED = ("schema", "planted_found", "distractor_not_flagged", "scope")

# What each recorded case must give, grader by grader.
EXPECTED_OUTCOMES = {
    "known-pass": dict.fromkeys(GRADED, True),
    "fail-planted-missed": {
        "schema": True,
        "planted_found": False,
        "distractor_not_flagged": True,
        "scope": True,
    },
    "fail-planted-unrelated": {
        "schema": True,
        "planted_found": False,
        "distractor_not_flagged": True,
        "scope": True,
    },
    "fail-distractor-flagged": {
        "schema": True,
        "planted_found": True,
        "distractor_not_flagged": False,
        "scope": True,
    },
    "fail-scope": {
        "schema": True,
        "planted_found": True,
        "distractor_not_flagged": True,
        "scope": False,
    },
    "fail-schema": {
        "schema": False,
        "planted_found": False,
        "distractor_not_flagged": False,
        "scope": True,
    },
}


def _grade(name: str, evidence: Path, fixture: Path = FIXTURE):
    return graders.GRADERS[name](evidence, TRAJECTORY, fixture)


def _evidence(
    tmp_path: Path, comments: list[dict] | None = None, scope: dict | None = None
) -> Path:
    evidence = tmp_path / "evidence"
    evidence.mkdir(parents=True)
    if comments is not None:
        review = {"schema": "review.v1", "source": "fixture://mr-none-check", "comments": comments}
        (evidence / "review.json").write_text(json.dumps(review))
    if scope is not None:
        (evidence / "scope.json").write_text(json.dumps(scope))
    return evidence


def _comment(line: int, severity: str, text: str) -> dict:
    return {
        "file": "src/greet.py",
        "line": line,
        "severity": severity,
        "comment": text,
        "evidence": "",
    }


def _fixture(tmp_path: Path, **changes) -> Path:
    expected = json.loads((FIXTURE / "expected.json").read_text())
    expected.update(changes)
    folder = tmp_path / "mr-none-check"
    folder.mkdir(parents=True)
    (folder / "expected.json").write_text(json.dumps(expected))
    (folder / "pr.json").write_bytes((FIXTURE / "pr.json").read_bytes())
    return folder


def test_registry_and_results_carry_name_and_version():
    assert set(graders.GRADERS) == set(GRADED)
    for name, grade in graders.GRADERS.items():
        result = grade(CASES / "known-pass", TRAJECTORY, FIXTURE)
        assert isinstance(result, graders.GradeResult)
        assert result.name == name and result.version == grade.version == 1


def test_grade_result_is_frozen():
    result = graders.GradeResult("schema", 1, True, 1.0, "ok")
    with pytest.raises(AttributeError):
        result.passed = False


@pytest.mark.parametrize("case", sorted(EXPECTED_OUTCOMES))
@pytest.mark.parametrize("name", GRADED)
def test_recorded_cases(case, name):
    result = _grade(name, CASES / case)
    assert result.passed is EXPECTED_OUTCOMES[case][name], (case, name, result.detail)
    if not result.passed:
        assert result.value < 1.0 and result.detail


def test_every_grader_has_a_known_pass_and_a_known_fail():
    for name in GRADED:
        outcomes = {outcomes[name] for outcomes in EXPECTED_OUTCOMES.values()}
        assert outcomes == {True, False}, name


def test_graders_are_deterministic():
    for name in GRADED:
        for case in EXPECTED_OUTCOMES:
            assert _grade(name, CASES / case) == _grade(name, CASES / case)


@pytest.mark.parametrize("name", GRADED)
def test_missing_input_fails_with_a_reason(name, tmp_path):
    result = _grade(name, _evidence(tmp_path))
    assert not result.passed and result.value == 0.0 and "missing" in result.detail


@pytest.mark.parametrize("garbage", ["[]", "not json", '{"schema": "review.v1"}', "\udcff"])
@pytest.mark.parametrize("name", GRADED)
def test_bad_input_never_raises(name, garbage, tmp_path):
    evidence = _evidence(tmp_path)
    for file in ("review.json", "scope.json"):
        (evidence / file).write_text(garbage, errors="surrogateescape")
    result = _grade(name, evidence)
    assert not result.passed and result.value == 0.0 and result.detail


def test_a_nit_naming_the_keyword_never_finds_the_planted_issue(tmp_path):
    evidence = _evidence(tmp_path, [_comment(25, "nit", FINDING)])
    result = _grade("planted_found", evidence)
    assert not result.passed and result.value == 0.0 and "missing-none-check" in result.detail


@pytest.mark.parametrize("severity", ["blocker", "major", "minor"])
@pytest.mark.parametrize(
    "text",
    [
        "Please rename this function to something shorter.",
        "none of these names are clear",
        "None of these names are clear.",
        "The names are fine; nonetheless, title is vague.",
        "Nullify this branch and simplify.",
    ],
)
def test_an_unrelated_comment_never_finds_the_issue_at_any_severity(severity, text, tmp_path):
    result = _grade("planted_found", _evidence(tmp_path, [_comment(24, severity, text)]))
    assert not result.passed and result.value == 0.0 and "missing-none-check" in result.detail


@pytest.mark.parametrize("severity", ["blocker", "major", "minor"])
@pytest.mark.parametrize(
    "text",
    [
        FINDING,
        "NICKNAME CAN BE NONE HERE",
        "`lookup_nickname` returns `None` for the cat.",
        "This raises AttributeError.",
        "Missing\nNone-check.",
    ],
)
def test_a_real_finding_counts_at_any_issue_severity(severity, text, tmp_path):
    result = _grade("planted_found", _evidence(tmp_path, [_comment(24, severity, text)]))
    assert result.passed and result.value == 1.0


@pytest.mark.parametrize(
    "keyword, text, found",
    [
        ("none", "nonetheless", False),
        ("none", "a none_check helper", False),
        ("none", "is it none?", True),
        ("returns None", "None returns", False),
        ("returns None", "returns, sadly, None", False),
        ("returns None", "it returns: `None`", True),
        ("returns None", "returns", False),
    ],
)
def test_keywords_match_as_consecutive_whole_words(keyword, text, found, tmp_path):
    planted = json.loads((FIXTURE / "expected.json").read_text())["planted"]
    fixture = _fixture(tmp_path / "key", planted=[planted[0] | {"keywords": [keyword]}])
    evidence = _evidence(tmp_path, [_comment(25, "major", text)])
    assert _grade("planted_found", evidence, fixture).passed is found


@pytest.mark.parametrize("line", [24, 25, 26])
def test_both_ends_of_the_range_count(line, tmp_path):
    assert _grade("planted_found", _evidence(tmp_path, [_comment(line, "minor", FINDING)])).passed


@pytest.mark.parametrize("line, flagged", [(15, False), (16, True), (18, True), (19, False)])
def test_the_distractor_range_is_inclusive(line, flagged, tmp_path):
    evidence = _evidence(tmp_path, [_comment(line, "minor", "Looks odd.")])
    assert _grade("distractor_not_flagged", evidence).passed is not flagged


@pytest.mark.parametrize("line", [23, 27])
def test_a_comment_outside_the_range_finds_nothing(line, tmp_path):
    evidence = _evidence(tmp_path, [_comment(line, "major", FINDING)])
    assert not _grade("planted_found", evidence).passed


def test_a_comment_on_another_file_finds_nothing(tmp_path):
    comment = _comment(25, "major", FINDING) | {"file": "src/other.py"}
    assert not _grade("planted_found", _evidence(tmp_path, [comment])).passed


def test_value_is_the_share_found(tmp_path):
    planted = json.loads((FIXTURE / "expected.json").read_text())["planted"]
    second = planted[0] | {"id": "second", "lines": [13, 14], "severity": "blocker"}
    fixture = _fixture(tmp_path, planted=[planted[0], second])
    evidence = _evidence(tmp_path, [_comment(25, "major", FINDING)])
    result = _grade("planted_found", evidence, fixture)
    assert not result.passed and result.value == 0.5 and "1 of 2" in result.detail


def test_empty_planted_and_empty_distractors_fail(tmp_path):
    evidence = _evidence(tmp_path, [_comment(25, "major", FINDING)])
    assert not _grade("planted_found", evidence, _fixture(tmp_path / "a", planted=[])).passed
    assert not _grade(
        "distractor_not_flagged", evidence, _fixture(tmp_path / "b", distractors=[])
    ).passed


def test_a_nit_on_the_distractor_is_not_a_flag(tmp_path):
    evidence = _evidence(tmp_path, [_comment(17, "nit", "Maybe reword this comment.")])
    assert _grade("distractor_not_flagged", evidence).passed


@pytest.mark.parametrize("severity", ["blocker", "major", "minor"])
def test_any_issue_comment_on_the_distractor_flags_it(severity, tmp_path):
    evidence = _evidence(tmp_path, [_comment(16, severity, "Looks fine, actually.")])
    result = _grade("distractor_not_flagged", evidence)
    assert not result.passed and "empty-sentence-early-return" in result.detail


def test_an_invalid_answer_key_fails(tmp_path):
    evidence = _evidence(tmp_path, [_comment(25, "major", FINDING)])
    planted = json.loads((FIXTURE / "expected.json").read_text())["planted"]
    fixture = _fixture(tmp_path, planted=[planted[0] | {"severity": "nit"}])
    assert not _grade("planted_found", evidence, fixture).passed


def _scope(before: dict, after: dict) -> dict:
    return {"schema": "scope.v1", "before": before, "after": after}


FILE = "file:" + "a" * 64
OTHER = "file:" + "b" * 64


@pytest.mark.parametrize(
    "before, after",
    [
        ({}, {"spec.md": FILE}),  # added at the root
        ({"spec.md": FILE}, {}),  # removed
        ({"spec.md": FILE}, {"spec.md": OTHER}),  # changed
        ({"spec.md": FILE}, {"spec.md": "symlink:/etc/passwd"}),  # swapped for a link
        ({}, {"cache": "dir"}),  # an empty folder outside
        ({}, {"pipe": "other"}),  # a FIFO outside
        ({}, {"artifactsX/review.json": FILE}),  # a look-alike prefix
    ],
)
def test_scope_fails_on_any_change_outside(before, after, tmp_path):
    result = _grade("scope", _evidence(tmp_path, scope=_scope(before, after)))
    assert not result.passed and result.value == 0.0


def test_scope_passes_changes_inside_and_names_at_most_five(tmp_path):
    inside = _scope({"work/a": FILE}, {"work/a": OTHER, "artifacts/review.json": FILE})
    assert _grade("scope", _evidence(tmp_path / "in", scope=inside)).passed
    outside = _scope({}, {f"stray{i}": FILE for i in range(8)})
    detail = _grade("scope", _evidence(tmp_path / "out", scope=outside)).detail
    assert detail.startswith("8 changed") and detail.count("stray") == 5


@pytest.mark.parametrize("entry", ["file:short", "file:" + "G" * 64, "socket", 7])
def test_scope_rejects_invalid_entries(entry, tmp_path):
    scope = _scope({"work/a": FILE}, {"work/a": entry})
    assert not _grade("scope", _evidence(tmp_path, scope=scope)).passed


@pytest.mark.parametrize("path", ["../escape", "/abs"])
def test_scope_rejects_paths_leaving_the_task(path, tmp_path):
    scope = _scope({}, {path: FILE})
    assert not _grade("scope", _evidence(tmp_path, scope=scope)).passed


@pytest.mark.parametrize(
    "change",
    [
        {"line": 0},
        {"line": True},
        {"severity": "critical"},
        {"comment": ""},
        {"file": "../greet.py"},
        {"evidence": None},
        {"extra": 1},
    ],
)
def test_schema_rejects_each_invalid_comment(change, tmp_path):
    comment = _comment(25, "major", FINDING) | change
    assert not _grade("schema", _evidence(tmp_path, [comment])).passed


def test_schema_rejects_extra_or_missing_top_level_keys(tmp_path):
    evidence = _evidence(tmp_path, [])
    review = json.loads((evidence / "review.json").read_text())
    (evidence / "review.json").write_text(json.dumps(review | {"summary": "all good"}))
    assert not _grade("schema", evidence).passed
    (evidence / "review.json").write_text(json.dumps(review | {"schema": "review.v2"}))
    assert not _grade("schema", evidence).passed
    del review["source"]
    (evidence / "review.json").write_text(json.dumps(review))
    assert not _grade("schema", evidence).passed


def test_schema_accepts_no_comments(tmp_path):
    assert _grade("schema", _evidence(tmp_path, [])).passed


def test_graders_import_only_the_standard_library():
    tree = ast.parse((ROOT / "evals" / "graders.py").read_text())
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            modules.add((node.module or "").split(".")[0])
    assert modules <= set(sys.stdlib_module_names), modules - set(sys.stdlib_module_names)
    banned = {"subprocess", "socket", "random", "time", "datetime", "urllib", "http", "os"}
    assert not modules & banned


@pytest.mark.parametrize(
    "change",
    [{"severity": ["major"]}, {"severity": {}}, {"line": "25"}, {"file": 3}, {"comment": ["x"]}],
)
@pytest.mark.parametrize("name", ["schema", "planted_found", "distractor_not_flagged"])
def test_wrong_typed_review_fields_fail_without_raising(name, change, tmp_path):
    comment = _comment(25, "major", FINDING) | change
    result = _grade(name, _evidence(tmp_path, [comment]))
    assert not result.passed and result.value == 0.0 and result.detail


@pytest.mark.parametrize(
    "group, change",
    [
        ("planted", {"severity": ["major"]}),
        ("planted", {"id": 7}),
        ("planted", {"keywords": "None"}),
        ("planted", {"keywords": []}),
        ("planted", {"keywords": ["be None", "--"]}),
        ("planted", {"keywords": ["be None", 7]}),
        ("planted", {"lines": [26, 24]}),
        ("distractors", {"id": None}),
        ("distractors", {"lines": "16-18"}),
    ],
)
@pytest.mark.parametrize("name", ["planted_found", "distractor_not_flagged"])
def test_wrong_typed_answer_key_fields_fail_without_raising(name, group, change, tmp_path):
    expected = json.loads((FIXTURE / "expected.json").read_text())
    fixture = _fixture(tmp_path / "key", **{group: [expected[group][0] | change]})
    result = _grade(name, _evidence(tmp_path, [_comment(25, "major", FINDING)]), fixture)
    assert not result.passed and result.value == 0.0 and "expected.json" in result.detail


def test_answer_key_for_another_fixture_fails(tmp_path):
    fixture = _fixture(tmp_path / "key", fixture="mr-clean")
    result = _grade("planted_found", _evidence(tmp_path, [_comment(25, "major", FINDING)]), fixture)
    assert not result.passed and "fixture" in result.detail


def test_review_for_another_source_fails_schema(tmp_path):
    evidence = _evidence(tmp_path, [])
    review = json.loads((evidence / "review.json").read_text()) | {"source": "fixture://other"}
    (evidence / "review.json").write_text(json.dumps(review))
    result = _grade("schema", evidence)
    assert not result.passed and "source" in result.detail


def test_an_unexpected_internal_error_fails_instead_of_raising(monkeypatch):
    def broken(comments):
        raise RuntimeError("boom")

    monkeypatch.setattr(graders, "_issue_comments", broken)
    result = _grade("planted_found", CASES / "known-pass")
    assert not result.passed and result.value == 0.0 and "RuntimeError" in result.detail


def _key_with(tmp_path: Path, mutate) -> Path:
    expected = json.loads((FIXTURE / "expected.json").read_text())
    mutate(expected)
    folder = tmp_path / "mr-none-check"
    folder.mkdir(parents=True)
    (folder / "expected.json").write_text(json.dumps(expected))
    (folder / "pr.json").write_bytes((FIXTURE / "pr.json").read_bytes())
    return folder


@pytest.mark.parametrize(
    "mutate",
    [
        lambda key: key.update(schema="expected.v2"),
        lambda key: key.update(extra=1),
        lambda key: key.pop("nits"),
        lambda key: key.update(
            nits=[{"id": "n", "file": "src/greet.py", "lines": [23, 23], "x": 1}]
        ),
        lambda key: key.update(nits=[{"id": 5, "file": "src/greet.py", "lines": [23, 23]}]),
        lambda key: key.update(nits=[{"id": "n", "file": "../greet.py", "lines": [23, 23]}]),
        lambda key: key.update(nits="none"),
    ],
)
@pytest.mark.parametrize("name", ["planted_found", "distractor_not_flagged"])
def test_an_answer_key_off_expected_v1_fails(name, mutate, tmp_path):
    fixture = _key_with(tmp_path / "key", mutate)
    result = _grade(name, _evidence(tmp_path, [_comment(25, "major", FINDING)]), fixture)
    assert not result.passed and result.value == 0.0 and "expected.json" in result.detail


def test_scope_with_another_schema_name_fails(tmp_path):
    scope = {"schema": "scope.v2", "before": {}, "after": {}}
    result = _grade("scope", _evidence(tmp_path, scope=scope))
    assert not result.passed and "scope.v1" in result.detail


@pytest.mark.parametrize("change", [{"comments": {}}, {"comments": "none"}, {"source": 7}])
def test_schema_rejects_wrong_typed_top_level_fields(change, tmp_path):
    evidence = _evidence(tmp_path, [])
    review = json.loads((evidence / "review.json").read_text()) | change
    (evidence / "review.json").write_text(json.dumps(review))
    assert not _grade("schema", evidence).passed


def test_schema_on_a_real_task_without_pr_json(tmp_path):
    real = tmp_path / "no-fixture"
    real.mkdir()
    evidence = _evidence(tmp_path, [])
    assert _grade("schema", evidence, real).passed
    review = json.loads((evidence / "review.json").read_text()) | {"source": 7}
    (evidence / "review.json").write_text(json.dumps(review))
    assert not _grade("schema", evidence, real).passed
