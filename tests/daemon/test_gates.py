"""Signed gate decisions: what an accepted one writes, and what each refusal leaves alone.

And stored ones: when they still hold, and what is written when they don't.
"""

import base64
import errno
import hashlib
import json
import os
import shutil
import sqlite3
import string
import unicodedata
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon import gates
from evalwright.daemon.gates import (
    decide,
    decision_mark,
    decision_status,
    files_match,
    gate_artifacts,
    gate_status,
    list_gates,
    verify_decided,
    verify_stored,
    would_reopen,
)
from evalwright.security import signing
from evalwright.store import db
from evalwright.store.repo import SqliteStore, transaction

NOW = 1_766_160_000
UNKNOWN_ID = 99
NONCE = "0123456789abcdef" * 2
OTHER_NONCE = "fedcba9876543210" * 2
TABLES = ("approvals", "scores", "gates", "tasks")
FILES = {"review.json": b'{"comments": []}\n', "review.md": b"# Review\n"}
RUN_JSON = b'{"n": 1}\n'


def hashes(files: Mapping[str, bytes]) -> dict[str, str]:
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


class Signer:
    """An owner's key: what config would hold, and signed ``gate_decision`` payloads."""

    def __init__(self) -> None:
        self.private = Ed25519PrivateKey.generate()
        raw = self.private.public_key().public_bytes_raw()
        self.public_key = "ed25519:" + base64.b64encode(raw).decode("ascii")
        self.key_id = signing.key_id(raw)

    def payload(self, gate: tuple[int, int], **values: object) -> bytes:
        """The payload that accepts ``gate``, a gate ID and its task ID, now."""
        fields = {
            "v": 1,
            "kind": "gate_decision",
            "key_id": self.key_id,
            "nonce": NONCE,
            "ts": NOW,
            "gate_id": gate[0],
            "task_id": gate[1],
            "decision": "accepted",
            "note_sha256": "e" * 64,
            "artifacts": hashes(FILES),
        }
        return signing.canonical(fields | values)


class HomeStore(SqliteStore):
    """A store that knows its evalwright home, where ``add_gate`` puts each gate's files."""

    def __init__(self, conn: sqlite3.Connection, clock: FakeClock, home: Path) -> None:
        super().__init__(conn, clock)
        self.home = home

    def artifacts(self, gate: tuple[int, int]) -> Path:
        return self.home / f"tasks/{gate[1]}/artifacts"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = db.connect(tmp_path / "evalwright.db")
    try:
        db.migrate(connection)
        yield connection
    finally:
        connection.close()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


@pytest.fixture
def store(conn: sqlite3.Connection, tmp_path: Path) -> HomeStore:
    """A store whose own clock is far off: ``decide`` must use the one it is given."""
    return HomeStore(conn, FakeClock(5), tmp_path)


@pytest.fixture
def signer() -> Signer:
    return Signer()


def add_gate(
    store: HomeStore,
    status: str = "open",
    state: TaskState = TaskState.WAITING_GATE,
    purged_at: int | None = None,
    files: Mapping[str, bytes] = FILES,
) -> tuple[int, int]:
    """Add a task with one attempt and one gate. Returns the gate ID and the task ID.

    ``files`` are its class outputs. Like the runner's ``run.json``, each is in the evidence and
    in ``artifacts/``.
    """
    task_id = store.insert_task(
        owner="user",
        class_="research",
        template="research",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PRIVATE,
    )
    # Attempt and gate IDs that differ from the task's, so that a mix-up shows.
    attempt_id, gate_id = task_id + 40, task_id + 10
    with transaction(store.conn):
        store.conn.execute(
            "UPDATE tasks SET state = ?, purged_at = ? WHERE id = ?", (state, purged_at, task_id)
        )
        store.conn.execute(
            "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, "
            "state, started_at, evidence_dir) "
            "VALUES (?, ?, ?, 1, 'fake', 'fake', '1.0.0', 'ok', 0, 'e')",
            (attempt_id, f"uid-{attempt_id}", task_id),
        )
        store.conn.execute(
            "INSERT INTO gates (id, task_id, attempt_id, status, opened_at) VALUES (?, ?, ?, ?, 7)",
            (gate_id, task_id, attempt_id, status),
        )
        everything = {**files, "run.json": RUN_JSON}
        store.conn.executemany(
            "INSERT INTO evidence_files (attempt_id, path, sha256, bytes) VALUES (?, ?, ?, ?)",
            [
                (attempt_id, name, sha256, len(everything[name]))
                for name, sha256 in hashes(everything).items()
            ],
        )
    artifacts = store.artifacts((gate_id, task_id))
    artifacts.mkdir(parents=True)
    for name, data in everything.items():
        (artifacts / name).write_bytes(data)
    return gate_id, task_id


def rows(conn: sqlite3.Connection, table: str) -> list[dict[str, object]]:
    cursor = conn.execute(f"SELECT * FROM {table}")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor]


def snapshot(conn: sqlite3.Connection, *tables: str) -> dict[str, list[dict[str, object]]]:
    return {table: rows(conn, table) for table in tables}


def submit(store: HomeStore, clock: FakeClock, signer: Signer, payload: bytes) -> None:
    signature = signer.private.sign(payload)
    decide(store, clock, signer.public_key, payload, signature, home=store.home)


def refused(
    store: HomeStore,
    clock: FakeClock,
    signer: Signer,
    payload: bytes,
    signature: bytes | None = None,
) -> ErrorCode:
    """The code ``decide`` raises. Checks that it adds one ``refused`` row and changes no other."""
    before, audit = snapshot(store.conn, *TABLES), rows(store.conn, "audit")
    if signature is None:
        signature = signer.private.sign(payload)
    with pytest.raises(EvalwrightError) as caught:
        decide(store, clock, signer.public_key, payload, signature, home=store.home)
    code = caught.value.code
    assert not store.conn.in_transaction
    assert snapshot(store.conn, *TABLES) == before
    *earlier, event = rows(store.conn, "audit")
    assert earlier == audit
    assert (event["action"], event["actor"], event["at"]) == ("refused", "user", clock.now())
    assert json.loads(event["meta"]) == {"reason": code.name.lower(), "method": "gate.decide"}
    return code


@pytest.mark.parametrize("decision", ["accepted", "edited", "rejected"])
def test_a_valid_decision_is_stored_and_ends_the_task(conn, store, clock, signer, decision):
    other = add_gate(store)
    gate_id, task_id = add_gate(store)
    untouched = [row for row in rows(conn, "gates") if row["id"] == other[0]]
    payload = signer.payload((gate_id, task_id), decision=decision)
    signature = signer.private.sign(payload)
    clock.advance(20)

    decide(store, clock, signer.public_key, payload, signature, home=store.home)

    assert not conn.in_transaction
    [approval] = rows(conn, "approvals")
    assert approval["payload"].encode("utf-8") == payload
    assert base64.b64decode(approval["signature"], validate=True) == signature
    signed = json.loads(payload)
    for name in ("kind", "key_id", "nonce", "decision", "note_sha256"):
        assert approval[name] == signed[name]
    assert approval["at"] == NOW + 20

    [first, gate] = rows(conn, "gates")
    assert [first] == untouched
    assert (gate["status"], gate["decided_at"]) == ("decided", NOW + 20)
    assert gate["approval_id"] == approval["id"]

    task = store.get_task(task_id)
    assert (task.state, task.finished_at) == (TaskState.DONE, NOW + 20)
    assert store.get_task(other[1]).state is TaskState.WAITING_GATE

    [event] = rows(conn, "audit")
    assert (event["action"], event["task_id"], event["at"]) == ("gate_decided", task_id, NOW + 20)
    assert json.loads(event["meta"]) == {
        "gate_id": gate_id,
        "approval_id": approval["id"],
        "decision": decision,
    }

    [score] = rows(conn, "scores")
    del score["id"]
    assert score == {
        "task_id": task_id,
        "attempt_id": gate["attempt_id"],
        "name": "gate_decision",
        "value_num": None,
        "value_text": decision,
        "source": "user",
        "at": NOW + 20,
    }


def test_a_new_decision_replaces_the_one_of_a_tampered_gate(conn, store, clock, signer):
    gate = add_gate(store)
    submit(store, clock, signer, signer.payload(gate))
    [first] = rows(conn, "approvals")
    with transaction(conn):
        conn.execute("UPDATE gates SET status = 'tampered'")
        conn.execute("UPDATE tasks SET state = 'waiting_gate', finished_at = NULL")
    clock.advance(60)

    submit(store, clock, signer, signer.payload(gate, nonce=OTHER_NONCE, decision="rejected"))

    [kept, second] = rows(conn, "approvals")
    assert kept == first
    [row] = rows(conn, "gates")
    assert (row["status"], row["decided_at"]) == ("decided", NOW + 60)
    assert row["approval_id"] == second["id"] != first["id"]
    assert store.get_task(gate[1]).state is TaskState.DONE


def test_a_signature_by_another_key_is_refused(store, clock, signer):
    payload = signer.payload(add_gate(store))
    signature = Signer().private.sign(payload)
    assert refused(store, clock, signer, payload, signature) is ErrorCode.BAD_SIGNATURE


def test_a_payload_changed_after_signing_is_refused(store, clock, signer):
    payload = signer.payload(add_gate(store))
    changed = payload.replace(b'"v":1', b'"v":2')
    assert len(changed) == len(payload) and changed != payload
    signature = signer.private.sign(payload)
    assert refused(store, clock, signer, changed, signature) is ErrorCode.BAD_SIGNATURE


def test_a_payload_that_names_another_key_is_refused(store, clock, signer):
    payload = signer.payload(add_gate(store), key_id=Signer().key_id)
    assert refused(store, clock, signer, payload) is ErrorCode.BAD_SIGNATURE


@pytest.mark.parametrize(
    "payload",
    [b"", b"{", b"[]", b"{}", b"\xff", '{"v":1}'.encode("utf-16"), b"[" * 200_000],
    ids=["empty", "cut", "list", "no fields", "not UTF-8", "UTF-16", "nested too deeply"],
)
def test_signed_bytes_that_name_no_key_are_refused(store, clock, signer, payload):
    add_gate(store)
    assert refused(store, clock, signer, payload) is ErrorCode.BAD_SIGNATURE


def refused_until_corrected(
    store: HomeStore, clock: FakeClock, signer: Signer, gate: tuple[int, int], payload: bytes
) -> ErrorCode:
    """The code ``payload`` is refused with. Checks that the correct one is then accepted, so
    nothing else about the gate, the task or the nonce was the reason."""
    code = refused(store, clock, signer, payload)
    submit(store, clock, signer, signer.payload(gate))
    assert store.get_task(gate[1]).state is TaskState.DONE
    return code


# Each field, and the code for a value of the wrong type.
FIELD_CODES = {
    "v": ErrorCode.BAD_SIGNATURE,
    "kind": ErrorCode.INVALID_STATE,
    "key_id": ErrorCode.BAD_SIGNATURE,
    "nonce": ErrorCode.INVALID_STATE,
    "ts": ErrorCode.STALE_SIGNATURE,
    "gate_id": ErrorCode.NOT_FOUND,
    "task_id": ErrorCode.NOT_FOUND,
    "decision": ErrorCode.INVALID_STATE,
    "note_sha256": ErrorCode.INVALID_STATE,
    "artifacts": ErrorCode.INVALID_STATE,
}


@pytest.mark.parametrize("name", FIELD_CODES)
def test_a_signed_payload_without_a_field_is_refused(store, clock, signer, name):
    gate = add_gate(store)
    fields = json.loads(signer.payload(gate))
    del fields[name]
    payload = signing.canonical(fields)
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.BAD_SIGNATURE


@pytest.mark.parametrize(
    "wrong",
    [
        lambda right: None,
        lambda right: True,
        lambda right: float(right) if isinstance(right, int) else 1.5,
        lambda right: str(right) if isinstance(right, int) else 1,
        lambda right: [right],
        lambda right: 2**64,
    ],
    ids=["null", "boolean", "float", "string or number", "list", "over 64 bits"],
)
@pytest.mark.parametrize("name", FIELD_CODES)
def test_a_signed_field_of_the_wrong_type_is_refused(store, clock, signer, name, wrong):
    gate = add_gate(store)
    right = json.loads(signer.payload(gate))[name]
    payload = signer.payload(gate, **{name: wrong(right)})
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is FIELD_CODES[name]


def unsorted(payload: bytes) -> bytes:
    fields = dict(reversed(json.loads(payload).items()))
    return json.dumps(fields, separators=(",", ":")).encode("utf-8")


@pytest.mark.parametrize(
    "change",
    [
        lambda payload: json.dumps(json.loads(payload), sort_keys=True).encode("utf-8"),
        lambda payload: payload + b"\n",
        unsorted,
        lambda payload: payload.replace(b'"decision":', b'"decision":"rejected","decision":'),
        lambda payload: payload.replace(b'"v":1', b'"v":1,"v":1'),
        lambda payload: payload.replace(b'"accepted"', b'"\\u0061ccepted"'),
    ],
    ids=["spaces", "newline", "unsorted", "doubled key", "doubled pair", "escaped letter"],
)
def test_a_signed_payload_that_is_not_canonical_is_refused(store, clock, signer, change):
    gate = add_gate(store)
    right = signer.payload(gate)
    payload = change(right)
    # Other bytes, but json.loads() reads the same fields.
    assert payload != right and json.loads(payload) == json.loads(right)
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.BAD_SIGNATURE


@pytest.mark.parametrize(
    "value",
    [b"NaN", b"1e999", b'"\\ud800"', *(b"[" * n + b"]" * n for n in (500, 5_000, 200_000))],
    ids=["NaN", "infinity", "lone surrogate", "nested 500", "nested 5000", "nested 200000"],
)
def test_a_signed_value_that_has_no_canonical_form_is_refused(store, clock, signer, value):
    gate = add_gate(store)
    payload = signer.payload(gate).replace(b'"v":1', b'"v":' + value)
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.BAD_SIGNATURE


@pytest.mark.parametrize("values", [{"note": "The quick brown fox"}, {"v": 0}, {"v": 2}], ids=repr)
def test_an_extra_field_or_another_version_is_refused(store, clock, signer, values):
    gate = add_gate(store)
    payload = signer.payload(gate, **values)
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.BAD_SIGNATURE


def test_a_signed_action_of_another_kind_is_not_a_gate_decision(store, clock, signer):
    """It is canonical and has the fields of its own kind, so its signature isn't the problem."""
    gate = add_gate(store)
    fields = json.loads(signer.payload(gate, kind="label_change", to="public"))
    for name in ("gate_id", "decision", "note_sha256", "artifacts"):
        del fields[name]
    payload = signing.canonical(fields | {"from": "private"})
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("offset", [-301, 301])
def test_a_payload_over_300_seconds_off_is_stale(store, clock, signer, offset):
    payload = signer.payload(add_gate(store), ts=NOW + offset)
    assert refused(store, clock, signer, payload) is ErrorCode.STALE_SIGNATURE


@pytest.mark.parametrize("offset", [-300, 300])
def test_a_payload_exactly_300_seconds_off_is_accepted(store, clock, signer, offset):
    gate = add_gate(store)
    submit(store, clock, signer, signer.payload(gate, ts=NOW + offset))
    assert store.get_task(gate[1]).state is TaskState.DONE


@pytest.mark.parametrize("ts", [None, str(NOW), float(NOW), True])
def test_a_ts_that_is_not_an_integer_is_stale(store, clock, signer, ts):
    payload = signer.payload(add_gate(store), ts=ts)
    assert refused(store, clock, signer, payload) is ErrorCode.STALE_SIGNATURE


def test_a_used_nonce_is_refused_on_another_gate(store, clock, signer):
    submit(store, clock, signer, signer.payload(add_gate(store)))
    payload = signer.payload(add_gate(store))
    assert refused(store, clock, signer, payload) is ErrorCode.REPLAY


@pytest.mark.parametrize("known", [True, False], ids=["known gate", "unknown gate"])
@pytest.mark.parametrize(
    "values",
    [
        {"kind": "label_change"},
        {"kind": None},
        {"decision": "maybe"},
        {"decision": None},
        {"decision": ["accepted"]},
        {"nonce": None},
        {"nonce": {}},
        {"nonce": NONCE[:-1]},
        {"nonce": NONCE + "\n"},
        {"note_sha256": None},
        {"note_sha256": "a note, not its hash"},
    ],
    ids=repr,
)
def test_what_is_not_a_gate_decision_is_refused_before_any_lookup(
    store, clock, signer, values, known
):
    gate = add_gate(store)
    payload = signer.payload(gate if known else (UNKNOWN_ID, UNKNOWN_ID), **values)
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("name", ["gate_id", "task_id"])
@pytest.mark.parametrize("value", [UNKNOWN_ID, 0, -1, 2**63, True, 1.0, "1", None, [1]])
def test_an_unknown_id_is_not_found(store, clock, signer, name, value):
    payload = signer.payload(add_gate(store), **{name: value})
    assert refused(store, clock, signer, payload) is ErrorCode.NOT_FOUND


@pytest.mark.parametrize("status", ["decided", "closed"])
def test_a_gate_that_is_not_open_or_tampered_is_refused(store, clock, signer, status):
    # The task could still move, so it is the gate's status that is refused.
    payload = signer.payload(add_gate(store, status))
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


def test_a_gate_of_another_task_is_refused(store, clock, signer):
    (gate_id, _), (_, other_task_id) = add_gate(store), add_gate(store)
    payload = signer.payload((gate_id, other_task_id))
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("state", [TaskState.DONE, TaskState.WAITING_GATE])
def test_a_tampered_gate_of_a_purged_task_is_refused(store, clock, signer, state):
    payload = signer.payload(add_gate(store, "tampered", state, purged_at=NOW - 1))
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("state", [s for s in TaskState if s is not TaskState.WAITING_GATE])
def test_an_open_gate_of_a_task_that_is_not_waiting_is_refused(store, clock, signer, state):
    payload = signer.payload(add_gate(store, state=state))
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({"key_id": "0" * 16}, ErrorCode.BAD_SIGNATURE),
        ({"ts": NOW - 301}, ErrorCode.STALE_SIGNATURE),
        ({"kind": "label_change"}, ErrorCode.INVALID_STATE),
        ({"gate_id": UNKNOWN_ID}, ErrorCode.NOT_FOUND),
    ],
)
def test_a_refusal_does_not_use_up_the_nonce(store, clock, signer, values, code):
    gate = add_gate(store)
    assert refused(store, clock, signer, signer.payload(gate, **values)) is code
    submit(store, clock, signer, signer.payload(gate))
    assert store.get_task(gate[1]).state is TaskState.DONE


def test_the_signature_is_checked_before_the_time(store, clock, signer):
    payload = signer.payload(add_gate(store), ts=NOW - 301)
    signature = Signer().private.sign(payload)
    assert refused(store, clock, signer, payload, signature) is ErrorCode.BAD_SIGNATURE


def test_the_time_is_checked_before_the_nonce(store, clock, signer):
    submit(store, clock, signer, signer.payload(add_gate(store)))
    payload = signer.payload(add_gate(store), ts=NOW - 301)
    assert refused(store, clock, signer, payload) is ErrorCode.STALE_SIGNATURE


@pytest.mark.parametrize("values", [{}, {"kind": "label_change"}, {"gate_id": UNKNOWN_ID}])
def test_the_nonce_is_checked_before_the_kind_and_the_gate(store, clock, signer, values):
    gate = add_gate(store)
    submit(store, clock, signer, signer.payload(gate))  # so the gate is decided
    payload = signer.payload(gate, **values)
    assert refused(store, clock, signer, payload) is ErrorCode.REPLAY


@pytest.mark.parametrize("table", ["approvals", "audit", "scores"])
def test_a_write_that_fails_undoes_the_others(conn, store, clock, signer, table):
    """Whichever row can't be added, none is. This is a bug, not a refusal, so isn't audited."""
    gate = add_gate(store)
    conn.execute(
        f"CREATE TRIGGER broken AFTER INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    before = snapshot(conn, *TABLES, "audit")

    with pytest.raises(sqlite3.IntegrityError, match="broken"):
        submit(store, clock, signer, signer.payload(gate))

    assert not conn.in_transaction
    assert snapshot(conn, *TABLES, "audit") == before


DECISIONS = ["accepted", "edited", "rejected"]
CHANGED = b"# review\n"  # one byte differs


@pytest.mark.parametrize("decision", DECISIONS)
def test_a_file_changed_after_signing_is_refused(store, clock, signer, decision):
    gate = add_gate(store)
    draft = store.artifacts(gate) / "review.md"
    payload = signer.payload(gate, decision=decision)
    draft.write_bytes(CHANGED)
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE

    draft.write_bytes(FILES["review.md"])
    submit(store, clock, signer, payload)  # the same nonce
    assert store.get_task(gate[1]).state is TaskState.DONE


def test_a_draft_changed_before_signing_is_not_accepted_as_it_was(store, clock, signer):
    gate = add_gate(store)
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    payload = signer.payload(gate, artifacts=hashes(FILES | {"review.md": CHANGED}))
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE
    with pytest.raises(EvalwrightError) as caught:
        submit(store, clock, signer, payload)
    assert "--edited" in caught.value.data["hint"]


@pytest.mark.parametrize("decision", ["edited", "rejected"])
def test_a_draft_changed_before_signing_can_be_edited_or_rejected(store, clock, signer, decision):
    gate = add_gate(store)
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    signed = hashes(FILES | {"review.md": CHANGED})
    submit(store, clock, signer, signer.payload(gate, decision=decision, artifacts=signed))
    [approval] = rows(store.conn, "approvals")
    assert approval["decision"] == decision
    assert json.loads(approval["payload"])["artifacts"] == signed
    assert store.get_task(gate[1]).state is TaskState.DONE


def link_to_a_copy(path: Path) -> None:
    copy = path.parents[1] / "copy.md"
    copy.write_bytes(FILES["review.md"])
    path.symlink_to(copy)


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize(
    "plant",
    [lambda path: None, link_to_a_copy, os.mkdir, os.mkfifo],
    ids=["nothing", "symlink", "folder", "fifo"],
)
def test_an_unsafe_or_missing_file_is_refused(store, clock, signer, no_hang, plant, decision):
    gate = add_gate(store)
    draft = store.artifacts(gate) / "review.md"
    draft.unlink()
    plant(draft)
    payload = signer.payload(gate, decision=decision)
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("decision", DECISIONS)
def test_a_linked_artifacts_folder_is_refused(store, clock, signer, decision):
    gate = add_gate(store)
    artifacts = store.artifacts(gate)
    artifacts.symlink_to(artifacts.rename(artifacts.with_name("moved")))
    payload = signer.payload(gate, decision=decision)
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize(
    "files",
    [
        {"review.md": FILES["review.md"]},
        FILES | {"notes.txt": b"notes"},
        FILES | {"run.json": RUN_JSON},
    ],
    ids=["too few", "too many", "a runner file"],
)
def test_a_map_of_other_files_than_the_gates_is_refused(store, clock, signer, files, decision):
    gate = add_gate(store)
    for name, data in files.items():  # they all match, so it is the paths that are refused
        (store.artifacts(gate) / name).write_bytes(data)
    payload = signer.payload(gate, decision=decision, artifacts=hashes(files))
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("known", [True, False], ids=["known gate", "unknown gate"])
@pytest.mark.parametrize(
    "artifacts",
    [
        {},
        [],
        ["review.md"],
        "review.md",
        None,
        *(hashes(FILES) | {"review.md": value} for value in (1, None, "a" * 63, "a" * 64 + "\n")),
        {name: sha256.upper() for name, sha256 in hashes(FILES).items()},
    ],
    ids=repr,
)
def test_a_malformed_map_is_refused_before_any_lookup(store, clock, signer, artifacts, known):
    gate = add_gate(store)
    ids = gate if known else (UNKNOWN_ID, UNKNOWN_ID)
    payload = signer.payload(ids, artifacts=artifacts)
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.INVALID_STATE


def test_a_path_that_is_signed_twice_is_not_canonical(store, clock, signer):
    gate = add_gate(store)
    right = signer.payload(gate)
    other = b'"review.md":"' + b"0" * 64 + b'",'
    payload = right.replace(b'"review.md":', other + b'"review.md":')
    assert payload != right and json.loads(payload) == json.loads(right)
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.BAD_SIGNATURE


def test_paths_that_are_not_sorted_are_not_canonical(store, clock, signer):
    gate = add_gate(store)
    right = signer.payload(gate)
    fields = json.loads(right)
    fields["artifacts"] = dict(reversed(fields["artifacts"].items()))
    payload = json.dumps(fields, separators=(",", ":")).encode("utf-8")
    assert payload != right and json.loads(payload) == json.loads(right)
    code = refused_until_corrected(store, clock, signer, gate, payload)
    assert code is ErrorCode.BAD_SIGNATURE


@pytest.mark.parametrize(("stored", "other"), [("NFC", "NFD"), ("NFD", "NFC")])
def test_a_path_is_compared_without_normalizing_it(store, clock, signer, stored, other):
    name, other_name = (unicodedata.normalize(form, "café.md") for form in (stored, other))
    assert name != other_name
    gate = add_gate(store, files={name: b"menu"})
    # A file with each name, so it is the path that is refused.
    (store.artifacts(gate) / other_name).write_bytes(b"menu")
    payload = signer.payload(gate, artifacts=hashes({other_name: b"menu"}))
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE

    submit(store, clock, signer, signer.payload(gate, artifacts=hashes({name: b"menu"})))
    assert store.get_task(gate[1]).state is TaskState.DONE


def test_the_gates_artifacts_are_the_class_outputs_of_its_attempt(conn, store):
    add_gate(store, files={"other.md": b"of another attempt"})
    add_gate(store)
    attempt_id = rows(conn, "gates")[1]["attempt_id"]
    assert gate_artifacts(conn, attempt_id) == hashes(FILES)


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize("files", [{}, {"run.json": RUN_JSON}, FILES], ids=["{}", "run", "review"])
def test_a_gate_without_class_outputs_cannot_be_decided(
    conn, store, clock, signer, files, decision
):
    gate = add_gate(store, files={})
    for name, data in files.items():
        (store.artifacts(gate) / name).write_bytes(data)
    [row] = rows(conn, "gates")
    assert gate_artifacts(conn, row["attempt_id"]) == {}
    payload = signer.payload(gate, decision=decision, artifacts=hashes(files))
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


def test_an_extra_file_changes_nothing(store, clock, signer):
    gate = add_gate(store)
    (store.artifacts(gate) / "gate_note.txt").write_bytes(b"a note")
    submit(store, clock, signer, signer.payload(gate))
    assert store.get_task(gate[1]).state is TaskState.DONE


def test_the_files_are_read_inside_the_transaction(conn, store, clock, signer, monkeypatch):
    in_transaction = []

    def match(*args, **kwargs):
        in_transaction.append(conn.in_transaction)
        return files_match(*args, **kwargs)

    monkeypatch.setattr(gates, "files_match", match)
    submit(store, clock, signer, signer.payload(add_gate(store)))
    assert in_transaction == [True]


@pytest.mark.parametrize(
    ("decision", "files"),
    [
        ("accepted", {"review.md": CHANGED}),
        ("accepted", FILES | {"review.md": CHANGED}),
        ("edited", FILES | {"review.md": CHANGED}),
    ],
    ids=["other paths", "not the evidence", "not the files"],
)
def test_a_refusal_never_names_a_path_or_a_hash(store, clock, signer, decision, files):
    payload = signer.payload(add_gate(store), decision=decision, artifacts=hashes(files))
    with pytest.raises(EvalwrightError) as caught:
        submit(store, clock, signer, payload)
    assert caught.value.code is ErrorCode.INVALID_STATE
    [event] = rows(store.conn, "audit")
    told = f"{caught.value.message} {caught.value.data} {event}"
    for name, sha256 in hashes(files).items():
        assert name not in told and sha256 not in told


@pytest.fixture
def task_dir(tmp_path: Path) -> Path:
    """A task folder with ``FILES``."""
    artifacts = tmp_path / "task/artifacts"
    artifacts.mkdir(parents=True)
    for name, data in FILES.items():
        (artifacts / name).write_bytes(data)
    return tmp_path / "task"


@pytest.mark.parametrize("purged", [False, True])
def test_unchanged_files_match(task_dir, purged):
    (task_dir / "artifacts/gate_note.txt").write_bytes(b"a note")
    assert files_match(task_dir, hashes(FILES), purged=purged) is True


@pytest.mark.parametrize("name", ["task/artifacts/review.md", "task/artifacts", "task"])
def test_only_a_purged_tasks_files_may_be_missing(task_dir, name):
    (task_dir.parent / name).rename(task_dir.parent / "moved")
    assert files_match(task_dir, hashes(FILES), purged=True) is True
    assert files_match(task_dir, hashes(FILES), purged=False) is False


@pytest.mark.parametrize("others", ["there", "gone"])
@pytest.mark.parametrize("purged", [False, True])
@pytest.mark.parametrize(
    "plant",
    [lambda path: path.write_bytes(CHANGED), link_to_a_copy, os.mkdir, os.mkfifo],
    ids=["changed", "symlink", "folder", "fifo"],
)
def test_a_file_that_is_there_must_match(task_dir, no_hang, plant, purged, others):
    if others == "gone":
        (task_dir / "artifacts/review.json").unlink()
    draft = task_dir / "artifacts/review.md"
    draft.unlink()
    plant(draft)
    assert files_match(task_dir, hashes(FILES), purged=purged) is False


@pytest.mark.parametrize("purged", [False, True])
@pytest.mark.parametrize(
    "name", ["", ".", "..", "../run/prompt.md", "/etc/hostname", "nul\0", "x" * 300]
)
def test_a_name_that_no_artifact_can_have_does_not_match(task_dir, name, purged):
    artifacts = hashes(FILES) | {name: "a" * 64}
    assert files_match(task_dir, artifacts, purged=purged) is False


@pytest.fixture
def break_open(monkeypatch) -> Callable[[int], None]:
    """Makes every ``os.open`` of ``review.md`` fail with an errno, until ``monkeypatch.undo``."""
    real_open = os.open

    def start(code: int) -> None:
        def fail(path, *args, **kwargs):
            if Path(path).name == "review.md":
                raise OSError(code, os.strerror(code))
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", fail)

    return start


SHORTAGES = [errno.EMFILE, errno.ENFILE, errno.ENOMEM]


@pytest.mark.parametrize("purged", [False, True])
@pytest.mark.parametrize("code", SHORTAGES, ids=errno.errorcode.get)
def test_a_shortage_is_not_a_mismatch(task_dir, break_open, code, purged):
    break_open(code)
    with pytest.raises(OSError) as caught:
        files_match(task_dir, hashes(FILES), purged=purged)
    assert caught.value.errno == code


@pytest.mark.parametrize("purged", [False, True])
def test_a_file_that_cannot_be_read_does_not_match(task_dir, break_open, purged):
    break_open(errno.EIO)
    assert files_match(task_dir, hashes(FILES), purged=purged) is False


def test_a_decision_during_a_shortage_stores_nothing(conn, store, clock, signer, break_open):
    payload = signer.payload(add_gate(store))
    before = snapshot(conn, *TABLES, "audit")
    break_open(errno.EMFILE)
    with pytest.raises(OSError) as caught:
        submit(store, clock, signer, payload)
    assert caught.value.errno == errno.EMFILE
    assert not conn.in_transaction
    assert snapshot(conn, *TABLES, "audit") == before


def decided_gate(
    store: HomeStore, clock: FakeClock, signer: Signer, **values: object
) -> tuple[int, int]:
    """Add a gate and decide it. ``values`` go in the payload."""
    gate = add_gate(store)
    submit(store, clock, signer, signer.payload(gate, **values))
    return gate


def tamper(conn: sqlite3.Connection, table: str, row_id: int, **values: object) -> None:
    """Change columns of one row directly, as anyone who can write the database file could."""
    columns = ", ".join(f"{name} = ?" for name in values)
    with transaction(conn):
        changed = conn.execute(
            f"UPDATE {table} SET {columns} WHERE id = ?", (*values.values(), row_id)
        ).rowcount
    assert changed == 1


def mark_purged(store: HomeStore, gate: tuple[int, int]) -> None:
    """Set the task's ``purged_at``. What happens to its files is left to the test."""
    tamper(store.conn, "tasks", gate[1], purged_at=NOW)


def gate_row(conn: sqlite3.Connection, gate: tuple[int, int]) -> dict[str, object]:
    [found] = [each for each in rows(conn, "gates") if each["id"] == gate[0]]
    return found


def verify(store: HomeStore, clock: FakeClock, signer: Signer, gate: tuple[int, int]) -> bool:
    return verify_stored(store, clock, signer.public_key, gate[0], home=store.home)


def assert_holds(store: HomeStore, clock: FakeClock, signer: Signer, gate: tuple[int, int]) -> None:
    """Check that the stored decision verifies and that this writes nothing."""
    before = snapshot(store.conn, *TABLES, "audit")
    assert verify(store, clock, signer, gate) is True
    assert not store.conn.in_transaction
    assert snapshot(store.conn, *TABLES, "audit") == before


def assert_tampered(
    store: HomeStore,
    clock: FakeClock,
    signer: Signer,
    gate: tuple[int, int],
    *,
    reopens: bool = True,
) -> None:
    """Check that the stored decision fails, and exactly what this writes, once.

    ``gate`` is the gate's ID and the ID of the task that its row names now.
    """
    conn, (gate_id, task_id) = store.conn, gate
    approval_id = gate_row(conn, gate)["approval_id"]
    expected, audit = snapshot(conn, *TABLES), rows(conn, "audit")
    for each in expected["gates"]:
        if each["id"] == gate_id:
            each["status"] = "tampered"
    for each in expected["tasks"]:
        if each["id"] == task_id and reopens:
            each |= {"state": "waiting_gate", "finished_at": None}
    clock.advance(1000)
    at = clock.now()

    assert verify(store, clock, signer, gate) is False

    assert not conn.in_transaction
    assert snapshot(conn, *TABLES) == expected
    *earlier, event = rows(conn, "audit")
    assert earlier == audit
    assert (event["action"], event["actor"]) == ("gate_tampered", "core")
    assert (event["task_id"], event["at"]) == (task_id, at)
    assert json.loads(event["meta"]) == {"gate_id": gate_id, "approval_id": approval_id}

    clock.advance(1)
    assert verify(store, clock, signer, gate) is False
    assert snapshot(conn, *TABLES) == expected
    assert rows(conn, "audit") == [*earlier, event]


@pytest.mark.parametrize("decision", DECISIONS)
def test_an_untouched_decision_holds_however_old_it_is(store, clock, signer, decision):
    gate = decided_gate(store, clock, signer, decision=decision)
    assert_holds(store, clock, signer, gate)
    clock.advance(301)
    assert_holds(store, clock, signer, gate)


def change_byte(text: str, index: int, to: str) -> str:
    assert text[index] != to
    return text[:index] + to + text[index + 1 :]


@pytest.mark.parametrize(
    "change",
    [
        lambda payload: payload.replace('"accepted"', '"bccepted"'),
        lambda payload: payload.replace(f'"ts":{NOW}', f'"ts":{NOW + 1}'),
        lambda payload: change_byte(payload, 0, "["),
        lambda payload: change_byte(payload, 0, "\0"),
    ],
    ids=["decision", "ts", "not JSON", "NUL"],
)
def test_a_changed_payload_reopens_the_task(conn, store, clock, signer, change):
    gate = decided_gate(store, clock, signer)
    [approval] = rows(conn, "approvals")
    changed = change(approval["payload"])
    assert len(changed) == len(approval["payload"]) and changed != approval["payload"]
    tamper(conn, "approvals", approval["id"], payload=changed)
    assert_tampered(store, clock, signer, gate)


BASE64 = string.ascii_uppercase + string.ascii_lowercase + string.digits + "+/"


@pytest.mark.parametrize("index", [0, 40, 85, 86, 87])
@pytest.mark.parametrize("to", ["the next letter", "*", "\0"])
def test_a_changed_signature_reopens_the_task(conn, store, clock, signer, index, to):
    """Also in the two padding characters, and in the one before them. The last 4 bits of that
    one are unused, so the next letter decodes to the same signature."""
    gate = decided_gate(store, clock, signer)
    [approval] = rows(conn, "approvals")
    signature = approval["signature"]
    assert len(signature) == 88 and signature.endswith("==")
    if to == "the next letter":
        to = BASE64[BASE64.find(signature[index]) + 1 & 63]
    changed = change_byte(signature, index, to)
    if index == 85 and to in BASE64:
        assert base64.b64decode(changed) == base64.b64decode(signature)
    tamper(conn, "approvals", approval["id"], signature=changed)
    assert_tampered(store, clock, signer, gate)


@pytest.mark.parametrize("column", ["payload", "signature", "nonce", "note_sha256"])
def test_a_column_that_is_not_utf_8_reopens_the_task(conn, store, clock, signer, column):
    """Python can't read such a text, so this puts it back before it looks at the rows."""
    gate = decided_gate(store, clock, signer)
    [approval] = rows(conn, "approvals")
    with transaction(conn):
        conn.execute(f"UPDATE approvals SET {column} = CAST(x'ff' || substr({column}, 2) AS TEXT)")
    with pytest.raises(sqlite3.OperationalError, match="UTF-8"):
        rows(conn, "approvals")

    assert verify(store, clock, signer, gate) is False

    tamper(conn, "approvals", approval["id"], **{column: approval[column]})
    assert gate_row(conn, gate)["status"] == "tampered"
    task = store.get_task(gate[1])
    assert (task.state, task.finished_at) == (TaskState.WAITING_GATE, None)
    assert [event["action"] for event in rows(conn, "audit")] == ["gate_decided", "gate_tampered"]


def test_a_tampered_gate_stays_so_when_the_change_is_undone(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    draft = store.artifacts(gate) / "review.md"
    draft.write_bytes(CHANGED)
    assert_tampered(store, clock, signer, gate)
    draft.write_bytes(FILES["review.md"])
    before = snapshot(conn, *TABLES, "audit")
    assert verify(store, clock, signer, gate) is False
    assert snapshot(conn, *TABLES, "audit") == before


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("kind", "label_change"),
        ("decision", "rejected"),
        ("decision", None),
        ("note_sha256", "f" * 64),
        ("note_sha256", None),
        ("nonce", OTHER_NONCE),
    ],
)
def test_a_changed_approval_column_reopens_the_task(conn, store, clock, signer, column, value):
    gate = decided_gate(store, clock, signer)
    [approval] = rows(conn, "approvals")
    tamper(conn, "approvals", approval["id"], **{column: value})
    assert_tampered(store, clock, signer, gate)


def test_the_approval_of_another_gate_reopens_the_task(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    other = decided_gate(store, clock, signer, nonce=OTHER_NONCE)
    tamper(conn, "gates", gate[0], approval_id=gate_row(conn, other)["approval_id"])
    assert_tampered(store, clock, signer, gate)
    assert_holds(store, clock, signer, other)


def test_a_decided_gate_without_an_approval_reopens_the_task(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    tamper(conn, "gates", gate[0], approval_id=None)
    assert_tampered(store, clock, signer, gate)


def test_a_gate_moved_to_another_task_reopens_that_task(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    other = decided_gate(store, clock, signer, nonce=OTHER_NONCE)
    tamper(conn, "gates", gate[0], task_id=other[1])
    assert_tampered(store, clock, signer, (gate[0], other[1]))
    assert store.get_task(gate[1]).state is TaskState.DONE


def test_a_gate_moved_to_a_task_that_is_not_done_leaves_that_task(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    other = add_gate(store, state=TaskState.RUNNING)
    tamper(conn, "gates", gate[0], task_id=other[1])
    assert_tampered(store, clock, signer, (gate[0], other[1]), reopens=False)


@pytest.mark.parametrize("edit", ["another task ID", "task deleted"])
def test_a_gate_without_its_task_is_tampered(conn, store, clock, signer, edit):
    """With the task's row deleted, the signed IDs and the files still match."""
    gate_id, task_id = decided_gate(store, clock, signer)
    conn.execute("PRAGMA foreign_keys = OFF")
    if edit == "another task ID":
        tamper(conn, "gates", gate_id, task_id=UNKNOWN_ID)
        task_id = UNKNOWN_ID
    else:
        with transaction(conn):
            assert conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,)).rowcount == 1
    conn.execute("PRAGMA foreign_keys = ON")
    assert_tampered(store, clock, signer, (gate_id, task_id), reopens=False)


def test_a_task_column_that_is_not_utf_8_does_not_matter(conn, store, clock, signer):
    """Python can't read such a text, so this puts it back before it looks at the task."""
    gate = decided_gate(store, clock, signer)
    template = store.get_task(gate[1]).template
    with transaction(conn):
        conn.execute("UPDATE tasks SET template = CAST(x'ff' AS TEXT) WHERE id = ?", (gate[1],))
    with pytest.raises(sqlite3.OperationalError, match="UTF-8"):
        store.get_task(gate[1])
    before = snapshot(conn, "gates", "audit")

    assert verify(store, clock, signer, gate) is True
    assert snapshot(conn, "gates", "audit") == before

    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    assert verify(store, clock, signer, gate) is False
    assert gate_row(conn, gate)["status"] == "tampered"
    assert [event["action"] for event in rows(conn, "audit")] == ["gate_decided", "gate_tampered"]
    tamper(conn, "tasks", gate[1], template=template)
    assert store.get_task(gate[1]).state is TaskState.WAITING_GATE


def swap_approval(conn: sqlite3.Connection, signer: Signer, payload: bytes) -> None:
    """Put another signed payload in the only approval, with the columns to match.

    The owner may have signed it for a decision that was refused.
    """
    [approval] = rows(conn, "approvals")
    values = {
        "kind": json.loads(payload)["kind"],
        "payload": payload.decode("utf-8"),
        "signature": base64.b64encode(signer.private.sign(payload)).decode("ascii"),
    }
    tamper(conn, "approvals", approval["id"], **values)


def test_a_signed_action_of_another_kind_is_not_a_stored_decision(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    fields = json.loads(signer.payload(gate, kind="label_change", to="public"))
    for name in ("gate_id", "decision", "note_sha256", "artifacts"):
        del fields[name]
    swap_approval(conn, signer, signing.canonical(fields | {"from": "private"}))
    assert_tampered(store, clock, signer, gate)


def test_a_decision_signed_for_another_gate_of_the_task_reopens_it(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    swap_approval(conn, signer, signer.payload((gate[0] + 1, gate[1])))
    assert_tampered(store, clock, signer, gate)


@pytest.mark.parametrize("name", ["gate_id", "task_id"])
def test_a_stored_id_that_is_a_float_does_not_match(conn, store, clock, signer, name):
    gate = decided_gate(store, clock, signer)
    right = json.loads(signer.payload(gate))[name]
    swap_approval(conn, signer, signer.payload(gate, **{name: float(right)}))
    assert_tampered(store, clock, signer, gate)


def test_a_payload_that_names_another_key_than_its_row_reopens_the_task(conn, store, clock, signer):
    """The row's ``key_id`` is the configured one, so the decision is checked."""
    gate = decided_gate(store, clock, signer)
    swap_approval(conn, signer, signer.payload(gate, key_id=Signer().key_id))
    assert_tampered(store, clock, signer, gate)


def another_letter(public_key: str) -> str:
    return change_byte(public_key, 20, "B" if public_key[20] == "A" else "A")


# What the config can have instead of the key that signed, made from that one.
WRONG_KEYS = {
    "another key": lambda right: Signer().public_key,
    "another letter": another_letter,
    "none": lambda right: "",
    "no prefix": lambda right: right.removeprefix("ed25519:"),
    "not base64": lambda right: change_byte(right, 20, "*"),
    "not ASCII": lambda right: change_byte(right, 20, "\u00e9"),
    "too short": lambda right: right[:-4],
    "too long": lambda right: right.replace("ed25519:", "ed25519:AAAA"),
}
every_wrong_key = pytest.mark.parametrize("wrong", WRONG_KEYS.values(), ids=WRONG_KEYS)


def assert_unverified(
    store: HomeStore, clock: FakeClock, public_key: str, gate: tuple[int, int]
) -> None:
    """Check that the stored decision doesn't count as intact and that nothing is written."""
    before = snapshot(store.conn, *TABLES, "audit")
    assert verify_stored(store, clock, public_key, gate[0], home=store.home) is False
    assert not store.conn.in_transaction
    assert snapshot(store.conn, *TABLES, "audit") == before


@every_wrong_key
@pytest.mark.parametrize("purged", [False, True])
def test_a_wrong_key_changes_nothing_and_the_right_one_verifies_again(
    store, clock, signer, wrong, purged
):
    gate = decided_gate(store, clock, signer)
    if purged:
        mark_purged(store, gate)
    assert_unverified(store, clock, wrong(signer.public_key), gate)
    assert_holds(store, clock, signer, gate)


@every_wrong_key
def test_a_tampered_decision_is_only_found_with_the_right_key(store, clock, signer, wrong):
    gate = decided_gate(store, clock, signer)
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    assert_unverified(store, clock, wrong(signer.public_key), gate)
    assert_tampered(store, clock, signer, gate)


@pytest.mark.parametrize("value", ["0" * 16, ""])
def test_a_changed_key_id_is_unverified(conn, store, clock, signer, value):
    gate = decided_gate(store, clock, signer)
    [approval] = rows(conn, "approvals")
    tamper(conn, "approvals", approval["id"], key_id=value)
    assert_unverified(store, clock, signer.public_key, gate)
    tamper(conn, "approvals", approval["id"], key_id=approval["key_id"])
    assert_holds(store, clock, signer, gate)


def test_a_key_id_that_is_not_utf_8_is_unverified(conn, store, clock, signer):
    """Python can't read such a text, so this puts it back before it looks at the rows."""
    gate = decided_gate(store, clock, signer)
    [approval] = rows(conn, "approvals")
    before = snapshot(conn, *TABLES, "audit")
    with transaction(conn):
        conn.execute("UPDATE approvals SET key_id = CAST(x'ff' || substr(key_id, 2) AS TEXT)")

    assert verify(store, clock, signer, gate) is False

    tamper(conn, "approvals", approval["id"], key_id=approval["key_id"])
    assert snapshot(conn, *TABLES, "audit") == before


def test_without_a_valid_key_a_missing_approval_is_unverified_too(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    tamper(conn, "gates", gate[0], approval_id=None)
    assert_unverified(store, clock, "", gate)
    assert_tampered(store, clock, signer, gate)


@pytest.mark.parametrize("decision", DECISIONS)
def test_a_new_key_can_decide_again_on_an_unverified_gate(conn, store, clock, signer, decision):
    gate = decided_gate(store, clock, signer)
    [first], [task], audit = (rows(conn, table) for table in ("approvals", "tasks", "audit"))
    owner = Signer()
    clock.advance(60)

    payload = owner.payload(gate, nonce=OTHER_NONCE, ts=clock.now(), decision=decision)
    submit(store, clock, owner, payload)

    [kept, second] = rows(conn, "approvals")
    assert kept == first
    assert (second["key_id"], second["decision"]) == (owner.key_id, decision)
    decided = gate_row(conn, gate)
    assert (decided["status"], decided["decided_at"]) == ("decided", NOW + 60)
    assert decided["approval_id"] == second["id"]
    assert task["finished_at"] == NOW
    assert rows(conn, "tasks") == [task]
    *earlier, event = rows(conn, "audit")
    assert earlier == audit
    assert (event["action"], event["actor"]) == ("gate_decided", "user")
    assert (event["task_id"], event["at"]) == (gate[1], NOW + 60)
    assert json.loads(event["meta"]) == {
        "gate_id": gate[0],
        "approval_id": second["id"],
        "decision": decision,
    }
    assert [score["value_text"] for score in rows(conn, "scores")] == ["accepted", decision]
    assert_holds(store, clock, owner, gate)
    assert_unverified(store, clock, signer.public_key, gate)

    # It is intact now, so the same key can't decide a third time.
    payload = owner.payload(gate, nonce="ab" * 16, ts=clock.now())
    assert refused(store, clock, owner, payload) is ErrorCode.INVALID_STATE


def test_a_decision_with_a_changed_key_id_can_be_made_again(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    [approval] = rows(conn, "approvals")
    tamper(conn, "approvals", approval["id"], key_id="0" * 16)
    submit(store, clock, signer, signer.payload(gate, nonce=OTHER_NONCE))
    assert_holds(store, clock, signer, gate)


def test_a_new_decision_on_an_intact_one_is_refused(store, clock, signer):
    gate = decided_gate(store, clock, signer)
    payload = signer.payload(gate, nonce=OTHER_NONCE)
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


def test_an_unverified_gate_of_a_purged_task_is_refused(store, clock, signer):
    gate = decided_gate(store, clock, signer)
    mark_purged(store, gate)
    owner = Signer()
    payload = owner.payload(gate, nonce=OTHER_NONCE)
    assert refused(store, clock, owner, payload) is ErrorCode.INVALID_STATE


@pytest.mark.parametrize("state", [s for s in TaskState if s is not TaskState.DONE])
def test_an_unverified_gate_of_a_task_that_is_not_done_is_refused(
    conn, store, clock, signer, state
):
    gate = decided_gate(store, clock, signer)
    tamper(conn, "tasks", gate[1], state=state)
    owner = Signer()
    payload = owner.payload(gate, nonce=OTHER_NONCE)
    assert refused(store, clock, owner, payload) is ErrorCode.INVALID_STATE


def test_an_unverified_gate_does_not_take_a_changed_draft_as_accepted(store, clock, signer):
    gate = decided_gate(store, clock, signer)
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    owner = Signer()
    signed = hashes(FILES | {"review.md": CHANGED})
    payload = owner.payload(gate, nonce=OTHER_NONCE, artifacts=signed)
    assert refused(store, clock, owner, payload) is ErrorCode.INVALID_STATE

    values = {"nonce": OTHER_NONCE, "decision": "edited", "artifacts": signed}
    submit(store, clock, owner, owner.payload(gate, **values))
    assert_holds(store, clock, owner, gate)


def test_a_new_decision_on_a_reopened_gate_holds(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    [first] = rows(conn, "approvals")
    tamper(conn, "approvals", first["id"], decision="rejected")
    assert_tampered(store, clock, signer, gate)

    submit(store, clock, signer, signer.payload(gate, nonce=OTHER_NONCE, ts=clock.now()))

    decided = gate_row(conn, gate)
    assert decided["status"] == "decided"
    assert decided["approval_id"] not in (None, first["id"])
    task = store.get_task(gate[1])
    assert (task.state, task.finished_at) == (TaskState.DONE, clock.now())
    assert_holds(store, clock, signer, gate)


def test_a_tampered_decision_on_a_purged_task_only_marks_the_gate(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    mark_purged(store, gate)
    [approval] = rows(conn, "approvals")
    tamper(conn, "approvals", approval["id"], decision="rejected")
    assert_tampered(store, clock, signer, gate, reopens=False)
    task = store.get_task(gate[1])
    assert (task.state, task.finished_at) == (TaskState.DONE, NOW)

    payload = signer.payload(gate, nonce=OTHER_NONCE, ts=clock.now())
    assert refused(store, clock, signer, payload) is ErrorCode.INVALID_STATE


def verify_in_a_list(
    store: HomeStore, clock: FakeClock, public_key: str, gate_id: int, *, home: Path
) -> bool:
    """``verify_stored`` as ``gate.list`` does it. Only a gate whose decision holds isn't listed."""
    listed = list_gates(store, clock, public_key, {}, home=home)["gates"]
    return gate_id not in [entry["gate_id"] for entry in listed]


@pytest.fixture(params=["alone", "in a list"])
def each_way(request, monkeypatch) -> None:
    """Run the test twice: a list reads the later decisions of all gates at once."""
    if request.param == "in a list":
        monkeypatch.setitem(globals(), "verify_stored", verify_in_a_list)


def reject_a_change(
    store: HomeStore, clock: FakeClock, signer: Signer, gate: tuple[int, int]
) -> None:
    """Change the draft of an accepted gate, and reject that once the change is found."""
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    assert verify(store, clock, signer, gate) is False
    signed = hashes(FILES | {"review.md": CHANGED})
    values = {"nonce": OTHER_NONCE, "decision": "rejected", "artifacts": signed}
    submit(store, clock, signer, signer.payload(gate, **values))
    assert_holds(store, clock, signer, gate)


def put_back_the_first(
    store: HomeStore, clock: FakeClock, signer: Signer, first: Signer | None = None
) -> tuple[tuple[int, int], int]:
    """Accept a gate, change its file and reject that. Then put back the first file and approval.

    ``first`` is the key that accepted it, if that isn't ``signer``. Returns the gate and the ID of
    the rejection.
    """
    gate = decided_gate(store, clock, first or signer)
    reject_a_change(store, clock, signer, gate)
    accepted, rejected = (approval["id"] for approval in rows(store.conn, "approvals"))
    (store.artifacts(gate) / "review.md").write_bytes(FILES["review.md"])
    tamper(store.conn, "gates", gate[0], approval_id=accepted)
    return gate, rejected


def delete_approval(conn: sqlite3.Connection, approval_id: int) -> None:
    with transaction(conn):
        deleted = conn.execute("DELETE FROM approvals WHERE id = ?", (approval_id,)).rowcount
    assert deleted == 1


def delete_audit(conn: sqlite3.Connection) -> None:
    with transaction(conn):
        conn.execute("DROP TRIGGER audit_no_delete")
        conn.execute("DELETE FROM audit")


def add_approval(conn: sqlite3.Connection, payload: bytes, kind: str = "gate_decision") -> None:
    """Add a row that nobody signed, after all others."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO approvals (kind, key_id, payload, signature, nonce, at) "
            "VALUES (?, 'k', CAST(? AS TEXT), 's', 'n', ?)",
            (kind, payload, NOW),
        )


# What can be done to the row of a later decision.
HIDE = {
    "kept": lambda conn, row_id: None,
    "deleted": delete_approval,
    "garbled": lambda conn, row_id: tamper(conn, "approvals", row_id, payload="garbled"),
    "another gate": lambda conn, row_id: tamper(
        conn, "approvals", row_id, payload=json.dumps({"gate_id": UNKNOWN_ID})
    ),
    "another kind": lambda conn, row_id: tamper(conn, "approvals", row_id, kind="label_change"),
}


@pytest.mark.usefixtures("each_way")
@pytest.mark.parametrize("hide", HIDE.values(), ids=HIDE)
def test_an_older_decision_that_is_put_back_reopens_the_task(conn, store, clock, signer, hide):
    gate, rejected = put_back_the_first(store, clock, signer)
    hide(conn, rejected)
    assert_tampered(store, clock, signer, gate)

    submit(store, clock, signer, signer.payload(gate, nonce="ab" * 16, ts=clock.now()))
    assert_holds(store, clock, signer, gate)


@pytest.mark.usefixtures("each_way")
def test_a_later_decision_is_found_without_the_audit_log(conn, store, clock, signer):
    gate, _ = put_back_the_first(store, clock, signer)
    delete_audit(conn)
    assert_tampered(store, clock, signer, gate)


def test_an_older_decision_by_another_key_stays_unverified(store, clock, signer):
    gate, _ = put_back_the_first(store, clock, signer, first=Signer())
    assert_unverified(store, clock, signer.public_key, gate)


@pytest.mark.usefixtures("each_way")
def test_a_decision_without_an_audit_row_holds(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    delete_audit(conn)
    assert_holds(store, clock, signer, gate)


@pytest.mark.usefixtures("each_way")
def test_a_later_decision_on_another_gate_changes_nothing(store, clock, signer):
    gate = decided_gate(store, clock, signer)
    other = decided_gate(store, clock, signer, nonce=OTHER_NONCE)
    assert_holds(store, clock, signer, gate)
    assert_holds(store, clock, signer, other)


@pytest.mark.usefixtures("each_way")
def test_a_later_approval_of_another_kind_changes_nothing(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    payload = signer.payload(gate, kind="label_change", nonce=OTHER_NONCE)
    add_approval(conn, payload, kind="label_change")
    assert_holds(store, clock, signer, gate)


# Texts that name no gate, made from the ID of the gate that is verified.
NO_GATE = {
    "empty": lambda gate_id: b"",
    "not JSON": lambda gate_id: b'{"gate_id":%d' % gate_id,
    "not UTF-8": lambda gate_id: b'{"gate_id":%d,"note":"\xff"}' % gate_id,
    "nested too deeply": lambda gate_id: b"[" * 200_000,
    "a list": lambda gate_id: b'["gate_id",%d]' % gate_id,
    "no gate_id": lambda gate_id: b'{"task_id":%d}' % gate_id,
    "a float": lambda gate_id: b'{"gate_id":%d.0}' % gate_id,
}
every_text_without_a_gate = pytest.mark.parametrize("text", NO_GATE.values(), ids=NO_GATE)


@pytest.mark.usefixtures("each_way")
@every_text_without_a_gate
def test_a_later_row_that_names_no_gate_changes_nothing(conn, store, clock, signer, text):
    gate = decided_gate(store, clock, signer)
    before = snapshot(conn, "gates", "tasks", "audit")  # not every payload can be read
    add_approval(conn, text(gate[0]))
    assert verify(store, clock, signer, gate) is True
    assert snapshot(conn, "gates", "tasks", "audit") == before


@pytest.mark.usefixtures("each_way")
@every_text_without_a_gate
def test_an_audit_row_that_names_no_gate_is_passed_over(conn, store, clock, signer, text):
    """The row of the rejection, which is before it, still counts as the gate's newest."""
    gate, rejected = put_back_the_first(store, clock, signer)
    delete_approval(conn, rejected)
    with transaction(conn):
        conn.execute(
            "INSERT INTO audit (seq, at, actor, action, meta, prev_hash, hash) "
            "VALUES (99, ?, 'user', 'gate_decided', CAST(? AS TEXT), 'p', 'h')",
            (NOW, text(gate[0])),
        )
    assert verify(store, clock, signer, gate) is False
    assert gate_row(conn, gate)["status"] == "tampered"


def test_a_decision_made_during_a_list_is_not_reopened(store, clock, signer):
    gate = decided_gate(store, clock, signer)

    class Meanwhile(FakeClock):
        """``verify_stored`` asks for the time after the list has read the newest decisions."""

        asked = False

        def now(self) -> int:
            if not self.asked:
                self.asked = True
                reject_a_change(store, clock, signer, gate)
            return super().now()

    meanwhile = Meanwhile(NOW)
    listed = list_gates(store, meanwhile, signer.public_key, {}, home=store.home)
    assert meanwhile.asked
    assert listed == {"gates": []}
    assert_holds(store, clock, signer, gate)


def test_the_work_of_a_list_does_not_grow_with_the_square_of_the_decisions(
    conn, store, clock, signer
):
    """Counted in steps of SQLite, which are the same on every machine."""
    decided, counts = 0, []
    for total in (50, 200):
        while decided < total:
            decided += 1
            decided_gate(store, clock, signer, nonce=f"{decided:032x}")
        steps = []
        conn.set_progress_handler(lambda steps=steps: steps.append(1), 10)
        try:
            listed = list_gates(store, clock, signer.public_key, {}, home=store.home)
        finally:
            conn.set_progress_handler(None, 0)
        assert listed == {"gates": []}
        counts.append(len(steps))
    few, many = counts
    assert 0 < many < 8 * few  # 4 times the decisions


def replace_with_a_link(artifacts: Path) -> None:
    (artifacts / "review.md").unlink()
    link_to_a_copy(artifacts / "review.md")


@pytest.mark.parametrize("decision", DECISIONS)
@pytest.mark.parametrize(
    "change",
    [
        lambda artifacts: (artifacts / "review.md").write_bytes(CHANGED),
        lambda artifacts: (artifacts / "review.md").unlink(),
        replace_with_a_link,
        lambda artifacts: shutil.rmtree(artifacts.parent),
    ],
    ids=["changed", "deleted", "symlink", "no task folder"],
)
def test_a_change_to_an_approved_file_reopens_the_task(store, clock, signer, change, decision):
    gate = decided_gate(store, clock, signer, decision=decision)
    change(store.artifacts(gate))
    assert_tampered(store, clock, signer, gate)


def test_an_edited_draft_is_compared_with_what_was_signed(store, clock, signer):
    gate = add_gate(store)
    draft = store.artifacts(gate) / "review.md"
    draft.write_bytes(CHANGED)
    signed = hashes(FILES | {"review.md": CHANGED})
    submit(store, clock, signer, signer.payload(gate, decision="edited", artifacts=signed))
    assert_holds(store, clock, signer, gate)

    draft.write_bytes(FILES["review.md"])  # as in the evidence
    assert_tampered(store, clock, signer, gate)


def test_a_new_edited_decision_covers_a_file_changed_later(store, clock, signer):
    gate = decided_gate(store, clock, signer)
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    assert_tampered(store, clock, signer, gate)

    signed = hashes(FILES | {"review.md": CHANGED})
    values = {"nonce": OTHER_NONCE, "ts": clock.now(), "decision": "edited", "artifacts": signed}
    submit(store, clock, signer, signer.payload(gate, **values))
    assert_holds(store, clock, signer, gate)


@pytest.mark.parametrize(
    "delete",
    [
        lambda artifacts: shutil.rmtree(artifacts.parent),
        lambda artifacts: (artifacts / "review.json").unlink(),
    ],
    ids=["the task folder", "one of two files"],
)
def test_the_decision_on_a_purged_task_holds_without_its_files(store, clock, signer, delete):
    gate = decided_gate(store, clock, signer)
    mark_purged(store, gate)
    delete(store.artifacts(gate))
    assert_holds(store, clock, signer, gate)


def test_a_file_that_a_purge_left_must_still_match(store, clock, signer):
    gate = decided_gate(store, clock, signer)
    mark_purged(store, gate)
    (store.artifacts(gate) / "review.json").unlink()
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    assert_tampered(store, clock, signer, gate, reopens=False)


@pytest.mark.parametrize("purged", [False, True])
@pytest.mark.parametrize("code", SHORTAGES, ids=errno.errorcode.get)
def test_a_shortage_is_not_tampering(
    conn, store, clock, signer, break_open, monkeypatch, code, purged
):
    gate = decided_gate(store, clock, signer)
    if purged:
        mark_purged(store, gate)
    before = snapshot(conn, *TABLES, "audit")
    break_open(code)

    with pytest.raises(OSError) as caught:
        verify(store, clock, signer, gate)

    assert caught.value.errno == code
    assert not conn.in_transaction
    assert snapshot(conn, *TABLES, "audit") == before
    monkeypatch.undo()
    assert_holds(store, clock, signer, gate)


def test_the_stored_files_are_read_inside_the_transaction(conn, store, clock, signer, monkeypatch):
    gate = decided_gate(store, clock, signer)
    in_transaction = []

    def match(*args, **kwargs):
        in_transaction.append(conn.in_transaction)
        return files_match(*args, **kwargs)

    monkeypatch.setattr(gates, "files_match", match)
    assert verify(store, clock, signer, gate) is True
    assert in_transaction == [True]


@pytest.mark.parametrize("purged", [False, True])
def test_tampering_that_cannot_be_audited_changes_nothing(conn, store, clock, signer, purged):
    gate = decided_gate(store, clock, signer)
    if purged:
        mark_purged(store, gate)
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    conn.execute(
        "CREATE TRIGGER broken AFTER INSERT ON audit BEGIN SELECT RAISE(ABORT, 'broken'); END"
    )
    before = snapshot(conn, *TABLES, "audit")
    with pytest.raises(sqlite3.IntegrityError, match="broken"):
        verify(store, clock, signer, gate)
    assert not conn.in_transaction
    assert snapshot(conn, *TABLES, "audit") == before


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("open", ErrorCode.INVALID_STATE),
        ("closed", ErrorCode.INVALID_STATE),
        (None, ErrorCode.NOT_FOUND),
    ],
    ids=["open", "closed", "unknown"],
)
def test_a_gate_without_a_decision_has_nothing_to_verify(conn, store, clock, signer, status, code):
    gate = add_gate(store, status) if status else (UNKNOWN_ID, UNKNOWN_ID)
    before = snapshot(conn, *TABLES, "audit")
    with pytest.raises(EvalwrightError) as caught:
        verify(store, clock, signer, gate)
    assert caught.value.code is code
    assert not conn.in_transaction
    assert snapshot(conn, *TABLES, "audit") == before


# Before a purge: decision_status, would_reopen and decision_mark


def delete_gate(store: HomeStore, gate: tuple[int, int]) -> None:
    with transaction(store.conn):
        store.conn.execute("DELETE FROM gates WHERE id = ?", (gate[0],))


# What happened to a decided gate, the status it then has, and whether that reopens the task.
CONDITIONS = {
    "intact": (lambda store, gate: None, "decided", False),
    "changed file": (
        lambda store, gate: (store.artifacts(gate) / "review.md").write_bytes(CHANGED),
        "tampered",
        True,
    ),
    "missing file": (
        lambda store, gate: (store.artifacts(gate) / "review.md").unlink(),
        "tampered",
        True,
    ),
    "no approval": (
        lambda store, gate: tamper(store.conn, "gates", gate[0], approval_id=None),
        "tampered",
        True,
    ),
    "another key": (
        lambda store, gate: tamper(store.conn, "approvals", 1, key_id="0" * 16),
        "unverified",
        False,
    ),
    "tampered before": (
        lambda store, gate: tamper(store.conn, "gates", gate[0], status="tampered"),
        "tampered",
        False,
    ),
    "gate gone": (delete_gate, "tampered", False),
}


@pytest.mark.parametrize(("change", "status", "reopens"), CONDITIONS.values(), ids=CONDITIONS)
def test_the_status_is_that_after_the_check_but_nothing_is_written(
    conn, store, clock, signer, tmp_path, change, status, reopens
):
    gate, other = decided_gate(store, clock, signer), add_gate(store)
    submit(store, clock, signer, signer.payload(other, nonce=OTHER_NONCE))
    change(store, gate)
    before = snapshot(conn, *TABLES, "audit")
    conn.execute("PRAGMA busy_timeout = 0")

    writer = db.connect(tmp_path / "evalwright.db")
    try:
        with transaction(writer):  # so whoever wants the write lock now fails
            for task_id, expected in ((gate[1], (status, reopens)), (other[1], ("decided", False))):
                args, home = (conn, signer.public_key, task_id), store.home
                found = decision_status(*args, home=home), would_reopen(*args, home=home)
                assert found == expected
                assert not conn.in_transaction
    finally:
        writer.close()

    assert snapshot(conn, *TABLES, "audit") == before
    verify_decided(store, clock, signer.public_key, home=store.home, task_id=gate[1])
    assert gate_status(conn, signer.public_key, gate[1]) == status
    assert (store.get_task(gate[1]).state is TaskState.WAITING_GATE) == reopens


@every_wrong_key
def test_with_a_wrong_key_the_status_is_unverified(conn, store, clock, signer, wrong):
    gate = decided_gate(store, clock, signer)
    (store.artifacts(gate) / "review.md").write_bytes(CHANGED)
    key = wrong(signer.public_key)
    assert decision_status(conn, key, gate[1], home=store.home) == "unverified"
    assert would_reopen(conn, key, gate[1], home=store.home) is False


@pytest.mark.parametrize("call", [decision_status, would_reopen])
@pytest.mark.parametrize("code", SHORTAGES, ids=errno.errorcode.get)
def test_a_shortage_gives_no_status(conn, store, clock, signer, break_open, call, code):
    gate = decided_gate(store, clock, signer)
    break_open(code)
    with pytest.raises(OSError) as caught:
        call(conn, signer.public_key, gate[1], home=store.home)
    assert caught.value.errno == code
    assert not conn.in_transaction


def mark(store: HomeStore, gate: tuple[int, int]) -> object:
    return decision_mark(store.conn, gate[1], home=store.home)


def test_the_check_does_not_change_the_mark(conn, store, clock, signer):
    gate, other = decided_gate(store, clock, signer), add_gate(store)
    for path in store.artifacts(gate).iterdir():
        os.utime(path, (0, path.stat().st_mtime))  # so that reading it changes its atime
    before = mark(store, gate)

    assert_holds(store, clock, signer, gate)
    submit(store, clock, signer, signer.payload(other, nonce=OTHER_NONCE))  # of another task
    (store.artifacts(gate) / "run.json").write_bytes(b"{}")  # no approval names it

    assert mark(store, gate) == before
    with transaction(conn):
        assert mark(store, gate) == before


def rewrite(path: Path) -> None:
    """Change the content, but neither the size nor the mtime."""
    before = path.stat()
    while path.stat().st_ctime_ns == before.st_ctime_ns:  # the file system's clock has steps
        path.write_bytes(CHANGED)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def link_the_folder(path: Path) -> None:
    moved = path.parents[1] / "moved"
    path.parent.rename(moved)
    path.parent.symlink_to(moved)


@pytest.mark.parametrize(
    "change",
    [
        rewrite,
        lambda path: path.write_bytes(CHANGED * 2),
        lambda path: os.utime(path, ns=(0, 0)),
        lambda path: path.unlink(),
        lambda path: shutil.rmtree(path.parent),
        link_the_folder,
    ],
    ids=["rewritten", "another size", "another mtime", "gone", "folder gone", "folder linked"],
)
def test_a_change_to_an_approved_file_changes_the_mark(store, clock, signer, change):
    gate = decided_gate(store, clock, signer)
    before = mark(store, gate)
    change(store.artifacts(gate) / "review.md")
    after = mark(store, gate)
    assert after != before
    assert mark(store, gate) == after


@pytest.mark.parametrize(
    "field", ["st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_atime_ns"]
)
def test_the_mark_has_every_time_but_the_atime(store, clock, signer, monkeypatch, field):
    gate = decided_gate(store, clock, signer)
    before = mark(store, gate)
    real = os.stat

    class Other:
        """The real result with one more in this field."""

        def __init__(self, found: os.stat_result) -> None:
            self.found = found

        def __getattr__(self, name: str) -> int:
            return getattr(self.found, name) + (name == field)

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", lambda *args, **kwargs: Other(real(*args, **kwargs)))
        after = mark(store, gate)
    assert (after == before) == (field == "st_atime_ns")


@pytest.mark.parametrize(
    ("table", "values"),
    [
        ("gates", {"status": "tampered"}),
        ("gates", {"kind": "another"}),
        ("gates", {"opened_at": 8}),
        ("gates", {"decided_at": 8}),
        ("gates", {"approval_id": None}),
        ("approvals", {"kind": "label_change"}),
        ("approvals", {"key_id": "0" * 16}),
        ("approvals", {"payload": "{}"}),
        ("approvals", {"signature": ""}),
        ("approvals", {"nonce": OTHER_NONCE}),
        ("approvals", {"decision": "rejected"}),
        ("approvals", {"note_sha256": None}),
        ("approvals", {"at": 8}),
    ],
    ids=lambda value: value if isinstance(value, str) else next(iter(value)),
)
def test_a_change_to_a_row_of_the_decision_changes_the_mark(
    conn, store, clock, signer, table, values
):
    gate = decided_gate(store, clock, signer)
    before = mark(store, gate)
    tamper(conn, table, gate[0] if table == "gates" else 1, **values)
    assert mark(store, gate) != before


def test_a_new_decision_or_a_missing_gate_changes_the_mark(store, clock, signer):
    gate = decided_gate(store, clock, signer)
    first, owner = mark(store, gate), Signer()
    submit(store, clock, owner, owner.payload(gate, nonce=OTHER_NONCE))
    second = mark(store, gate)
    delete_gate(store, gate)
    third = mark(store, gate)
    assert first != second != third != first


def test_the_mark_opens_folders_only_and_leaves_none_open(
    store, clock, signer, no_hang, monkeypatch
):
    gate = decided_gate(store, clock, signer)
    draft = store.artifacts(gate) / "review.md"
    draft.unlink()
    os.mkfifo(draft)  # opening it would block
    real_open, real_close, opened = os.open, os.close, []

    def open_folder(path, flags, *args, **kwargs):
        assert flags & os.O_DIRECTORY
        opened.append(real_open(path, flags, *args, **kwargs))
        return opened[-1]

    def close(fd):
        opened.remove(fd)
        real_close(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", open_folder)
        patch.setattr(os, "close", close)
        mark(store, gate)
        assert opened == []
        shutil.move(store.artifacts(gate), store.home / "moved")
        mark(store, gate)
        assert opened == []


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "[]",
        '{"artifacts":["review.md"]}',
        json.dumps({"artifacts": {"nul\0": "", "x" * 300: "", "\ud800": "", "": "", "..": ""}}),
    ],
    ids=["empty", "list", "list of files", "names of no file"],
)
def test_a_damaged_payload_has_a_mark_too(conn, store, clock, signer, payload):
    gate = decided_gate(store, clock, signer)
    tamper(conn, "approvals", 1, payload=payload)
    assert mark(store, gate) == mark(store, gate)


def test_a_column_that_is_not_utf_8_has_a_mark_too(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    before = mark(store, gate)
    with transaction(conn):
        conn.execute("UPDATE approvals SET payload = CAST(x'ff' AS TEXT), signature = payload")
        conn.execute("UPDATE gates SET kind = CAST(x'ff' AS TEXT)")
    assert mark(store, gate) == mark(store, gate) != before


def test_the_mark_looks_at_nothing_outside_the_artifacts(conn, store, clock, signer):
    gate = decided_gate(store, clock, signer)
    outside = store.artifacts(gate).parent / "spec.md"
    names = {"../spec.md": "", str(outside): ""}
    tamper(conn, "approvals", 1, payload=json.dumps({"artifacts": names}))
    before = mark(store, gate)
    outside.write_text("a file")
    assert mark(store, gate) == before


@pytest.mark.parametrize("function", ["open", "stat"])
@pytest.mark.parametrize("code", SHORTAGES, ids=errno.errorcode.get)
def test_a_shortage_gives_no_mark(store, clock, signer, monkeypatch, function, code):
    gate = decided_gate(store, clock, signer)

    def fail(*args, **kwargs):
        raise OSError(code, os.strerror(code))

    with monkeypatch.context() as patch:
        patch.setattr(os, function, fail)
        with pytest.raises(OSError) as caught:
            mark(store, gate)
    assert caught.value.errno == code
