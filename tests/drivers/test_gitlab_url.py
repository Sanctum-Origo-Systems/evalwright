"""The merge request URLs that SPEC.md#gitlab-driver allows, and their one canonical spelling."""

import random

import pytest

from evalwright.drivers.gitlab_url import MergeRequestRef, parse

HOST = "gitlab.example.test"
HOSTS = ["other.example.test", HOST]
PROJECT = "fox-team/tools/brown-fox"
URL = f"https://{HOST}/{PROJECT}/-/merge_requests/12"
REF = MergeRequestRef(HOST, PROJECT, 12, None)


def accept(url: str) -> MergeRequestRef:
    """The ref for ``url``, whose canonical URL must give the same ref."""
    ref = parse(url, HOSTS)
    assert ref is not None
    assert parse(ref.canonical, HOSTS) == ref
    return ref


def of_project(project: str) -> str:
    return f"https://{HOST}/{project}/-/merge_requests/12"


def of_number(number: str) -> str:
    return f"https://{HOST}/{PROJECT}/-/merge_requests/{number}"


def test_the_parts_of_a_ref():
    ref = accept(URL)
    assert ref == REF
    assert ref.canonical == URL
    assert ref.remote == "ssh://git@gitlab.example.test/fox-team/tools/brown-fox.git"
    assert ref.head_ref == "refs/merge-requests/12/head"


@pytest.mark.parametrize(
    "url",
    [
        f"{URL}/",
        f"{URL}/diffs",
        f"{URL}?",
        f"{URL}?tab=notes",
        f"{URL}#",
        f"{URL}#note_12",
        f"{URL}/diffs?tab=notes#note_12",
        f"{URL}?file=a%20b&&x",
        URL.replace(HOST, "GitLab.Example.TEST"),
    ],
)
def test_every_spelling_has_one_canonical_url(url):
    ref = accept(url)
    assert ref == REF
    assert ref.canonical == URL


@pytest.mark.parametrize(
    "rest",
    [
        "?target=release/1.2",
        "?tab=notes&target=release/1.2",
        "?target=release/1.2&tab=notes",
        "/diffs?target=release/1.2#note_12",
        "?target=release/1.2#?target=main",
    ],
)
def test_the_target_is_kept(rest):
    ref = accept(URL + rest)
    assert ref.target == "release/1.2"
    assert ref.canonical == f"{URL}?target=release/1.2"


@pytest.mark.parametrize(
    "rest",
    [
        "#note_12?target=main",
        "#?target=main",
        "#&target=main",
        "/target=main",
        "/&target=main",
        "?Target=main",
        "?targets=main",
        "?tab=target=main",
        "?tab=notes;target=main",
        "?%74arget=main",
    ],
)
def test_what_is_no_target_is_dropped(rest):
    assert accept(URL + rest) == REF


@pytest.mark.parametrize("target", ["m", "a" * 200, "Fox_1.x/brown-fox", "-x", "0"])
def test_a_target_in_the_alphabet_is_accepted(target):
    assert accept(f"{URL}?target={target}").target == target


@pytest.mark.parametrize(
    "query",
    [
        "target",
        "target=",
        "target=&tab=notes",
        "target&target=main",
        "target=main&target",
        "target=main&target=main",
        "target=main&target=release/1.2",
        "target=main&tab=notes&target=main",
        f"target={'a' * 201}",
        "target=release%2F1.2",
        "target=a+b",
        "target=a b",
        "target=a=b",
        "target=main?tab=notes",
        "target=a:b",
        "target=a\\b",
        "target=main\n",
        "target=main\n#note_12",
        "target=ma\nin",
        "target=m\u00e4in",
        "target=\u0661",
    ],
)
def test_any_other_target_is_refused(query):
    assert parse(f"{URL}?{query}", HOSTS) is None


@pytest.mark.parametrize(
    "project",
    [
        "fox-team/brown-fox",
        "a/b/c/d/e/f/brown-fox",
        "Fox_Team/.brown.fox-",
        "0/...",
        "fox-team/..brown",
        "fox-team/merge_requests",
    ],
)
def test_the_project_is_kept_as_written(project):
    ref = accept(of_project(project))
    assert ref.project == project
    assert ref.remote == f"ssh://git@{HOST}/{project}.git"


@pytest.mark.parametrize("number", ["1", "10", "9" * 10])
def test_a_number_has_up_to_ten_digits(number):
    assert accept(of_number(number)).number == int(number)


@pytest.mark.parametrize(
    "number", ["", "0", "07", "-1", "+1", "7x", "7.0", "1_0", "1" * 11, "\u0667", "1\u0667", "7&x"]
)
def test_any_other_number_is_refused(number):
    assert parse(of_number(number), HOSTS) is None


@pytest.mark.parametrize(
    "project",
    [
        "",
        "brown-fox",
        "/brown-fox",
        "fox-team/",
        "fox-team//brown-fox",
        "./brown-fox",
        "../brown-fox",
        "fox-team/.",
        "fox-team/..",
        "fox-team/./brown-fox",
        "fox-team/../brown-fox",
        "-fox-team/brown-fox",
        "fox-team/-brown-fox",
        "fox-team/-/brown-fox",
        "fox-team/brown%2Dfox",
        "fox-team\\brown-fox",
        "fox-team/tools\\brown-fox",
        "fox-team/brown fox",
        "fox-team/brown\x00fox",
        "fox-team/brown\tfox",
        "fox-team/brown\nfox",
        "fox-team/brown\x7ffox",
        "fox-team/br\u00f6wn-fox",
        "fox-team/brown-fox\u0661",
        "fox-team/brown-fox\ud800",
        "fox-team/brown?fox",
        "fox-team/brown#fox",
        "fox-team/brown~fox",
    ],
)
def test_any_other_project_is_refused(project):
    assert parse(of_project(project), HOSTS) is None


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://",
        f"https://{HOST}",
        f"https:///{PROJECT}/-/merge_requests/12",
        URL.replace("https://", "http://"),
        URL.replace("https://", "HTTPS://"),
        URL.replace("https://", "ssh://"),
        URL.replace("https://", "//"),
        URL.replace("https://", ""),
        URL.replace(HOST, f"{HOST}:443"),
        URL.replace(HOST, f"{HOST}:"),
        URL.replace(HOST, f"fox@{HOST}"),
        URL.replace(HOST, f"@{HOST}"),
        URL.replace("/-/", "/"),
        URL.replace("/-/", "/-/-/"),
        URL.replace("merge_requests", "issues"),
        URL.replace("merge_requests", "Merge_Requests"),
        f" {URL}",
        f"\n{URL}",
        f"{URL} ",
    ],
)
def test_any_other_url_is_refused(url):
    assert parse(url, HOSTS) is None


@pytest.mark.parametrize("rest", ["", "/diffs", "?tab=notes", "?target=main", "#note_12"])
@pytest.mark.parametrize("end", ["\n", "\r\n", "\x00", " ", "\u2028", "\u00e9"])
def test_the_whole_string_is_matched(rest, end):
    assert parse(URL + rest + end, HOSTS) is None


@pytest.mark.parametrize(
    "host",
    [
        "unlisted.example.test",
        f"{HOST}.example.test",
        f"{HOST}.",
        f"sub.{HOST}",
        "example.test",
        "gitlabxexample.test",
    ],
)
def test_a_host_that_is_not_listed_is_refused(host):
    assert parse(URL.replace(HOST, host), HOSTS) is None


def test_a_listed_host_is_compared_whole_ignoring_case():
    assert parse(URL, ["GitLab.Example.Test"]) == REF
    assert parse(URL, iter(HOSTS)) == REF
    assert parse(URL, []) is None
    for entry in ["*", "*.example.test", ".example.test", "", f"{HOST}\n", f"https://{HOST}"]:
        assert parse(URL, [entry]) is None


def test_a_listed_host_never_adds_a_port_or_user_info():
    for host in [f"{HOST}:443", f"fox@{HOST}"]:
        assert parse(URL.replace(HOST, host), [host]) is None


def test_letter_case_is_ignored_for_ascii_only():
    kelvin = "\u212aite.example.test"  # lower() makes its first letter a plain "k"
    assert parse(URL.replace(HOST, "kite.example.test"), [kelvin]) is None
    assert parse(URL.replace(HOST, kelvin), ["kite.example.test"]) is None


def test_a_changed_character_never_raises():
    rng = random.Random(241)
    url = f"{URL}/diffs?tab=notes&target=release/1.2#note_12"
    odd = "\x00\n\r\t %\\+-./:?#&=@[]09azAZ\u00e9\u0661\u212a\u2028\ud800\U0001f98a"
    accepted = 0
    for _ in range(5000):
        at = rng.randrange(len(url))
        changed = url[:at] + rng.choice(odd) + url[at + 1 :]
        ref = parse(changed, HOSTS)
        if ref is not None:
            accepted += 1
            assert parse(ref.canonical, HOSTS) == ref
    assert 0 < accepted < 5000
