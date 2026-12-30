"""The preflight check ``earlier_review``: which accepted review it finds, and what it writes."""

import base64
import errno
import hashlib
import json
import shutil
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evalwright.core.clock import FakeClock
from evalwright.core.types import Check, TaskLabel
from evalwright.daemon import earlier
from evalwright.daemon.earlier import earlier_review
from evalwright.daemon.gates import decide
from evalwright.security import signing
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

NOW = 1_766_160_000
SOURCE = "https://gitlab.example.com/group/project/-/merge_requests/7"
MARKER = "marker-in-a-comment"
NONE = {"schema": "earlier_review.v1", "task_id": None, "comments": []}
OK = Check(True, "earlier_review", "")


def hashes(files: Mapping[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def comment(text: str) -> dict[str, object]:
    return {
        "file": "src/greet.py",
        "line": 12,
        "severity": "major",
        "comment": f"{MARKER}: {text}",
        "evidence": "src/greet.py:10-14",
    }


def review(*texts: str, source: str = SOURCE) -> bytes:
    comments = [comment(text) for text in texts]
    return json.dumps({"schema": "review.v1", "source": source, "comments": comments}).encode()


class Signer:
    """An owner's key, and the decisions signed with it."""

    def __init__(self) -> None:
        self._private = Ed25519PrivateKey.generate()
        raw = self._private.public_key().public_bytes_raw()
        self.public_key = "ed25519:" + base64.b64encode(raw).decode("ascii")
        self._key_id = signing.key_id(raw)

    def sign(
        self, task_id: int, gate_id: int, artifacts: Mapping[str, str], decision: str, ts: int
    ) -> tuple[bytes, bytes]:
        """The payload of a decision on the gate, and its signature. A gate gets only one."""
        payload = signing.canonical(
            {
                "v": 1,
                "kind": "gate_decision",
                "key_id": self._key_id,
                "nonce": f"{gate_id:032x}",
                "ts": ts,
                "gate_id": gate_id,
                "task_id": task_id,
                "decision": decision,
                "note_sha256": "e" * 64,
                "artifacts": artifacts,
            }
        )
        return payload, self._private.sign(payload)


class Home:
    """A home with its database, and the key that decides on its gates."""

    def __init__(self, path: Path, conn: sqlite3.Connection) -> None:
        self.path = path
        self.conn = conn
        self.clock = FakeClock(NOW)
        self.store = SqliteStore(conn, self.clock)
        self.signer = Signer()

    def write(self, sql: str, *values: object) -> None:
        with transaction(self.conn):
            assert self.conn.execute(sql, values).rowcount == 1

    def add_task(
        self,
        *,
        source: str = SOURCE,
        label: TaskLabel = TaskLabel.PUBLIC,
        class_: str = "mr_review",
        eval_run: bool = False,
    ) -> int:
        """A queued task with an empty ``work/``, as it is when its source has been fetched."""
        if eval_run:
            self.write(
                "INSERT INTO eval_runs (id, mode, suite, k, endpoint, harness_version, started_at) "
                "VALUES (1, 'replay', 'mvp-v1', 1, 'fake', '1.0.0', 0)"
            )
        task_id = self.store.insert_task(
            owner="user",
            class_=class_,
            template="mr",
            spec_path="spec.md",
            spec_sha256="ab" * 32,
            label=label,
            source=source,
            source_key=source,
            eval_run_id=1 if eval_run else None,
        )
        (self.task(task_id) / "work").mkdir(parents=True)
        return task_id

    def add(
        self,
        decision: str | None = "accepted",
        *,
        raw: bytes | None = None,
        signer: Signer | None = None,
        names: tuple[str, ...] = ("review.json", "review.md"),
        **task: object,
    ) -> int:
        """A task that waited at its gate and got this decision, if any.

        ``raw`` is its ``review.json``, by default one with a comment that names the task. An edited
        draft had another one in the evidence.
        """
        task_id = self.add_task(**task)
        attempt_id, gate_id = task_id + 40, task_id + 10
        raw = review(f"task {task_id}") if raw is None else raw
        signed = {name: raw if name == "review.json" else b"# Review\n" for name in names}
        staged = signed | {"review.json": b"{}"} if decision == "edited" else signed
        self.write("UPDATE tasks SET state = 'waiting_gate' WHERE id = ?", task_id)
        self.write(
            "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, ?, 1, 'fake', 'fake', '1.0.0', 'ok', 0, 'e')",
            *(attempt_id, f"uid-{task_id}", task_id),
        )
        self.write(
            "INSERT INTO gates (id, task_id, attempt_id, status, opened_at) "
            "VALUES (?, ?, ?, 'open', 7)",
            *(gate_id, task_id, attempt_id),
        )
        self.artifacts(task_id).mkdir()
        for name, sha256 in hashes(staged).items():
            self.write(
                "INSERT INTO evidence_files (attempt_id, path, sha256, bytes) VALUES (?, ?, ?, 1)",
                *(attempt_id, name, sha256),
            )
            (self.artifacts(task_id) / name).write_bytes(signed[name])
        if decision is not None:
            signer = signer or self.signer
            payload, signature = signer.sign(task_id, gate_id, hashes(signed), decision, NOW)
            key = signer.public_key
            decide(self.store, self.clock, key, payload, signature, home=self.path)
        return task_id

    def task(self, task_id: int) -> Path:
        return self.path / "tasks" / str(task_id)

    def artifacts(self, task_id: int) -> Path:
        return self.task(task_id) / "artifacts"

    def check(self, task_id: int) -> Check:
        return earlier_review(
            self.store.get_task(task_id),
            self.task(task_id),
            conn=self.conn,
            public_key=self.signer.public_key,
            home=self.path,
        )

    def found(self, task_id: int) -> dict[str, object]:
        """What the check, which must pass, writes for the task."""
        assert self.check(task_id) == OK
        return json.loads((self.task(task_id) / "work/earlier_review.json").read_bytes())


@pytest.fixture
def home(tmp_path: Path) -> Iterator[Home]:
    with closing(db.connect(tmp_path / "evalwright.db")) as conn:
        db.migrate(conn)
        yield Home(tmp_path, conn)


def of_task(task_id: int) -> dict[str, object]:
    """The file with the review that ``Home.add`` makes for this task."""
    return NONE | {"task_id": task_id, "comments": [comment(f"task {task_id}")]}


# What is found


def test_the_newest_intact_decision_that_accepts_a_draft_counts(home):
    decisions = ("accepted", "edited", "rejected", None)
    assert [home.add(decision) for decision in decisions] == [1, 2, 3, 4]
    assert home.found(home.add_task()) == of_task(2)


def test_an_accepted_draft_counts_and_a_later_task_does_not(home):
    first, second, third = home.add(), home.add_task(), home.add()
    assert home.found(second) == of_task(first)
    assert home.found(home.add_task()) == of_task(third)


def test_a_first_review_has_no_earlier_one(home):
    assert home.found(home.add_task()) == NONE


def test_without_an_intact_decision_there_is_none(home):
    home.add("rejected")
    home.add(None)
    assert home.found(home.add_task()) == NONE


def test_an_earlier_review_without_comments_is_named_too(home):
    task_id = home.add(raw=review())
    assert home.found(home.add_task()) == NONE | {"task_id": task_id}


def test_the_review_is_used_after_its_workspace_was_deleted(home):
    task_id = home.add()
    shutil.rmtree(home.task(task_id) / "work")
    assert home.found(home.add_task()) == of_task(task_id)


# What is passed over, for the next older one


def assert_passed_over(home: Home, spoil: Callable[[int], object] | None = None, **task: object):
    """The second task isn't used. The first one is, or none if that isn't there either."""
    good, bad = home.add(), home.add(**task)
    if spoil is not None:
        spoil(bad)
    assert home.found(home.add_task()) == of_task(good)
    home.write("UPDATE tasks SET source_key = 'other' WHERE id = ?", good)
    assert home.found(home.add_task()) == NONE


def test_another_source_is_not_used(home):
    other = SOURCE.replace("/7", "/8")
    assert_passed_over(home, source=other, raw=review("x", source=other))


def test_the_same_source_with_a_target_is_not_used(home):
    other = f"{SOURCE}?target=main"
    assert_passed_over(home, source=other, raw=review("x", source=other))


def test_another_class_is_not_used(home):
    assert_passed_over(home, class_="research")


def test_a_purged_task_is_not_used(home):
    # Its files are still there: the purge sets this first.
    assert_passed_over(
        home, lambda bad: home.write("UPDATE tasks SET purged_at = 1 WHERE id=?", bad)
    )


def test_a_changed_review_is_not_used(home):
    assert_passed_over(
        home, lambda bad: (home.artifacts(bad) / "review.json").write_bytes(review("changed"))
    )


def test_a_decision_by_another_key_is_not_used(home):
    assert_passed_over(home, signer=Signer())


@pytest.mark.parametrize(
    "raw",
    [b"# Review\n", b"{}", review("x", source=f"{SOURCE}0"), review().ljust((1 << 20) + 1)],
    ids=["no json", "another form", "of another source", "over 1 MiB"],
)
def test_a_file_that_is_not_a_review_of_the_source_is_not_used(home, raw):
    assert_passed_over(home, raw=raw)


def test_a_symlink_in_place_of_the_review_is_not_used(home, tmp_path):
    def link(bad: int) -> None:
        path = home.artifacts(bad) / "review.json"
        path.symlink_to(path.rename(tmp_path / "moved.json"))

    assert_passed_over(home, link)


def test_a_task_of_an_eval_run_is_not_used(home):
    assert_passed_over(home, eval_run=True)


def test_a_draft_without_a_signed_review_is_not_used(home):
    def add_unsigned(bad: int) -> None:
        (home.artifacts(bad) / "review.json").write_bytes(review("x"))

    assert_passed_over(home, add_unsigned, names=("review.md",))


def test_a_new_task_of_an_eval_run_gets_none(home):
    home.add()
    assert home.found(home.add_task(eval_run=True)) == NONE


# While it looks


def after_the_decision_check(monkeypatch, change: Callable[[int], object]) -> None:
    """Call ``change`` with the task's ID once its decision has been checked."""
    real = earlier.decision_status

    def check(conn, public_key, task_id, *, home):
        status = real(conn, public_key, task_id, home=home)
        change(task_id)
        return status

    monkeypatch.setattr(earlier, "decision_status", check)


def test_a_review_that_changes_after_the_decision_was_checked_is_not_used(home, monkeypatch):
    home.add()
    after_the_decision_check(
        monkeypatch,
        lambda task_id: (home.artifacts(task_id) / "review.json").write_bytes(review("changed")),
    )
    assert home.found(home.add_task()) == NONE


@pytest.mark.parametrize("deleted", ["artifacts/review.json", "artifacts", "."])
def test_a_purge_after_the_decision_was_checked_does_no_harm(home, monkeypatch, deleted):
    def delete(task_id: int) -> None:
        path = home.task(task_id) / deleted
        path.unlink() if path.is_file() else shutil.rmtree(path)

    home.add()
    after_the_decision_check(monkeypatch, delete)
    assert home.found(home.add_task()) == NONE


def test_looking_changes_nothing_in_the_database(home):
    tampered = home.add()
    (home.artifacts(tampered) / "review.md").write_text("# Changed\n")
    home.add(signer=Signer())
    home.add(None)
    task_id = home.add_task()
    before = list(home.conn.iterdump())
    assert home.found(task_id) == NONE
    assert list(home.conn.iterdump()) == before
    assert not home.conn.in_transaction


# The label


def test_a_review_with_a_higher_label_is_not_used_and_the_log_says_so(home, capfd):
    assert home.add(label=TaskLabel.PUBLIC) == 1
    assert home.add(label=TaskLabel.WORK_CONFIDENTIAL) == 2
    assert home.found(home.add_task(label=TaskLabel.PUBLIC)) == of_task(1)
    line = "evalwright: task 3: the earlier review of task 2 is not used: its label is higher\n"
    assert capfd.readouterr() == ("", line)
    assert home.store.get_task(3).label is TaskLabel.PUBLIC


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (TaskLabel.PUBLIC, TaskLabel.WORK_CONFIDENTIAL),
        (TaskLabel.WORK_CONFIDENTIAL, TaskLabel.PRIVATE),
        *((label, label) for label in TaskLabel),
    ],
)
def test_a_review_with_a_lower_or_the_same_label_is_used(home, capfd, old, new):
    task_id = home.add(label=old)
    assert home.found(home.add_task(label=new)) == of_task(task_id)
    assert capfd.readouterr() == ("", "")


def test_the_log_says_nothing_of_a_review_that_would_not_be_used_anyway(home, capfd):
    home.add("rejected", label=TaskLabel.PRIVATE)
    home.add(raw=b"{}", label=TaskLabel.PRIVATE)
    assert home.found(home.add_task()) == NONE
    assert capfd.readouterr() == ("", "")


# What fails the check


def test_a_decision_that_cannot_be_checked_fails_the_check(home, monkeypatch, capfd):
    def fail(*args, **options):
        raise OSError(errno.EMFILE, MARKER)

    home.add()
    monkeypatch.setattr(earlier, "decision_status", fail)
    task_id = home.add_task()
    hint = "the earlier reviews can't be checked"
    assert home.check(task_id) == Check(False, "earlier_review", hint)
    assert list((home.task(task_id) / "work").iterdir()) == []
    assert capfd.readouterr() == ("", "")


def test_a_file_that_cannot_be_written_fails_the_check(home):
    task_id = home.add_task()
    (home.task(task_id) / "work").rmdir()
    hint = "the earlier review can't be written to the work folder"
    assert home.check(task_id) == Check(False, "earlier_review", hint)


def test_a_link_in_place_of_the_file_is_not_followed(home, tmp_path):
    home.add()
    task_id = home.add_task()
    (home.task(task_id) / "work/earlier_review.json").symlink_to(tmp_path / "outside")
    assert home.check(task_id).ok is False
    assert not (tmp_path / "outside").exists()
