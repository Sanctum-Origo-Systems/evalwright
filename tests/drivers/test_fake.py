"""What ``FakeDriver`` adds to the contract: it reports exactly what its ``FakeSource`` holds."""

import json

import pytest

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.drivers.fake import FakeDriver, FakeSource

URL = "https://git.example.test/demo/greeter/pull/1"
OTHER_URL = "https://git.example.test/demo/greeter/pull/2"


def _source(visibility="private") -> FakeSource:
    # Non-ASCII text and mixed line endings, so a wrong encoding or a changed newline shows.
    return FakeSource(
        title="Add a café greeting",
        body="Says hello.\n\nTwice.",
        base="main",
        head="add-greeting",
        changed=("src/greet/hello.py", "README.md"),
        diff="--- a/README.md\n+++ b/README.md\n@@ -1 +1 @@\n-old\r\n+café\r\n",
        files={"README.md": "café\r\n", "src/greet/hello.py": "x = 1\n", "empty.txt": ""},
        visibility=visibility,
    )


def test_fetch_writes_the_diff_and_files_unchanged(tmp_path):
    source = _source()
    result = FakeDriver({URL: source}).fetch(URL, tmp_path)
    assert result.diff.read_bytes() == source.diff.encode("utf-8")
    written = {
        path.relative_to(result.files).as_posix(): path.read_bytes()
        for path in result.files.rglob("*")
        if path.is_file()
    }
    assert written == {name: text.encode("utf-8") for name, text in source.files.items()}


def test_fetched_meta_holds_the_source_fields(tmp_path):
    result = FakeDriver({URL: _source()}).fetch(URL, tmp_path)
    assert json.loads(result.meta.read_text(encoding="utf-8")) == {
        "schema": "meta.v1",
        "source": URL,
        "title": "Add a café greeting",
        "body": "Says hello.\n\nTwice.",
        "base": "main",
        "head": "add-greeting",
        "changed": ["src/greet/hello.py", "README.md"],
    }


def test_each_url_gets_its_own_source(tmp_path):
    other = FakeSource("Other", "", "main", "other", (), "", {}, "public")
    driver = FakeDriver({URL: _source(), OTHER_URL: other})
    result = driver.fetch(OTHER_URL, tmp_path)
    assert json.loads(result.meta.read_text(encoding="utf-8"))["title"] == "Other"
    assert list(result.files.iterdir()) == []
    assert driver.visibility(OTHER_URL) == "public"


def test_fetch_of_an_unserved_url_is_a_preflight_failure(tmp_path):
    dest = tmp_path / "work"
    with pytest.raises(EvalwrightError) as caught:
        FakeDriver({URL: _source()}).fetch(OTHER_URL, dest)
    assert caught.value.code is ErrorCode.PREFLIGHT_FAILED
    assert caught.value.data["check"] == "probe"
    assert caught.value.data["hint"]
    assert not dest.exists()


def test_check_login_fails_with_a_hint_for_a_host_with_no_fixture():
    check = FakeDriver({URL: _source()}).check_login("other.example.test")
    assert check.ok is False
    assert check.hint


@pytest.mark.parametrize("visibility", ["public", "private", "unknown"])
def test_visibility_is_the_source_value(visibility):
    assert FakeDriver({URL: _source(visibility)}).visibility(URL) == visibility


def test_visibility_of_an_unserved_url_is_unknown():
    assert FakeDriver({URL: _source("public")}).visibility(OTHER_URL) == "unknown"
