"""Signed gate decisions: what an accepted one writes, and what each refusal leaves alone."""

import base64
import hashlib
import json
import os
import sqlite3
import unicodedata
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evalwright.core.clock import FakeClock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel, TaskState
from evalwright.daemon import gates
from evalwright.daemon.gates import decide, files_match, gate_artifacts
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
