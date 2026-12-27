"""The fixture files under evals/fixtures/ match SPEC.md#fixtures-and-graders."""

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"
FIXTURE_IDS = sorted(p.name for p in FIXTURES.iterdir() if p.is_dir())
TOP_LEVEL = {"pr.json", "diff.patch", "files", "expected.json"}
SEVERITIES = {"blocker", "major", "minor", "nit"}
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _added_lines(diff: str) -> dict[str, set[int]]:
    """Head-revision line numbers each file's added lines have in the diff."""
    added: dict[str, set[int]] = {}
    current, line = None, 0
    for text in diff.splitlines():
        if text.startswith("+++ "):
            current = text[6:] if text.startswith("+++ b/") else None
            continue
        if text.startswith("--- ") or text.startswith("diff --git") or text.startswith("index "):
            continue
        match = _HUNK.match(text)
        if match:
            line = int(match.group(1))
            continue
        if current is None:
            continue
        if text.startswith("+"):
            added.setdefault(current, set()).add(line)
            line += 1
        elif text.startswith(" "):
            line += 1
    return added


def test_there_is_at_least_one_fixture():
    assert "mr-none-check" in FIXTURE_IDS


def test_manifest_lists_every_file_with_its_hash():
    manifest = _load(FIXTURES / "manifest.json")
    assert set(manifest) == {"schema", "files"}
    assert manifest["schema"] == "manifest.v1"
    found = {}
    for path in sorted(FIXTURES.rglob("*")):
        if path == FIXTURES / "manifest.json" or path.is_dir():
            continue
        assert path.is_file() and not path.is_symlink(), f"not a regular file: {path}"
        found[path.relative_to(FIXTURES).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    assert manifest["files"] == found


def test_no_symlinks_or_special_entries_in_fixtures():
    for path in FIXTURES.rglob("*"):
        assert not path.is_symlink(), path
        assert path.is_file() or path.is_dir(), path


@pytest.mark.parametrize("fixture_id", FIXTURE_IDS)
def test_fixture_folder_holds_only_the_four_entries(fixture_id):
    folder = FIXTURES / fixture_id
    assert {p.name for p in folder.iterdir()} == TOP_LEVEL
    assert not list((folder / "files").rglob("expected.json"))
    assert not list((folder / "files").rglob(".git"))


@pytest.mark.parametrize("fixture_id", FIXTURE_IDS)
def test_diff_applies_to_the_snapshot_in_reverse(fixture_id, tmp_path):
    folder = FIXTURES / fixture_id
    copy = tmp_path / "files"
    shutil.copytree(folder / "files", copy)
    patch = str(folder / "diff.patch")
    subprocess.run(["git", "apply", "-R", "--check", patch], cwd=copy, check=True)
    subprocess.run(["git", "apply", "-R", patch], cwd=copy, check=True)
    subprocess.run(["git", "apply", "--check", patch], cwd=copy, check=True)


@pytest.mark.parametrize("fixture_id", FIXTURE_IDS)
def test_pr_json_is_meta_v1(fixture_id):
    folder = FIXTURES / fixture_id
    meta = _load(folder / "pr.json")
    assert set(meta) == {"schema", "source", "title", "body", "base", "head", "changed"}
    assert meta["schema"] == "meta.v1"
    assert meta["source"] == f"fixture://{fixture_id}"
    assert all(isinstance(meta[key], str) and meta[key] for key in ("title", "base", "head"))
    diff = (folder / "diff.patch").read_text(encoding="utf-8")
    touched = sorted(set(re.findall(r"(?m)^\+\+\+ b/(.+)$", diff)))
    assert sorted(meta["changed"]) == touched
    for path in meta["changed"]:
        assert (folder / "files" / path).is_file(), path


@pytest.mark.parametrize("fixture_id", FIXTURE_IDS)
def test_expected_json_is_expected_v1_and_points_at_the_diff(fixture_id):
    folder = FIXTURES / fixture_id
    expected = _load(folder / "expected.json")
    assert set(expected) == {"schema", "fixture", "planted", "nits", "distractors"}
    assert expected["schema"] == "expected.v1"
    assert expected["fixture"] == fixture_id
    added = _added_lines((folder / "diff.patch").read_text(encoding="utf-8"))
    for group in ("planted", "nits", "distractors"):
        ids = [item["id"] for item in expected[group]]
        assert len(ids) == len(set(ids)), group
        for item in expected[group]:
            keys = {"id", "file", "lines"} | (
                {"keywords", "severity"} if group == "planted" else set()
            )
            assert set(item) == keys, (group, item)
            path = folder / "files" / item["file"]
            assert path.is_file(), item
            first, last = item["lines"]
            assert 1 <= first <= last <= len(path.read_text(encoding="utf-8").splitlines())
            assert set(range(first, last + 1)) <= added.get(item["file"], set()), (
                f"{group} {item['id']} must sit on lines the diff adds"
            )
    for item in expected["planted"]:
        assert item["severity"] in SEVERITIES - {"nit"}
        assert item["keywords"] and all(isinstance(k, str) and k for k in item["keywords"])


def test_mr_none_check_plants_what_the_suite_says():
    folder = FIXTURES / "mr-none-check"
    expected = _load(folder / "expected.json")
    assert len(expected["planted"]) == 1 and len(expected["nits"]) == 1
    assert len(expected["distractors"]) == 1
    source = (folder / "files" / "src" / "greet.py").read_text(encoding="utf-8").splitlines()
    first, last = expected["distractors"][0]["lines"]
    distractor = "\n".join(source[first - 1 : last])
    assert "return" in distractor and "#" in distractor, "an early return explained by a comment"
    first, last = expected["planted"][0]["lines"]
    planted = "\n".join(source[first - 1 : last])
    assert "lookup_nickname" in planted and ".strip()" in planted
