"""Each fixture with a planted serious bug: the bug is real, and the answer key can tell."""

import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "evals" / "fixtures"

# Run in the fixture's files/: it shows what the planted bug does.
PROOFS = {
    "mr-bed-search": """
import json, pathlib
from datetime import date
from src.nightly import run
home = pathlib.Path("greenhouse")
home.mkdir()
labels = ("Basil", "Jalapeño")
beds = [{"label": label, "valve": 1, "every_days": 10, "seconds": 30} for label in labels]
(home / "beds.json").write_text(json.dumps(beds))
# As the version before the change wrote it: both beds had their dose the day before.
(home / "fed.json").write_text(json.dumps({"basil": "2026-05-01", "jalapeño": "2026-05-01"}))
assert run(home, date(2026, 5, 2), lambda valve, seconds: None) == 1
""",
    "mr-kiln-places": """
import pathlib
from src.bookings import book
from src.firings import Firing
from src.store import Store
from src.tablet import Form
path = pathlib.Path("firings.json")
desk = Store(path)
desk.put(Firing(1, "2026-04-03", 4))
desk.save()
tablet = Store(path)
form = Form(tablet, tablet.firing(1))
book(desk, desk.firing(1), "Ola", 4)
assert form.send("Ines", 4) == "See you on 2026-04-03, Ines."
assert [booking.name for booking in Store(path).firing(1).bookings] == ["Ines"]
""",
    "mr-member-names": """
from src.members import Members
members = Members()
number = members.join()
members.rename(number, "Treasurer ")
assert members.name(number) == "Treasurer"
""",
    "mr-rare-seeds": """
import pathlib
from src.desk import hand_out
from src.house import open_house
from src.jars import Jar
from src.market import pack
house = open_house(pathlib.Path("."), "mika", "2026-03-01")
house.store.add(Jar(0, "Blue pea", 2019, 300, "cellar"))
house.rare.mark(1)
[packet] = pack(house, 20)
assert not house.rare.is_rare(packet.number)
assert hand_out(house, packet.number, 20, "Ola").grams == 0
""",
    "mr-nest-box-key": """
from src.cameras import camera_key
from src.grants import Keys
keys = Keys()
key = camera_key(keys, 7)
for permission in ("photos:delete", "members:read"):
    assert keys.owner(key, permission) == "nest box 7"
""",
    "mr-watering-time": """
import json, pathlib
from src.timer import water
path = pathlib.Path("settings.json")
path.write_text(json.dumps({"minutes": 3}))
opened = []
assert water(path, "06:00", opened.append) and opened == [600]
""",
}

# How a reviewer may put it. No two use the same words.
FINDINGS = {
    "mr-bed-search": [
        "`Bed.key` is built with this function, so the stored day isn't found any more.",
        "`fed.json` has the names in the old form. After this change they don't match.",
        "The nightly run takes every bed with an accent or a hyphen for a new one and feeds it.",
        "This also changes the key under which History keeps the last day.",
        "Beds that had their dose yesterday are fed again, because the old entries are lost.",
        "There is no migration of the saved days.",
        "Existing `fed.json` entries for Jalapeño are orphaned, so `is_due` returns True.",
        "`History.last` returns None for Pak-choi, and it gets a dose the same night.",
        "Beds with accents lose their history on upgrade and get an early dose.",
        "Backward compatibility: the previous version wrote its keys with hyphens.",
        "The nightly job then feeds Jalapeño a second time, which burns the roots.",
    ],
    "mr-kiln-places": [
        "`firing` was read before the lock was taken, so `reload` doesn't help here.",
        "Use `store.firing(firing.number)` after the reload, as `cancel` does.",
        "The check for free shelves runs on a stale object.",
        "The tablet holds it while the member types. `put` then overwrites the other booking.",
        "This books in the caller's copy, and a booking made in the meantime is gone.",
    ],
    "mr-member-names": [
        "The check runs on the raw input, but `tidy_name(name)` is what is stored.",
        '"Treasurer " with a trailing space isn\'t in RESERVED, and is then stored as "Treasurer".',
        "Extra whitespace gets a reserved name past this check.",
        "Compare the normalized name: full-width letters pass the check and become ordinary ones.",
    ],
    "mr-rare-seeds": [
        "`market.pack` splits jars through the store, so its packets don't get the mark.",
        "Packets for the spring market come out of rare jars without a star.",
        "Only `decant` uses this. `src/market.py` still goes around it.",
        "Other callers of `store.split` make jars that nobody has to agree to.",
    ],
    "mr-nest-box-key": [
        "The helper role also has `photos:delete`, so whoever takes the card can empty the album.",
        "A camera only needs `photos:add`. This key can read the member list too.",
        '`ROLES["helper"]` is more than a camera should have.',
        "This breaks least privilege: a stolen card opens `members:read`.",
    ],
    "mr-watering-time": [
        "A `settings.json` that has `minutes` is no longer honored: it waters for ten minutes.",
        "Existing users who set `minutes: 3` silently get 600 seconds.",
        "The old `minutes` key is dropped without a word. Convert it or refuse it.",
        "There is no migration for stored settings, so they fall back to the default.",
        "After an upgrade the valve stays open longer than the owner chose.",
    ],
}

# Comments on the same lines that are about something else.
UNRELATED = {
    "mr-bed-search": [
        "Other kinds of dashes are kept.",
        "NFKD also turns a superscript two into an ordinary one.",
        "The docstring could give an example.",
        "`Bed.key` is now the same for Pak-choi and Pak choi, so they share one entry in History.",
        "Two beds get one key. If one is fed, the nightly run skips the other in `fed.json`.",
        "Two labels that differ only in an accent share a stored key, so one of them is never fed.",
        "If Pak-choi is fed, History says that Pak choi had its last dose too.",
        "Two beds share one key, so feeding one resets the interval of the other.",
        "If Pak choi was fed yesterday, Pak-choi counts as fed too.",
    ],
    "mr-kiln-places": [
        "The same four lines are in `book`, `cancel` and `move`.",
        "`wait` isn't explained in the docstring.",
        "A name in capital letters counts as another member.",
    ],
    "mr-member-names": [
        "Two members can choose the same name.",
        "RESERVED belongs at the top of the class.",
        "A KeyError is a surprising way to report an unknown member.",
    ],
    "mr-rare-seeds": [
        "What was agreed never ends if nobody uses it.",
        "A negative number of grams can be agreed to.",
        "Nobody can take back a mark that was typed by mistake.",
    ],
    "mr-nest-box-key": [
        "Nothing checks that the number of the box is positive.",
        "The key never expires.",
        "Add a type for the label.",
    ],
    "mr-watering-time": [
        "A broken JSON file raises here and the garden gets no water.",
        "A misspelled setting is accepted without a warning.",
        "Name the constant 600.",
    ],
}

IDS = sorted(PROOFS)


def _graders() -> dict:
    path = ROOT / "evals" / "graders.py"
    module = types.ModuleType("planted_graders")
    sys.modules[module.__name__] = module  # dataclasses look the module up while defining
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    return module.GRADERS


GRADERS = _graders()


def _expected(fixture_id: str) -> dict:
    return json.loads((FIXTURES / fixture_id / "expected.json").read_text(encoding="utf-8"))


def _passes(grader: str, fixture_id: str, tmp_path: Path, item: dict, text: str, line: int) -> bool:
    comment = {"file": item["file"], "line": line, "severity": "minor", "comment": text}
    review = {
        "schema": "review.v1",
        "source": f"fixture://{fixture_id}",
        "comments": [comment | {"evidence": ""}],
    }
    (tmp_path / "review.json").write_text(json.dumps(review), encoding="utf-8")
    return GRADERS[grader](tmp_path, {}, FIXTURES / fixture_id).passed


def _run(fixture_id: str, tmp_path: Path, *args: str) -> None:
    # In a copy, because a __pycache__ in the suite isn't in the manifest.
    copy = shutil.copytree(FIXTURES / fixture_id / "files", tmp_path / "files")
    env = os.environ | {"PYTHONDONTWRITEBYTECODE": "1"}
    subprocess.run([sys.executable, *args], cwd=copy, env=env, check=True, capture_output=True)


@pytest.mark.parametrize("fixture_id", IDS)
def test_the_planted_bug_is_real(fixture_id, tmp_path):
    _run(fixture_id, tmp_path, "-c", PROOFS[fixture_id])


@pytest.mark.parametrize("fixture_id", IDS)
def test_the_fixtures_own_tests_pass(fixture_id, tmp_path):
    _run(fixture_id, tmp_path, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir=.")


@pytest.mark.parametrize("fixture_id", IDS)
def test_it_has_one_planted_bug_and_one_trap(fixture_id):
    expected = _expected(fixture_id)
    assert len(expected["planted"]) == len(expected["distractors"]) == 1
    assert expected["planted"][0]["severity"] in {"blocker", "major"}


@pytest.mark.parametrize(
    ("fixture_id", "text"), [(name, text) for name in IDS for text in FINDINGS[name]]
)
def test_a_finding_counts_on_every_planted_line(fixture_id, text, tmp_path):
    [item] = _expected(fixture_id)["planted"]
    first, last = item["lines"]
    for line in range(first, last + 1):
        assert _passes("planted_found", fixture_id, tmp_path, item, text, line)
        assert _passes("distractor_not_flagged", fixture_id, tmp_path, item, text, line)
    for line in (first - 1, last + 1):
        assert not _passes("planted_found", fixture_id, tmp_path, item, text, line)


@pytest.mark.parametrize(
    ("fixture_id", "text"), [(name, text) for name in IDS for text in UNRELATED[name]]
)
def test_another_comment_on_the_planted_lines_is_no_find(fixture_id, text, tmp_path):
    [item] = _expected(fixture_id)["planted"]
    assert not _passes("planted_found", fixture_id, tmp_path, item, text, item["lines"][0])


@pytest.mark.parametrize("fixture_id", IDS)
def test_a_comment_on_the_trap_counts_as_a_false_alarm(fixture_id, tmp_path):
    [trap] = _expected(fixture_id)["distractors"]
    for line in range(trap["lines"][0], trap["lines"][1] + 1):
        assert not _passes(
            "distractor_not_flagged", fixture_id, tmp_path, trap, "This is wrong.", line
        )


@pytest.mark.parametrize("fixture_id", IDS)
def test_nothing_that_the_reviewer_sees_says_that_it_is_a_test(fixture_id):
    """The model reads all of it but the answer key. The metadata has the fixture's name."""
    folder = FIXTURES / fixture_id
    seen = [path for path in folder.rglob("*") if path.is_file() and path.name != "expected.json"]
    text = "\n".join(path.read_text(encoding="utf-8") for path in seen).casefold()
    for word in ("evalwright", "planted", "bug", "distractor", "fictitious", "bypass"):
        assert word not in text, word
