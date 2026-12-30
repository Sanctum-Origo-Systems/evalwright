"""``evalwright gates``, ``approve`` and ``reject`` (FR-14), mostly on a real daemon.

The key is a real one in the Linux store, and the user at the terminal is fake. Every home is
``short_tmp``. A fake daemon stands in where the answer must be one that the real one doesn't give.
"""

import base64
import errno
import functools
import hashlib
import io
import json
import os
import shutil
import subprocess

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
from evalwright.security.keystore_macos import MacKeychainKeyStore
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


@pytest.fixture(scope="module")
def new_owner(tmp_path_factory):
    """As ``owner``, with another key: what is left if the owner's is lost."""
    home = tmp_path_factory.mktemp("new-owner") / "home"
    return home, _make_key(home)


@pytest.fixture
def daemon(short_tmp, owner):
    """A daemon on a home with the owner's key in it, as ``evalwright init`` leaves it."""
    owner_home, public_key = owner
    _name_key(short_tmp, public_key)
    _use_key(short_tmp, owner_home)
    with serve(short_tmp) as running:
        yield running


def _name_key(home, public_key):
    """Put the key in the config of ``home``."""
    key = {"key_id": _key_id(public_key), "public_key": public_key}
    (home / "config.yaml").write_text(json.dumps({"signing": key}))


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


def _on_decide(monkeypatch, answer):
    """Let ``answer`` stand for the call of ``gate.decide``.

    It gets a function that makes the real call, and returns the answer's line or raises.
    """
    exchange = client_module._exchange

    def exchanging(path, request, timeout):
        if json.loads(request)["method"] != "gate.decide":
            return exchange(path, request, timeout)
        return answer(lambda: exchange(path, request, timeout))

    monkeypatch.setattr(client_module, "_exchange", exchanging)


def _line(**answer):
    return json.dumps({"rpc": "2.0", "api": 1, "id": 1} | answer).encode() + b"\n"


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


def _notes(daemon, task_id):
    """Every note file of the task by name, with its text: also one that was not put in place."""
    return {path.name: path.read_text() for path in _artifacts(daemon, task_id).glob("*note*")}


def _hashes(files):
    return {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}


def _file_lines(files=FILES, changed=()):
    """What the commands print before they sign: ``files``, then what the decision is about."""
    lines = [
        f"{sha256}  {name}{'  (changed)' if name in changed else ''}\n"
        for name, sha256 in _hashes(files).items()
    ]
    about = "you decide on the review draft only: this doesn't approve or reject the merge request"
    return "".join([*lines, f"{about}\n"])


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


def _assert_names_what_another_key_does(err):
    assert "all earlier decisions are UNVERIFIED until the right key is back" in err
    assert "made again" not in err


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


def test_the_help_says_that_a_decision_is_about_the_review_draft(run, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")  # so that no help text is wrapped
    code, out, err = run("--help")
    assert (code, err) == (0, "")
    lines = [" ".join(line.split()) for line in out.splitlines()]
    assert "gates list the review drafts that wait for your decision" in lines
    about = "a task's review draft, not its merge request"
    assert f"approve sign that you accept {about}" in lines
    assert f"reject sign that you reject {about}" in lines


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


class _FullDisk(io.BytesIO):
    def write(self, data):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def test_a_note_that_is_half_written_is_removed(daemon, run, requests, monkeypatch):
    task_id = _add_gate(daemon)
    create = gates_module._create

    def create_on_a_full_disk(folder, name):
        create(folder, name).close()
        return _FullDisk()

    monkeypatch.setattr(gates_module, "_create", create_on_a_full_disk)
    code, out, err = run("approve", task_id, "--note", NOTE)

    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert "nothing was decided" in err
    assert _notes(daemon, task_id) == {}
    assert "gate.decide" not in _methods(requests)


def test_a_refused_overlapping_command_leaves_the_stored_note(daemon, run):
    task_id = _add_gate(daemon)
    inner = []

    def approve_elsewhere():
        inner.append(run("approve", task_id, "--note", "good")[0])

    code, _, err = run("reject", task_id, "--note", "bad", tty=User(approve_elsewhere))

    assert (inner, code) == ([0], 7)
    assert f"task {task_id}: " in err
    assert _notes(daemon, task_id) == {"gate_note.txt": "good"}
    [payload] = _payloads(daemon)
    assert payload["decision"] == "accepted"
    assert payload["note_sha256"] == hashlib.sha256(b"good").hexdigest()


def test_a_refused_note_does_not_stay_for_a_decision_without_one(daemon, run):
    task_id = _add_gate(daemon)
    path = _artifacts(daemon, task_id) / "review.md"
    user = User(lambda: path.write_bytes(CHANGED))
    assert run("reject", task_id, "--note", "bad", tty=user)[0] == 7
    assert _notes(daemon, task_id) == {}

    path.write_bytes(FILES["review.md"])
    assert run("approve", task_id)[0] == 0

    assert _notes(daemon, task_id) == {}
    assert _payloads(daemon)[0]["note_sha256"] == EMPTY_SHA256


def test_a_new_decision_replaces_the_note_of_a_tampered_one(daemon, run):
    task_id = _add_gate(daemon)
    path = _artifacts(daemon, task_id) / "review.md"
    assert run("approve", task_id, "--note", "first")[0] == 0
    _tamper(daemon)

    user = User(lambda: path.write_bytes(CHANGED))
    assert run("reject", task_id, "--note", "refused", tty=user)[0] == 7
    assert _notes(daemon, task_id) == {"gate_note.txt": "first"}

    path.write_bytes(FILES["review.md"])
    assert run("approve", task_id)[0] == 0
    assert _notes(daemon, task_id) == {}
    assert _payloads(daemon)[-1]["note_sha256"] == EMPTY_SHA256


def test_a_note_is_removed_if_the_decision_is_never_sent(daemon, run, monkeypatch):
    task_id = _add_gate(daemon)

    def stopped(decide):
        raise client_module.DaemonNotRunningError("no daemon is running: start one")

    _on_decide(monkeypatch, stopped)
    assert run("approve", task_id, "--note", NOTE)[0] == 3
    assert _notes(daemon, task_id) == {}


@pytest.mark.parametrize("note", [NOTE, None], ids=["note", "no-note"])
def test_a_note_that_cannot_be_put_in_place_does_not_hide_the_decision(
    daemon, run, monkeypatch, note
):
    task_id = _add_gate(daemon)
    path = _artifacts(daemon, task_id) / "gate_note.txt"

    def decide_then_block(decide):
        answer = decide()
        path.mkdir()
        return answer

    _on_decide(monkeypatch, decide_then_block)
    code, out, err = run("approve", task_id, *([] if note is None else ["--note", note]))

    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert f"the decision on task {task_id} was stored, but " in err
    assert _stored(daemon, task_id) == ("decided", "done")
    path.rmdir()
    if note is None:
        assert str(path) in err
        assert _notes(daemon, task_id) == {}
    else:
        [(name, text)] = _notes(daemon, task_id).items()
        assert text == note
        assert str(path.with_name(name)) in err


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


@approve_and_reject
def test_a_signature_by_another_key_says_to_put_the_right_one_back(daemon, run, short_tmp, command):
    decided, task_id = _add_gate(daemon), _add_gate(daemon)
    assert run("approve", decided)[0] == 0
    config = (short_tmp / "config.yaml").read_bytes()
    _make_key(short_tmp / "other")
    _use_key(short_tmp, short_tmp / "other")

    code, out, err = run(*command, task_id)

    assert code == 4
    _assert_refused_after_the_files(out, err)
    assert "put back the key that made the earlier decisions" in err
    _assert_names_what_another_key_does(err)
    assert (short_tmp / "config.yaml").read_bytes() == config
    assert run("gates") == (0, f"task {task_id} open\n", "")
    assert _stored(daemon, decided) == ("decided", "done")


def _empty_keychain(argv, stdin):
    return subprocess.CompletedProcess(argv, 44, b"", b"")  # 44: there is no such item


@approve_and_reject
@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_a_key_that_the_store_does_not_have_is_to_be_restored(
    daemon, owner, run, short_tmp, monkeypatch, command, platform
):
    decided, task_id = _add_gate(daemon), _add_gate(daemon)
    assert run("approve", decided)[0] == 0
    config = (short_tmp / "config.yaml").read_bytes()
    (short_tmp / KEY_FILE).unlink()
    keychain = functools.partial(MacKeychainKeyStore, run=_empty_keychain)
    monkeypatch.setattr(gates_module, "MacKeychainKeyStore", keychain)
    user = User()

    code, out, err = run(*command, task_id, "--note", NOTE, tty=user, platform=platform)

    assert code == 6
    _assert_refused_after_the_files(out, err)
    assert _key_id(owner[1]) in err
    assert "restore that key from a backup" in err
    _assert_names_what_another_key_does(err)
    assert "make one" not in err
    assert "evalwright init" not in err
    assert user.prompts == 0
    assert _notes(daemon, task_id) == {}
    assert (short_tmp / "config.yaml").read_bytes() == config
    assert run("gates") == (0, f"task {task_id} open\n", "")
    assert _stored(daemon, decided) == ("decided", "done")


@approve_and_reject
@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize("empty", ["key_id", "public_key", "both"])
def test_a_config_without_a_key_is_exit_6_before_any_request(
    daemon, owner, run, requests, short_tmp, command, platform, empty
):
    task_id = _add_gate(daemon)
    key = {"key_id": _key_id(owner[1]), "public_key": owner[1]}
    key |= {name: "" for name in key if empty in (name, "both")}
    (short_tmp / "config.yaml").write_text(json.dumps({"signing": key}))
    user = User()

    code, out, err = run(*command, task_id, tty=user, platform=platform)

    assert code == 6
    _assert_one_line(out, err)
    assert "has no signing key" in err
    _assert_names_what_another_key_does(err)
    assert requests == []
    assert user.prompts == 0


def test_a_wrong_passphrase_is_exit_1_and_writes_nothing(daemon, run, requests):
    task_id = _add_gate(daemon)
    code, out, err = run("approve", task_id, "--note", NOTE, tty=User(passphrase="another one"))
    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert "wrong passphrase" in err
    assert "gate.decide" not in _methods(requests)
    assert _notes(daemon, task_id) == {}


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
    assert f"task {task_id}: it has no open, tampered or unverified gate" in err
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


# Unverified decisions


def _finished_at(daemon, task_id):
    sql = "SELECT finished_at FROM tasks WHERE id = ?"
    return daemon.conn.execute(sql, (task_id,)).fetchone()[0]


def _unverify(daemon):
    """Make the only stored decision one that names another key than the config."""
    _write(daemon, "UPDATE approvals SET key_id = ?", "0" * 16)


@pytest.mark.parametrize("decision", DECISIONS)
def test_after_a_lost_key_a_new_one_can_decide_again(short_tmp, owner, new_owner, run, decision):
    _name_key(short_tmp, owner[1])
    _use_key(short_tmp, owner[0])
    with serve(short_tmp) as daemon:
        task_id, other = _add_gate(daemon), _add_gate(daemon)
        for each in (task_id, other):
            assert run("approve", each)[0] == 0
        assert run("gates") == (0, "", "")

    _name_key(short_tmp, new_owner[1])
    _use_key(short_tmp, new_owner[0])
    with serve(short_tmp) as daemon:
        daemon.clock.advance(60)
        assert run("gates") == (0, f"task {task_id} UNVERIFIED\ntask {other} UNVERIFIED\n", "")
        assert "  gate_status: UNVERIFIED\n" in run("show", task_id)[1]

        command, *flags = DECISIONS[decision]
        code, out, err = run(command, task_id, *flags, now=NOW + 60)

        assert (code, err) == (0, _file_lines())
        assert out == f"task {task_id} done, decision {decision}\n"
        assert [row[0] for row in _approvals(daemon)] == ["accepted", "accepted", decision]
        assert _stored(daemon, task_id) == ("decided", "done")
        assert _finished_at(daemon, task_id) == NOW
        assert "  gate_status: decided\n" in run("show", task_id)[1]
        assert run("gates") == (0, f"task {other} UNVERIFIED\n", "")

    _name_key(short_tmp, owner[1])
    with serve(short_tmp) as daemon:
        assert run("gates") == (0, f"task {task_id} UNVERIFIED\n", "")


@every_decision
@pytest.mark.parametrize(
    ("change", "said"),
    [
        ("purged_at = 7", "it was purged, so its unverified gate takes no decision"),
        ("state = 'failed'", "it is failed, so its unverified gate takes no decision"),
    ],
    ids=["purged", "not-done"],
)
def test_an_unverified_gate_that_takes_no_decision_is_exit_7(daemon, run, command, change, said):
    task_id = _add_gate(daemon)
    assert run("approve", task_id)[0] == 0
    _unverify(daemon)
    _write(daemon, f"UPDATE tasks SET {change} WHERE id = ?", task_id)
    before = _approvals(daemon)
    user = User()

    code, out, err = run(*command, task_id, tty=user)

    assert code == 7
    _assert_one_line(out, err)
    assert said in err
    assert user.prompts == 0
    assert _approvals(daemon) == before
    assert run("gates") == (0, f"task {task_id} UNVERIFIED\n", "")


# The daemon


@pytest.mark.parametrize(
    "command", [["gates"], ["approve", "1"], ["reject", "1"]], ids=lambda c: c[0]
)
def test_without_a_daemon_it_is_exit_3(owner, run, short_tmp, command):
    _name_key(short_tmp, owner[1])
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

    def interrupted(decide):
        decide()
        if error is KeyboardInterrupt:
            raise KeyboardInterrupt
        return b"not json\n"

    _on_decide(monkeypatch, interrupted)
    code, out, err = run("approve", task_id, "--note", NOTE)

    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert f"may have been stored: look with evalwright show {task_id}" in err
    assert "start over" not in err
    assert _stored(daemon, task_id) == ("decided", "done")
    [(name, text)] = _notes(daemon, task_id).items()
    assert text == NOTE
    assert name != "gate_note.txt"
    assert str(_artifacts(daemon, task_id) / name) in err


as_text_and_json = pytest.mark.parametrize("flags", [[], ["--json"]], ids=["text", "json"])


@as_text_and_json
@pytest.mark.parametrize(
    "result",
    [
        {},
        {"task_id": 1, "state": "waiting_gate"},
        {"task_id": 9999, "state": "done"},
        {"task_id": 1, "state": "done"},
        {"gate_id": 11, "task_id": 1, "state": "waiting_gate"},
        {"gate_id": 11, "task_id": 9999, "state": "done"},
        {"gate_id": 12, "task_id": 1, "state": "done"},
        {"gate_id": 11, "task_id": True, "state": "done"},
    ],
    ids=json.dumps,
)
def test_an_answer_that_does_not_confirm_the_decision_is_exit_1(
    daemon, run, monkeypatch, result, flags
):
    task_id = _add_gate(daemon)
    assert task_id == 1  # so its gate is 11
    _on_decide(monkeypatch, lambda decide: _line(result=result))

    code, out, err = run("approve", task_id, *flags)

    assert code == 1
    _assert_refused_after_the_files(out, err)
    assert f"the decision may have been stored: look with evalwright show {task_id}" in err


@as_text_and_json
@pytest.mark.parametrize("code", [-32603, -32602, 1999])
def test_an_error_with_an_unknown_code_may_have_come_after_the_decision(
    daemon, run, monkeypatch, code, flags
):
    task_id = _add_gate(daemon)

    def fail_after(decide):
        decide()
        return _line(error={"code": code, "message": "internal error"})

    _on_decide(monkeypatch, fail_after)
    exit_code, out, err = run("approve", task_id, "--note", NOTE, *flags)

    assert exit_code == 1
    _assert_refused_after_the_files(out, err)
    assert f"the decision may have been stored: look with evalwright show {task_id}" in err
    assert _stored(daemon, task_id) == ("decided", "done")
    assert list(_notes(daemon, task_id).values()) == [NOTE]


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
def test_an_answer_of_the_wrong_shape_is_exit_1(short_tmp, owner, run, command, result):
    _name_key(short_tmp, owner[1])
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
