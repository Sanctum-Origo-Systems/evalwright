"""``gate.list``, ``gate.decide`` and the gate checks of ``task.show`` on the daemon's socket.

SPEC.md#signed-actions and SPEC.md#task-lifecycle. ``test_gates.py`` has the cases of each check.
"""

import base64
import errno
import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

import pytest
from task_daemon import NOW, serve

from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel
from evalwright.daemon.gates import list_gates
from evalwright.daemon.identities import issue_tokens
from evalwright.security import signing
from evalwright.security.keystore_linux import LinuxFileKeyStore
from evalwright.security.tty import FakeTty
from evalwright.store.repo import transaction

FORBIDDEN_SCOPE = 1001
BAD_SIGNATURE = 1003
REPLAY = 1004
STALE_SIGNATURE = 1005
NOT_FOUND = 1006
INVALID_STATE = 1007
INVALID_PARAMS = -32602

MARKER = "marker-in-an-artifact"
FILES = {"review.json": b'{"comments": []}\n', "review.md": f"# {MARKER}\n".encode()}
CHANGED = FILES["review.md"].replace(b"#", b"*")  # one byte differs
RUNNER_FILES = {"run.json": b'{"n": 1}\n', "scores.json": b"[]\n"}
TABLES = ("approvals", "scores", "gates", "tasks")


def _hashes(files):
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def _key_store(home):
    """A new key in a home of its own, with a terminal that knows the passphrase."""
    home.mkdir()
    store = LinuxFileKeyStore(home, FakeTty(["fictitious passphrase"] * 1000))
    store.create()
    return store


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    """The owner's key. It is made once, because each use of the passphrase is slow."""
    return _key_store(tmp_path_factory.mktemp("owner") / "home")


@pytest.fixture
def daemon(short_tmp, keys):
    """A daemon with the owner's public key in its config, as ``evalwright init`` leaves it."""
    public_key = keys.public_key()
    key = {"key_id": _key_id(public_key), "public_key": public_key}
    (short_tmp / "config.yaml").write_text(json.dumps({"signing": key}))
    with serve(short_tmp) as running:
        yield running


def _key_id(public_key):
    return signing.key_id(base64.b64decode(public_key.removeprefix("ed25519:")))


def _write(daemon, sql, *values):
    with transaction(daemon.conn):
        cursor = daemon.conn.execute(sql, values)
        assert cursor.rowcount == 1
        return cursor.lastrowid


def _add_task(daemon, state, eval_run_id=None):
    """Add a task with one attempt that ended well. Returns the IDs of both, which differ."""
    task_id = daemon.store.insert_task(
        owner="user",
        class_="mr_review",
        template="mr",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PUBLIC,
        eval_run_id=eval_run_id,
    )
    _write(daemon, "UPDATE tasks SET state = ? WHERE id = ?", state, task_id)
    attempt_id = _write(
        daemon,
        "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
        "started_at, terminal_reason, evidence_dir) "
        "VALUES (?, ?, ?, 1, 'fake', 'fake', '1.0.0', 'ok', 7, 'ok', 'e')",
        task_id + 40,
        f"uid-{task_id}",
        task_id,
    )
    return task_id, attempt_id


def _add_gate(daemon):
    """Add a task that waits at an open gate. Returns the gate ID and the task ID.

    Like ``FILES``, the files that the runner makes are in the evidence and in ``artifacts/``.
    """
    task_id, attempt_id = _add_task(daemon, "waiting_gate")
    gate_id = _write(
        daemon,
        "INSERT INTO gates (id, task_id, attempt_id, status, opened_at) VALUES (?, ?, ?, ?, 7)",
        *(task_id + 10, task_id, attempt_id, "open"),
    )
    artifacts = _artifacts(daemon, task_id)
    artifacts.mkdir(parents=True)
    for name, data in (FILES | RUNNER_FILES).items():
        (artifacts / name).write_bytes(data)
        _write(
            daemon,
            "INSERT INTO evidence_files (attempt_id, path, sha256, bytes) VALUES (?, ?, ?, ?)",
            *(attempt_id, name, hashlib.sha256(data).hexdigest(), len(data)),
        )
    return gate_id, task_id


def _artifacts(daemon, task_id) -> Path:
    return daemon.task_dir(task_id) / "artifacts"


def _payload(daemon, keys, gate, **values):
    """The payload that accepts ``gate``, a gate ID and its task ID, now. Its nonce is new."""
    used = getattr(daemon, "nonces", 0) + 1
    daemon.nonces = used
    fields = {
        "v": 1,
        "kind": "gate_decision",
        "key_id": _key_id(keys.public_key()),
        "nonce": uuid.UUID(int=used).hex,
        "ts": daemon.clock.now(),
        "gate_id": gate[0],
        "task_id": gate[1],
        "decision": "accepted",
        "note_sha256": "e" * 64,
        "artifacts": _hashes(FILES),
    }
    return signing.canonical(fields | values)


def _signed(keys, payload):
    """The params of ``gate.decide``."""
    return {
        "payload": payload.decode("utf-8"),
        "sig": base64.b64encode(keys.sign(payload)).decode("ascii"),
    }


def _decide(daemon, keys, gate, **values):
    response = daemon.call("gate.decide", **_signed(keys, _payload(daemon, keys, gate, **values)))
    assert response["api"] == 1
    assert response["result"] == {"gate_id": gate[0], "task_id": gate[1], "state": "done"}


def _decided(daemon, keys, **values):
    gate = _add_gate(daemon)
    _decide(daemon, keys, gate, **values)
    return gate


def _list(daemon):
    response = daemon.call("gate.list")
    assert response["api"] == 1
    assert response["result"].keys() == {"gates"}
    return response["result"]["gates"]


def _show(daemon, gate):
    """The task's state, its ``finished_at`` and its gate status, as ``task.show`` has them."""
    response = daemon.call("task.show", task_id=gate[1])
    assert response["api"] == 1
    return tuple(response["result"][name] for name in ("state", "finished_at", "gate_status"))


def _entry(gate, status="open", artifacts=None):
    if artifacts is None:
        artifacts = _hashes(FILES)
    return {"gate_id": gate[0], "task_id": gate[1], "status": status, "artifacts": artifacts}


def _rows(daemon, *tables):
    return {name: daemon.conn.execute(f"SELECT * FROM {name}").fetchall() for name in tables}


def _stored(daemon, gate):
    """The gate's status, and the task's state and ``finished_at``, in the database."""
    return daemon.conn.execute(
        "SELECT gates.status, tasks.state, tasks.finished_at FROM gates "
        "JOIN tasks ON tasks.id = gates.task_id WHERE gates.id = ?",
        (gate[0],),
    ).fetchone()


def _events(daemon, action):
    return [row for row in daemon.audit() if row[3] == action]


def _tamper(daemon):
    """Change one byte of the only stored payload."""
    _write(
        daemon,
        "UPDATE approvals SET payload = replace(payload, '\"accepted\"', '\"bccepted\"') "
        "WHERE payload LIKE '%\"accepted\"%'",
    )


def _purge(daemon, gate):
    _write(daemon, "UPDATE tasks SET purged_at = ? WHERE id = ?", NOW, gate[1])


# gate.list


def test_no_gates(daemon):
    assert _list(daemon) == []


def test_an_open_gate_is_listed_with_its_class_outputs_until_it_is_decided(daemon, keys):
    first, second = _add_gate(daemon), _add_gate(daemon)
    before = _rows(daemon, *TABLES, "audit")

    response = daemon.call("gate.list")

    assert response["result"] == {"gates": [_entry(first), _entry(second)]}
    text = json.dumps(response)
    assert MARKER not in text
    assert str(daemon.config.home) not in text
    assert _rows(daemon, *TABLES, "audit") == before

    _decide(daemon, keys, first)
    assert _list(daemon) == [_entry(second)]


def test_a_closed_gate_is_not_listed(daemon):
    gate = _add_gate(daemon)
    assert daemon.call("task.cancel", task_id=gate[1])["result"]["state"] == "cancelled"
    assert _list(daemon) == []
    assert _show(daemon, gate) == ("cancelled", NOW, "closed")


def test_the_list_has_the_hashes_of_the_evidence_not_of_a_changed_draft(daemon):
    gate = _add_gate(daemon)
    (_artifacts(daemon, gate[1]) / "review.md").write_bytes(CHANGED)
    assert _list(daemon) == [_entry(gate)]


def test_the_list_takes_no_params(daemon):
    assert daemon.call("gate.list", task_id=1)["error"]["code"] == INVALID_PARAMS


# gate.decide


@pytest.mark.parametrize("decision", ["accepted", "edited", "rejected"])
def test_a_signed_decision_is_stored_as_sent_and_ends_the_task(daemon, keys, decision):
    gate = _add_gate(daemon)
    payload = _payload(daemon, keys, gate, decision=decision)

    response = daemon.call("gate.decide", **_signed(keys, payload))

    assert response["api"] == 1
    assert response["result"] == {"gate_id": gate[0], "task_id": gate[1], "state": "done"}
    assert _stored(daemon, gate) == ("decided", "done", NOW)
    [approval] = daemon.conn.execute(
        "SELECT id, CAST(payload AS BLOB), decision FROM approvals"
    ).fetchall()
    assert approval[1:] == (payload, decision)
    meta = {"gate_id": gate[0], "approval_id": approval[0], "decision": decision}
    assert daemon.audit() == [(NOW, gate[1], "user", "gate_decided", meta)]
    scores = daemon.conn.execute("SELECT task_id, name, value_text, source FROM scores").fetchall()
    assert scores == [(gate[1], "gate_decision", decision, "user")]
    assert _show(daemon, gate) == ("done", NOW, "decided")


def _refused(daemon, code, reason, **params):
    """Check that ``gate.decide`` is refused, adds one audit row and changes nothing else."""
    before, audit = _rows(daemon, *TABLES), daemon.audit()
    response = daemon.call("gate.decide", **params)
    assert response["api"] == 1
    assert "result" not in response
    assert response["error"]["code"] == code
    assert _rows(daemon, *TABLES) == before
    meta = {"reason": reason, "method": "gate.decide"}
    assert daemon.audit() == [*audit, (daemon.clock.now(), None, "user", "refused", meta)]


def test_a_signature_by_another_key_is_refused(daemon, keys, short_tmp):
    payload = _payload(daemon, keys, _add_gate(daemon))
    other = _key_store(short_tmp / "other")
    _refused(daemon, BAD_SIGNATURE, "bad_signature", **_signed(other, payload))


@pytest.mark.parametrize("sig", ["", "AAAA", "not base64", "\u00e9", "\ud800"], ids=ascii)
def test_what_is_no_signature_is_refused_as_a_bad_one(daemon, keys, sig):
    payload = _payload(daemon, keys, _add_gate(daemon)).decode("utf-8")
    _refused(daemon, BAD_SIGNATURE, "bad_signature", payload=payload, sig=sig)


def test_the_payload_is_verified_as_sent(daemon, keys):
    """The same fields in other bytes, or a text that has no UTF-8 bytes, weren't signed."""
    params = _signed(keys, _payload(daemon, keys, _add_gate(daemon)))
    for payload in (json.dumps(json.loads(params["payload"])), params["payload"] + "\ud800"):
        _refused(daemon, BAD_SIGNATURE, "bad_signature", **(params | {"payload": payload}))
    assert "result" in daemon.call("gate.decide", **params)


@pytest.mark.parametrize("offset", [-301, 301])
def test_a_payload_301_seconds_off_is_stale(daemon, keys, offset):
    params = _signed(keys, _payload(daemon, keys, _add_gate(daemon), ts=NOW + offset))
    _refused(daemon, STALE_SIGNATURE, "stale_signature", **params)


def test_a_reused_nonce_is_a_replay(daemon, keys):
    nonce = "ab" * 16
    _decided(daemon, keys, nonce=nonce)
    params = _signed(keys, _payload(daemon, keys, _add_gate(daemon), nonce=nonce))
    _refused(daemon, REPLAY, "replay", **params)


def test_a_decided_gate_is_an_invalid_state(daemon, keys):
    params = _signed(keys, _payload(daemon, keys, _decided(daemon, keys)))
    _refused(daemon, INVALID_STATE, "invalid_state", **params)


def test_an_unknown_gate_is_not_found(daemon, keys):
    _, task_id = _add_gate(daemon)
    params = _signed(keys, _payload(daemon, keys, (99, task_id)))
    _refused(daemon, NOT_FOUND, "not_found", **params)


def test_a_file_that_changes_after_the_list_is_refused(daemon, keys):
    gate = _add_gate(daemon)
    [listed] = _list(daemon)
    payload = _payload(daemon, keys, gate, artifacts=listed["artifacts"])
    (_artifacts(daemon, gate[1]) / "review.md").write_bytes(CHANGED)
    _refused(daemon, INVALID_STATE, "invalid_state", **_signed(keys, payload))
    assert _list(daemon) == [listed]


def test_without_a_signature_it_is_forbidden(daemon, keys):
    payload = _payload(daemon, keys, _add_gate(daemon)).decode("utf-8")
    for params in ({}, {"payload": payload}, {"payload": payload, "sig": None}):
        _refused(daemon, FORBIDDEN_SCOPE, "forbidden_scope", **params)


@pytest.mark.parametrize(
    "change", [{"payload": None}, {"payload": {}}, {"sig": 1}, {"gate_id": 11}], ids=repr
)
def test_unusable_params_are_invalid(daemon, keys, change):
    params = _signed(keys, _payload(daemon, keys, _add_gate(daemon))) | change
    before = _rows(daemon, *TABLES, "audit")
    assert daemon.call("gate.decide", **params)["error"]["code"] == INVALID_PARAMS
    assert _rows(daemon, *TABLES, "audit") == before


@pytest.mark.parametrize("which", [0, 1], ids=["runner", "bridge"])
@pytest.mark.parametrize("method", ["gate.decide", "gate.list"])
def test_a_worker_token_is_refused_whatever_is_signed(daemon, keys, method, which):
    _decided(daemon, keys)
    _tamper(daemon)  # which a refused list must not find
    gate = _add_gate(daemon)
    attempt_id = gate[1] + 40
    token = issue_tokens(daemon.store, gate[1], attempt_id, daemon.clock)[which]
    params = _signed(keys, _payload(daemon, keys, gate)) if method == "gate.decide" else {}
    before, audit = _rows(daemon, *TABLES), daemon.audit()

    response = daemon.call(method, token, **params)

    assert response["error"]["code"] == FORBIDDEN_SCOPE
    assert _rows(daemon, *TABLES) == before
    meta = {"reason": "forbidden_scope", "method": method}
    assert daemon.audit() == [*audit, (NOW, None, f"worker:{attempt_id}", "refused", meta)]


# Stored decisions that fail


def _listed(daemon, gate):
    """The status that ``gate.list`` has for the gate, or None."""
    return {entry["gate_id"]: entry["status"] for entry in _list(daemon)}.get(gate[0])


def test_the_list_finds_a_changed_payload_once(daemon, keys):
    kept, gate = _decided(daemon, keys, decision="rejected"), _decided(daemon, keys)
    _tamper(daemon)
    daemon.clock.advance(1000)

    assert _list(daemon) == [_entry(gate, "tampered")]

    assert _stored(daemon, gate) == ("tampered", "waiting_gate", None)
    assert _stored(daemon, kept) == ("decided", "done", NOW)
    [event] = _events(daemon, "gate_tampered")
    assert event[:3] == (NOW + 1000, gate[1], "core")
    before = _rows(daemon, *TABLES, "audit")
    assert _list(daemon) == [_entry(gate, "tampered")]
    assert _rows(daemon, *TABLES, "audit") == before


def test_the_show_that_finds_a_changed_payload_already_reports_it(daemon, keys):
    gate = _decided(daemon, keys)
    _tamper(daemon)

    assert _show(daemon, gate) == ("waiting_gate", None, "tampered")

    assert _stored(daemon, gate) == ("tampered", "waiting_gate", None)
    assert len(_events(daemon, "gate_tampered")) == 1
    before = _rows(daemon, *TABLES, "audit")
    assert _show(daemon, gate) == ("waiting_gate", None, "tampered")
    assert _rows(daemon, *TABLES, "audit") == before


def test_show_verifies_only_the_task_it_is_asked_for(daemon, keys):
    gate, other = _decided(daemon, keys, decision="rejected"), _decided(daemon, keys)
    _tamper(daemon)
    assert _show(daemon, gate) == ("done", NOW, "decided")
    assert _stored(daemon, other) == ("decided", "done", NOW)
    assert _events(daemon, "gate_tampered") == []


def test_a_new_decision_ends_the_tampering(daemon, keys):
    gate = _decided(daemon, keys)
    _tamper(daemon)
    assert _listed(daemon, gate) == "tampered"
    daemon.clock.advance(60)

    _decide(daemon, keys, gate)

    before = _rows(daemon, *TABLES, "audit")
    assert _stored(daemon, gate) == ("decided", "done", NOW + 60)
    assert _list(daemon) == []
    assert _show(daemon, gate) == ("done", NOW + 60, "decided")
    assert _rows(daemon, *TABLES, "audit") == before


@pytest.mark.parametrize("first", ["gate.list", "task.show"])
def test_a_tampered_decision_on_a_purged_task_leaves_it_done(daemon, keys, first):
    gate = _decided(daemon, keys)
    _tamper(daemon)
    _purge(daemon, gate)

    for method in (first, "gate.list", "task.show"):
        if method == "gate.list":
            assert _listed(daemon, gate) == "tampered"
        else:
            assert _show(daemon, gate) == ("done", NOW, "tampered")
        assert _stored(daemon, gate) == ("tampered", "done", NOW)
        assert len(_events(daemon, "gate_tampered")) == 1

    params = _signed(keys, _payload(daemon, keys, gate))
    _refused(daemon, INVALID_STATE, "invalid_state", **params)


@pytest.mark.parametrize("method", ["gate.list", "task.show"])
@pytest.mark.parametrize(
    "change",
    [lambda path: path.write_bytes(CHANGED), Path.unlink],
    ids=["one byte changed", "deleted"],
)
def test_a_change_to_an_approved_file_reopens_the_task(daemon, keys, change, method):
    gate = _decided(daemon, keys)
    assert _list(daemon) == []
    change(_artifacts(daemon, gate[1]) / "review.md")

    if method == "gate.list":
        assert _list(daemon) == [_entry(gate, "tampered")]
    else:
        assert _show(daemon, gate) == ("waiting_gate", None, "tampered")

    assert _stored(daemon, gate) == ("tampered", "waiting_gate", None)
    assert len(_events(daemon, "gate_tampered")) == 1


def test_a_purged_task_without_its_folder_is_not_tampered(daemon, keys):
    gate = _decided(daemon, keys)
    _purge(daemon, gate)
    shutil.rmtree(daemon.task_dir(gate[1]))
    before = _rows(daemon, *TABLES, "audit")
    assert _list(daemon) == []
    assert _show(daemon, gate) == ("done", NOW, "decided")
    assert _rows(daemon, *TABLES, "audit") == before


# Done without a decision


@pytest.mark.parametrize("edit", ["open", "closed", "deleted"])
def test_a_done_task_without_a_decided_gate_is_tampered(daemon, keys, edit):
    other, gate = _add_gate(daemon), _decided(daemon, keys)
    if edit == "deleted":
        _write(daemon, "DELETE FROM gates WHERE id = ?", gate[0])
    else:
        _write(daemon, "UPDATE gates SET status = ? WHERE id = ?", edit, gate[0])
    before = _rows(daemon, *TABLES, "audit")

    shown = _show(daemon, gate)
    listed = _list(daemon)

    assert shown == ("done", NOW, "tampered")
    gate_id = None if edit == "deleted" else gate[0]
    assert listed == [_entry(other), _entry((gate_id, gate[1]), "tampered", {})]
    assert _rows(daemon, *TABLES, "audit") == before

    code, reason = INVALID_STATE, "invalid_state"
    if edit == "deleted":
        code, reason = NOT_FOUND, "not_found"
    _refused(daemon, code, reason, **_signed(keys, _payload(daemon, keys, gate)))


def test_a_done_fixture_task_is_not_tampered(daemon):
    eval_run_id = _write(
        daemon,
        "INSERT INTO eval_runs (mode, suite, k, endpoint, harness_version, started_at) "
        "VALUES ('replay', 'mvp-v1', 1, 'fake', '1.0.0', 7)",
    )
    fixture, _ = _add_task(daemon, "done", eval_run_id)
    real, _ = _add_task(daemon, "done")
    assert _list(daemon) == [_entry((None, real), "tampered", {})]
    assert _show(daemon, (None, fixture)) == ("done", None, None)
    assert _show(daemon, (None, real)) == ("done", None, "tampered")


# What a verification can run into


@pytest.mark.parametrize("method", ["gate.list", "task.show"])
def test_a_shortage_of_file_handles_ends_the_call_and_is_not_tampering(
    daemon, keys, monkeypatch, capsys, method
):
    gate = _decided(daemon, keys)
    before = _rows(daemon, *TABLES, "audit")
    real_open = os.open

    def fail(path, *args, **kwargs):
        if Path(os.fsdecode(path)).name == "review.md":
            raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        return real_open(path, *args, **kwargs)

    params = {"task_id": gate[1]} if method == "task.show" else {}
    with monkeypatch.context() as patch:
        patch.setattr(os, "open", fail)
        with pytest.raises(AssertionError, match="closed without an answer"):
            daemon.call(method, **params)

    assert f"{method} failed: OSError" in capsys.readouterr().err
    assert _rows(daemon, *TABLES, "audit") == before
    assert "result" in daemon.call(method, **params)
    (_artifacts(daemon, gate[1]) / "review.md").write_bytes(CHANGED)
    assert "result" in daemon.call(method, **params)
    assert _stored(daemon, gate) == ("tampered", "waiting_gate", None)


@pytest.mark.parametrize("edit", ["closed", "deleted"])
def test_a_gate_that_changes_before_its_turn_does_not_fail_the_list(daemon, keys, edit):
    """Another call may find a gate tampered, and its task may be cancelled, during a list."""
    waiting, gate = _add_gate(daemon), _decided(daemon, keys)

    class Meanwhile(FakeClock):
        """``verify_stored`` asks for the time before it reads the gate."""

        def now(self):
            with transaction(daemon.conn):
                if edit == "closed":
                    daemon.conn.execute("UPDATE gates SET status = 'closed' WHERE id = ?", gate[:1])
                    daemon.conn.execute(
                        "UPDATE tasks SET state = 'cancelled' WHERE id = ?", gate[1:]
                    )
                else:
                    daemon.conn.execute("DELETE FROM gates WHERE id = ?", gate[:1])
                    daemon.conn.execute("UPDATE tasks SET state = 'failed' WHERE id = ?", gate[1:])
            return super().now()

    home = daemon.config.home
    listed = list_gates(daemon.store, Meanwhile(NOW), keys.public_key(), {}, home=home)
    assert listed == {"gates": [_entry(waiting)]}
