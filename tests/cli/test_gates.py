"""``evalwright gates``, ``approve`` and ``reject`` (FR-14), mostly on a real daemon.

The key is a real one in the Linux store, and the user at the terminal is fake. Every home is
``short_tmp``. A fake daemon stands in where the answer must be one that the real one doesn't give.
"""

import base64
import errno
import hashlib
import io
import json
import os
import shutil

import pytest
from fake_daemon import fake_daemon, saying
from task_daemon import NOW, serve

from evalwright.cli import client as client_module
from evalwright.cli import gates as gates_module
from evalwright.cli.main import main
from evalwright.core.clock import FakeClock
from evalwright.core.types import TaskLabel
from evalwright.security import signing
from evalwright.security.keystore_linux import KEY_FILE, LinuxFileKeyStore
from evalwright.security.tty import FakeTty, RealTty
from evalwright.store.repo import transaction

PASSPHRASE = "fictitious passphrase"
MARKER = "marker-in-an-artifact"
FILES = {"review.json": b'{"comments": []}\n', "review.md": f"# {MARKER}\n".encode()}
CHANGED = FILES["review.md"].replace(b"#", b"*")  # one byte differs
RUNNER_FILES = {"run.json": b'{"n": 1}\n', "scores.json": b"[]\n"}
NOTE_WORD = "zebra-note"  # nothing else that is sent or printed has it
NOTE = f"{NOTE_WORD} \u00e9\n{NOTE_WORD}"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

DECISIONS = {"accepted": ["approve"], "edited": ["approve", "--edited"], "rejected": ["reject"]}
every_decision = pytest.mark.parametrize("command", DECISIONS.values(), ids=DECISIONS)
approve_and_reject = pytest.mark.parametrize("command", [["approve"], ["reject"]], ids=" ".join)


class User(FakeTty):
    """A user who knows the passphrase. ``on_prompt`` is called each time it is asked for."""

    def __init__(self, on_prompt=lambda: None, passphrase=PASSPHRASE):
        super().__init__([passphrase] * 9)
        self.prompts = 0
        self._on_prompt = on_prompt

    def read_secret(self, prompt):
        self.prompts += 1
        self._on_prompt()
        return super().read_secret(prompt)


def _make_key(home):
    home.mkdir()
    return LinuxFileKeyStore(home, FakeTty([PASSPHRASE] * 2)).create()


@pytest.fixture(scope="module")
def owner(tmp_path_factory):
    """A home with the owner's key, and the public key. Made once, because that is slow."""
    home = tmp_path_factory.mktemp("owner") / "home"
    return home, _make_key(home)


@pytest.fixture
def daemon(short_tmp, owner):
    """A daemon on a home with the owner's key in it, as ``evalwright init`` leaves it."""
    owner_home, public_key = owner
    key = {"key_id": _key_id(public_key), "public_key": public_key}
    (short_tmp / "config.yaml").write_text(json.dumps({"signing": key}))
    _use_key(short_tmp, owner_home)
    with serve(short_tmp) as running:
        yield running


def _use_key(home, source):
    (home / KEY_FILE).parent.mkdir(exist_ok=True)
    shutil.copy(source / KEY_FILE, home / KEY_FILE)


def _key_id(public_key):
    return signing.key_id(base64.b64decode(public_key.removeprefix("ed25519:")))


@pytest.fixture
def requests(monkeypatch):
    """Every request that the commands send, as the bytes on the socket."""
    sent = []
    exchange = client_module._exchange

    def recording(path, request, timeout):
        sent.append(request)
        return exchange(path, request, timeout)

    monkeypatch.setattr(client_module, "_exchange", recording)
    return sent


def _methods(requests):
    return [json.loads(request)["method"] for request in requests]


@pytest.fixture
def run(capsys, short_tmp):
    """Run a command on ``short_tmp``. Returns its exit code, its output and its error output."""

    def run_main(*argv, tty=None, now=NOW, **kwargs):
        argv = [str(arg) for arg in argv]
        tty = User() if tty is None else tty
        kwargs = {"platform": "linux", "clock": FakeClock(now)} | kwargs
        try:
            code = main(["--home", str(short_tmp), *argv], tty=tty, **kwargs)
        except SystemExit as exit_:  # how argparse ends a usage error
            code = exit_.code
        return code, *capsys.readouterr()

    return run_main


def _write(daemon, sql, *values):
    with transaction(daemon.conn):
        cursor = daemon.conn.execute(sql, values)
        assert cursor.rowcount == 1
        return cursor.lastrowid


def _add_task(daemon, state):
    """Add a task with one attempt that ended well. Returns the IDs of both, which differ."""
    task_id = daemon.store.insert_task(
        owner="user",
        class_="mr_review",
        template="mr",
        spec_path="spec.md",
        spec_sha256="a" * 64,
        label=TaskLabel.PUBLIC,
    )
    _write(daemon, "UPDATE tasks SET state = ? WHERE id = ?", state, task_id)
    attempt_id = _write(
        daemon,
        "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
        "started_at, terminal_reason, evidence_dir) "
        "VALUES (?, ?, ?, 1, 'fake', 'fake', '1.0.0', 'ok', 7, 'ok', 'e')",
        *(task_id + 40, f"uid-{task_id}", task_id),
    )
    return task_id, attempt_id


def _add_gate(daemon, files=FILES):
    """Add a task that waits at an open gate, and return its ID. The gate's ID is 10 higher."""
    task_id, attempt_id = _add_task(daemon, "waiting_gate")
    _write(
        daemon,
        "INSERT INTO gates (id, task_id, attempt_id, status, opened_at) VALUES (?, ?, ?, ?, 7)",
        *(task_id + 10, task_id, attempt_id, "open"),
    )
    artifacts = _artifacts(daemon, task_id)
    artifacts.mkdir(parents=True)
    for name, data in (files | RUNNER_FILES).items():
        (artifacts / name).write_bytes(data)
        _write(
            daemon,
            "INSERT INTO evidence_files (attempt_id, path, sha256, bytes) VALUES (?, ?, ?, ?)",
            *(attempt_id, name, hashlib.sha256(data).hexdigest(), len(data)),
        )
    return task_id


def _artifacts(daemon, task_id):
    return daemon.task_dir(task_id) / "artifacts"


def _hashes(files):
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def _file_lines(files=FILES, changed=()):
    """What the commands print of ``files`` before they sign."""
    return "".join(
        f"{sha256}  {name}{'  (changed)' if name in changed else ''}\n"
        for name, sha256 in _hashes(files).items()
    )


def _stored(daemon, task_id):
    """The status of the task's gate and the state of the task."""
    return daemon.conn.execute(
        "SELECT gates.status, tasks.state FROM gates JOIN tasks ON tasks.id = gates.task_id "
        "WHERE tasks.id = ?",
        (task_id,),
    ).fetchone()


def _approvals(daemon):
    """The decision, the signed payload and the signature of each approval."""
    return daemon.conn.execute(
        "SELECT decision, payload, signature FROM approvals ORDER BY id"
    ).fetchall()


def _payloads(daemon):
    return [json.loads(payload) for _, payload, _ in _approvals(daemon)]


def _tamper(daemon):
    """Change one byte of the only stored payload."""
    _write(daemon, "UPDATE approvals SET payload = replace(payload, 'accepted', 'bccepted')")


def _assert_one_line(out, err):
    assert out == ""
    assert err.startswith("evalwright: ")
    assert err.endswith("\n")
    assert len(err.splitlines()) == 1
    assert "Traceback" not in err
    assert "Errno" not in err


def _assert_refused_after_the_files(out, err):
    """The lines about the unchanged files, then one line that says why."""
    assert err.startswith(_file_lines())
    _assert_one_line(out, err.removeprefix(_file_lines()))


# A decision


@pytest.mark.parametrize("decision", DECISIONS)
def test_a_decision_is_stored_and_ends_the_task(daemon, run, decision):
    other, task_id = _add_gate(daemon), _add_gate(daemon)
    command, *flags = DECISIONS[decision]

    code, out, err = run(command, task_id, *flags)

    assert (code, err) == (0, _file_lines())
    assert out == f"task {task_id} done, decision {decision}\n"
    assert _stored(daemon, task_id) == ("decided", "done")
    assert _stored(daemon, other) == ("open", "waiting_gate")
    assert [row[0] for row in _approvals(daemon)] == [decision]


def test_the_payload_is_canonical_signed_and_has_its_own_nonce(daemon, owner, run):
    first, second = _add_gate(daemon), _add_gate(daemon)
    assert run("approve", first, now=NOW + 5)[0] == 0
    assert run("reject", second, now=NOW - 5)[0] == 0

    nonces = []
    expected = [(first, "accepted", NOW + 5), (second, "rejected", NOW - 5)]
    for (task_id, decision, ts), row in zip(expected, _approvals(daemon), strict=True):
        _, text, signature = row
        payload = json.loads(text)
        assert text.encode("utf-8") == signing.canonical(payload)
        assert signing.verify(owner[1], text.encode("utf-8"), base64.b64decode(signature))
        nonce = payload.pop("nonce")
        assert len(nonce) == 32
        assert set(nonce) <= set("0123456789abcdef")
        nonces.append(nonce)
        assert payload == {
            "v": 1,
            "kind": "gate_decision",
            "key_id": _key_id(owner[1]),
            "ts": ts,
            "gate_id": task_id + 10,
            "task_id": task_id,
            "decision": decision,
            "note_sha256": EMPTY_SHA256,
            "artifacts": _hashes(FILES),
        }
    assert nonces[0] != nonces[1]


def test_json_is_the_result_of_the_call(daemon, run):
    task_id = _add_gate(daemon)
    code, out, err = run("gates", "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == daemon.call("gate.list")["result"]

    code, out, err = run("approve", task_id, "--json")
    assert (code, err) == (0, _file_lines())
    assert json.loads(out) == {"gate_id": task_id + 10, "task_id": task_id, "state": "done"}


def test_on_macos_the_key_is_the_one_in_the_keychain(daemon, owner, run, monkeypatch):
    task_id = _add_gate(daemon)
    made = []

    def keychain(key_id, tty):
        made.append((key_id, tty))
        return LinuxFileKeyStore(owner[0], tty)

    monkeypatch.setattr(gates_module, "MacKeychainKeyStore", keychain)
    user = User()
    assert run("approve", task_id, tty=user, platform="darwin")[0] == 0
    assert made == [(_key_id(owner[1]), user)]


# The files


@every_decision
def test_the_files_are_printed_before_the_key_store_asks(daemon, run, capsys, command):
    hostile = "a\nb\x1b[2J.md"
    files = {hostile: MARKER.encode()} | FILES
    task_id = _add_gate(daemon, files)
    seen = []

    code, out, err = run(*command, task_id, tty=User(lambda: seen.append(capsys.readouterr())))

    assert code == 0
    [(out_before, err_before)] = seen
    assert out_before == ""
    assert err_before == _file_lines({r"a\nb\x1b[2J.md": MARKER.encode()} | FILES)
    assert err == ""
    assert MARKER not in out
    [payload] = _payloads(daemon)
    assert payload["artifacts"] == _hashes(files)


def test_a_changed_file_needs_edited(daemon, run, requests):
    task_id = _add_gate(daemon)
    (_artifacts(daemon, task_id) / "review.md").write_bytes(CHANGED)
    user = User()

    code, out, err = run("approve", task_id, tty=user)

    assert code == 7
    _assert_one_line(out, err)
    assert "review.md" in err
    assert "review.json" not in err
    assert "--edited" in err
    assert user.prompts == 0
    assert "gate.decide" not in _methods(requests)
    assert _stored(daemon, task_id) == ("open", "waiting_gate")

    files = FILES | {"review.md": CHANGED}
    code, _, err = run("approve", task_id, "--edited")
    assert (code, err) == (0, _file_lines(files, changed=["review.md"]))
    [payload] = _payloads(daemon)
    assert payload["artifacts"] == _hashes(files)
    assert _stored(daemon, task_id) == ("decided", "done")


def test_a_changed_draft_can_be_rejected(daemon, run):
    task_id = _add_gate(daemon)
    (_artifacts(daemon, task_id) / "review.md").write_bytes(CHANGED)
    files = FILES | {"review.md": CHANGED}
    code, _, err = run("reject", task_id)
    assert (code, err) == (0, _file_lines(files, changed=["review.md"]))
    assert _payloads(daemon)[0]["artifacts"] == _hashes(files)


@every_decision
def test_a_file_that_changes_while_it_is_signed_is_refused(daemon, run, command):
    task_id = _add_gate(daemon)
    path = _artifacts(daemon, task_id) / "review.md"

    code, out, err = run(*command, task_id, tty=User(lambda: path.write_bytes(CHANGED)))

    assert code == 7
    _assert_refused_after_the_files(out, err)
    assert f"task {task_id}: " in err
    assert _approvals(daemon) == []
    assert _stored(daemon, task_id) == ("open", "waiting_gate")


def _link(path):
    path.rename(path.with_name("moved"))
    path.symlink_to("moved")


def _folder(path):
    path.unlink()
    path.mkdir()


def _link_the_folder(path):
    path.parent.rename(path.parent.with_name("moved"))
    path.parent.symlink_to("moved")


@every_decision
@pytest.mark.parametrize(
    ("change", "said"),
    [
        (os.unlink, "missing: review.md"),
        (_link, "review.md can't be read"),
        (_folder, "review.md can't be read"),
        (_link_the_folder, "artifacts can't be read"),
        (lambda path: shutil.rmtree(path.parent), "missing: review.json, review.md"),
    ],
    ids=["missing", "symlink", "folder", "symlinked-folder", "no-folder"],
)
def test_a_missing_or_unsafe_file_is_exit_7(daemon, run, requests, command, change, said):
    task_id = _add_gate(daemon)
    change(_artifacts(daemon, task_id) / "review.md")
    user = User()

    code, out, err = run(*command, task_id, tty=user)

    assert code == 7
    _assert_one_line(out, err)
    assert said in err
    assert str(_artifacts(daemon, task_id)) in err
    assert user.prompts == 0
    assert "gate.decide" not in _methods(requests)
    assert _stored(daemon, task_id) == ("open", "waiting_gate")


@pytest.mark.parametrize("edit", ["path", "none"])
def test_evidence_that_names_no_usable_file_is_exit_7(daemon, run, edit):
    task_id = _add_gate(daemon)
    if edit == "path":
        _write(daemon, "UPDATE evidence_files SET path = '../a' WHERE path = 'review.md'")
    else:
        with transaction(daemon.conn):
            daemon.conn.execute("DELETE FROM evidence_files WHERE path LIKE 'review%'")
    user = User()
    code, out, err = run("reject", task_id, tty=user)
    assert code == 7
    _assert_one_line(out, err)
    assert user.prompts == 0


# The note


@approve_and_reject
@pytest.mark.parametrize(
    ("note", "stored"),
    [(NOTE, NOTE.encode()), ("", b""), (f"{NOTE_WORD}\udcff", NOTE_WORD.encode() + b"\xff")],
    ids=["text", "empty", "not-utf-8"],
)
def test_a_note_stays_in_its_file(daemon, run, requests, command, note, stored):
    task_id = _add_gate(daemon)

    code, out, err = run(*command, task_id, "--note", note)

    assert (code, err) == (0, _file_lines())
    assert (_artifacts(daemon, task_id) / "gate_note.txt").read_bytes() == stored
    [payload] = _payloads(daemon)
    assert payload["note_sha256"] == hashlib.sha256(stored).hexdigest()
    assert _methods(requests) == ["gate.list", "task.show", "gate.decide"]
    assert NOTE_WORD.encode() not in b"".join(requests)
    assert NOTE_WORD not in out + err


def test_without_a_note_no_file_is_written(daemon, run):
    task_id = _add_gate(daemon)
    assert run("approve", task_id)[0] == 0
    assert not (_artifacts(daemon, task_id) / "gate_note.txt").exists()


def test_a_planted_link_is_replaced_by_the_note(daemon, run, short_tmp):
    task_id = _add_gate(daemon)
    target = short_tmp / "target"
    target.write_text("kept")
    path = _artifacts(daemon, task_id) / "gate_note.txt"
    path.symlink_to(target)

    assert run("approve", task_id, "--note", NOTE)[0] == 0

    assert target.read_text() == "kept"
    assert not path.is_symlink()
    assert path.read_text() == NOTE


def test_a_note_that_cannot_be_written_stops_the_decision(daemon, run, requests):
    task_id = _add_gate(daemon)
    path = _artifacts(daemon, task_id) / "gate_note.txt"
    path.mkdir()

    code, out, err = run("approve", task_id, "--note", NOTE)

    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert str(path) in err
    assert "nothing was decided" in err
    assert NOTE_WORD not in err
    assert "gate.decide" not in _methods(requests)
    assert _stored(daemon, task_id) == ("open", "waiting_gate")


@approve_and_reject
@pytest.mark.parametrize(
    "rest",
    [["1", "--note", "secret", "words"], ["--note", "secret", "words", "1"]],
    ids=["after", "before"],
)
def test_a_note_without_quotes_is_not_repeated(run, requests, command, rest):
    code, out, err = run(*command, *rest)
    assert (code, out) == (2, "")
    assert len(err.splitlines()) == 1
    assert "secret" not in err
    assert "words" not in err
    assert f"evalwright {command[0]} --help" in err
    assert requests == []


# Refusals


def test_reject_has_no_edited(daemon, run, requests):
    task_id = _add_gate(daemon)
    code, out, err = run("reject", task_id, "--edited")
    assert (code, out) == (2, "")
    assert len(err.splitlines()) == 1
    assert requests == []
    assert _approvals(daemon) == []


class _Stdin(io.StringIO):
    def __init__(self, tty):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


@every_decision
@pytest.mark.parametrize("missing", ["stdin", "dev-tty"])
def test_without_a_terminal_it_is_exit_5(
    daemon, run, requests, monkeypatch, short_tmp, command, missing
):
    task_id = _add_gate(daemon)
    monkeypatch.setattr("sys.stdin", _Stdin(tty=missing != "stdin"))
    path = short_tmp / "tty"
    if missing == "stdin":
        path.touch()

    code, out, err = run(*command, task_id, tty=RealTty(str(path)))

    assert code == 5
    _assert_one_line(out, err)
    assert requests == []
    assert _approvals(daemon) == []
    assert _stored(daemon, task_id) == ("open", "waiting_gate")


@approve_and_reject
@pytest.mark.parametrize("why", ["another key", "too old", "too new", "reused nonce"])
def test_a_refused_signature_is_exit_4(daemon, run, short_tmp, command, why):
    decided, task_id = _add_gate(daemon), _add_gate(daemon)

    def rand(size):
        return b"\xab" * size

    assert run("approve", decided, rand=rand)[0] == 0
    before = _approvals(daemon)
    options = {}
    if why == "another key":
        _make_key(short_tmp / "other")
        _use_key(short_tmp, short_tmp / "other")
    elif why == "reused nonce":
        options["rand"] = rand
    else:
        options["now"] = NOW - 301 if why == "too old" else NOW + 301

    code, out, err = run(*command, task_id, **options)

    assert code == 4
    _assert_refused_after_the_files(out, err)
    line = err.removeprefix(_file_lines())
    assert line.startswith(f"evalwright: task {task_id}: ")
    assert line.count(": ") == 3  # what failed is followed by a hint
    assert _approvals(daemon) == before
    assert _stored(daemon, task_id) == ("open", "waiting_gate")


def test_a_wrong_passphrase_is_exit_1_and_writes_nothing(daemon, run, requests):
    task_id = _add_gate(daemon)
    code, out, err = run("approve", task_id, "--note", NOTE, tty=User(passphrase="another one"))
    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert "wrong passphrase" in err
    assert "gate.decide" not in _methods(requests)
    assert not (_artifacts(daemon, task_id) / "gate_note.txt").exists()


@every_decision
@pytest.mark.parametrize("task_id", [99, 0, 2**70])
def test_an_unknown_task_is_exit_6(daemon, run, command, task_id):
    _add_gate(daemon)
    code, out, err = run(*command, task_id)
    assert code == 6
    _assert_one_line(out, err)
    assert f"task {task_id}: there is no such task" in err
    assert "evalwright status" in err


@every_decision
@pytest.mark.parametrize("gate", ["decided", "closed", "none"])
def test_a_task_without_a_gate_to_decide_is_exit_7(daemon, run, command, gate):
    if gate == "none":
        task_id, _ = _add_task(daemon, "queued")
    else:
        task_id = _add_gate(daemon)
    if gate == "decided":
        assert run("reject", task_id)[0] == 0
    elif gate == "closed":
        assert "result" in daemon.call("task.cancel", task_id=task_id)
    before = _approvals(daemon)
    user = User()

    code, out, err = run(*command, task_id, tty=user)

    assert code == 7
    _assert_one_line(out, err)
    assert f"task {task_id}: it has no open or tampered gate" in err
    assert f"evalwright show {task_id}" in err
    assert user.prompts == 0
    assert _approvals(daemon) == before


@every_decision
@pytest.mark.parametrize("files", ["kept", "deleted"])
def test_a_purged_task_with_a_tampered_decision_is_exit_7(daemon, run, command, files):
    task_id = _add_gate(daemon)
    assert run("approve", task_id)[0] == 0
    _tamper(daemon)
    _write(daemon, "UPDATE tasks SET purged_at = ? WHERE id = ?", NOW, task_id)
    if files == "deleted":
        shutil.rmtree(daemon.task_dir(task_id))
    before = _approvals(daemon)
    user = User()

    code, out, err = run(*command, task_id, tty=user)

    assert code == 7
    _assert_one_line(out, err)
    assert "it is done, so its tampered gate takes no decision" in err
    assert user.prompts == 0
    assert _approvals(daemon) == before
    assert _stored(daemon, task_id) == ("tampered", "done")
    assert run("gates")[1] == f"task {task_id} TAMPERED\n"


@every_decision
def test_a_task_that_is_done_without_a_decision_is_exit_7(daemon, run, command):
    task_id, _ = _add_task(daemon, "done")
    assert run("gates") == (0, f"task {task_id} TAMPERED\n", "")
    code, out, err = run(*command, task_id)
    assert code == 7
    _assert_one_line(out, err)


# gates, and tampered decisions


def test_gates_lists_what_waits_for_a_decision(daemon, run):
    assert run("gates") == (0, "", "")
    first, decided, closed, last = (_add_gate(daemon) for _ in range(4))
    assert run("approve", decided)[0] == 0
    assert "result" in daemon.call("task.cancel", task_id=closed)
    assert run("gates") == (0, f"task {first} open\ntask {last} open\n", "")


def test_a_tampered_decision_can_be_made_again(daemon, run):
    other, task_id = _add_gate(daemon), _add_gate(daemon)
    assert run("approve", task_id)[0] == 0
    _tamper(daemon)
    assert run("gates") == (0, f"task {other} open\ntask {task_id} TAMPERED\n", "")
    assert _stored(daemon, task_id) == ("tampered", "waiting_gate")

    assert run("approve", task_id)[0] == 0

    assert _stored(daemon, task_id) == ("decided", "done")
    assert run("gates") == (0, f"task {other} open\n", "")


def test_the_decision_that_finds_the_tampering_is_accepted(daemon, run):
    task_id = _add_gate(daemon)
    assert run("approve", task_id)[0] == 0
    _tamper(daemon)
    assert run("reject", task_id)[0] == 0
    assert _stored(daemon, task_id) == ("decided", "done")


def test_a_change_to_an_approved_file_needs_a_new_decision(daemon, run):
    task_id = _add_gate(daemon)
    assert run("approve", task_id)[0] == 0
    (_artifacts(daemon, task_id) / "review.md").write_bytes(CHANGED)
    assert run("gates") == (0, f"task {task_id} TAMPERED\n", "")
    assert run("approve", task_id)[0] == 7
    assert run("approve", task_id, "--edited")[0] == 0
    assert _stored(daemon, task_id) == ("decided", "done")
    assert run("gates") == (0, "", "")


# The daemon


@pytest.mark.parametrize(
    "command", [["gates"], ["approve", "1"], ["reject", "1"]], ids=lambda c: c[0]
)
def test_without_a_daemon_it_is_exit_3(run, command):
    code, out, err = run(*command)
    assert code == 3
    _assert_one_line(out, err)
    assert "evalwright daemon --foreground" in err

    code, out, err = run(*command, "--debug")
    assert (code, out) == (3, "")
    assert err.startswith("Traceback")


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError], ids=["ctrl-c", "lost"])
def test_without_an_answer_the_decision_may_have_been_stored(daemon, run, monkeypatch, error):
    task_id = _add_gate(daemon)
    exchange = client_module._exchange

    def interrupted(path, request, timeout):
        answer = exchange(path, request, timeout)
        if b"gate.decide" not in request:
            return answer
        if error is KeyboardInterrupt:
            raise KeyboardInterrupt
        return b"not json\n"

    monkeypatch.setattr(client_module, "_exchange", interrupted)
    code, out, err = run("approve", task_id)

    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert f"may have been stored: look with evalwright show {task_id}" in err
    assert "start over" not in err
    assert _stored(daemon, task_id) == ("decided", "done")


def test_ctrl_c_at_the_passphrase_decides_nothing(daemon, run):
    task_id = _add_gate(daemon)

    def interrupt():
        raise KeyboardInterrupt

    code, out, err = run("approve", task_id, tty=User(interrupt))
    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert "may have been stored" not in err
    assert _stored(daemon, task_id) == ("open", "waiting_gate")


@pytest.mark.parametrize(
    "result",
    [{}, {"gates": None}, {"gates": [1]}, {"gates": [{"task_id": 1}]}],
    ids=["empty", "null", "not-a-gate", "no-status"],
)
@pytest.mark.parametrize("command", [["gates"], ["approve", "1"]], ids=lambda c: c[0])
def test_an_answer_of_the_wrong_shape_is_exit_1(short_tmp, run, command, result):
    # The same answer stands for both calls. Only its "state" is one that task.show has.
    answer = {"rpc": "2.0", "api": 1, "id": 1, "result": result | {"state": "waiting_gate"}}
    line = json.dumps(answer).encode() + b"\n"
    with fake_daemon(short_tmp / "evalwright.sock", saying(line)):
        code, out, err = run(*command)
    assert code == 1
    _assert_one_line(out, err)
    assert "another version of evalwright" in err


def test_gates_escapes_what_the_daemon_sends(short_tmp, run):
    gates = [{"task_id": 1, "status": "open\n\x1b[2J"}]
    answer = {"rpc": "2.0", "api": 1, "id": 1, "result": {"gates": gates}}
    line = json.dumps(answer).encode() + b"\n"
    with fake_daemon(short_tmp / "evalwright.sock", saying(line)):
        assert run("gates") == (0, "task 1 open\\n\\x1b[2J\n", "")


def test_a_read_error_without_a_file_name_is_exit_7(daemon, run, monkeypatch):
    """``read`` fails without one, for example with EIO."""
    task_id = _add_gate(daemon)

    def fail(*args):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(gates_module, "hash_artifacts", fail)
    code, out, err = run("approve", task_id)
    assert code == 7
    _assert_one_line(out, err)
    assert f"a file can't be read safely: {os.strerror(errno.EIO)}" in err
