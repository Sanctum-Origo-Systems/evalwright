"""``evalwright clean`` and ``clean --dry-run`` (FR-7), mostly on a real daemon.

Every home is ``short_tmp``. A fake daemon stands in where the answer must be one that the real
daemon doesn't give.
"""

import base64
import errno
import hashlib
import json
import subprocess
import sys
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fake_daemon import fake_daemon, saying, silent
from task_daemon import NOW, serve

from evalwright.cli import clean as clean_module
from evalwright.cli.main import main
from evalwright.daemon.gates import decide
from evalwright.retention import sweep as sweep_module
from evalwright.retention.remove import remove_entry
from evalwright.security import signing
from evalwright.store.repo import append_audit, transaction

DAY = 86_400
START = 1_829_980_800  # 2027-12-28 08:00:00 UTC
MAX_COLUMNS = 100
CLEAN = ["clean"]
DRY_RUN = ["clean", "--dry-run"]
MAYBE = "the daemon may still be deleting: look with evalwright clean --dry-run"
# What the paths of a test's home are said to take: real sizes depend on the file system.
SIZES = {"uid-7": 1_200, "7": 1_200_000, "run": 600, "work": 310_000_000, "source.git": 99_900}

both_commands = pytest.mark.parametrize("command", [CLEAN, DRY_RUN], ids=["clean", "dry-run"])


class Home:
    """The home of a daemon that is serving."""

    def __init__(self, daemon):
        self.path = daemon.config.home
        self.conn = daemon.conn
        self.clock = daemon.clock
        self.store = daemon.store
        self.clock.advance(START - NOW)

    def add(self, task_id, *, days, state="failed", files=("spec.md", "work/a.txt")):
        """A task that ended ``days`` ago. Its workspace is due after 3 days, the rest after 30."""
        self.write(
            "INSERT INTO tasks (id, owner, class, template, spec_path, spec_sha256, label, state, "
            "created_at, finished_at) VALUES (?, 'user', 'mr_review', 'mr', 'spec.md', ?, "
            "'public', ?, 0, ?)",
            *(task_id, "ab" * 32, state, START - days * DAY),
        )
        for name in files:
            self.put(f"tasks/{task_id}/{name}")

    def add_attempt(self, task_id):
        self.put(f"evidence/uid-{task_id}/run.json")
        return self.write(
            "INSERT INTO attempts (uid, task_id, n, endpoint, harness, harness_version, state, "
            "started_at, evidence_dir) VALUES (?, ?, 1, 'fake', 'fake', '1', 'ok', 7, 'e')",
            *(f"uid-{task_id}", task_id),
        )

    def add_decided(self, task_id, private_key):
        """A review that was accepted now, with a decision signed by this key."""
        self.add(task_id, days=0, state="waiting_gate", files=("artifacts/review.md",))
        attempt_id = self.add_attempt(task_id)
        sha256 = hashlib.sha256(self.review(task_id).read_bytes()).hexdigest()
        self.write(
            "INSERT INTO evidence_files (attempt_id, path, sha256, bytes) "
            "VALUES (?, 'review.md', ?, 1)",
            *(attempt_id, sha256),
        )
        gate_id = self.write(
            "INSERT INTO gates (task_id, attempt_id, status, opened_at) VALUES (?, ?, 'open', 7)",
            *(task_id, attempt_id),
        )
        raw = private_key.public_key().public_bytes_raw()
        payload = signing.canonical(
            {
                "v": 1,
                "kind": "gate_decision",
                "key_id": signing.key_id(raw),
                "nonce": f"{task_id:032x}",
                "ts": self.clock.now(),
                "gate_id": gate_id,
                "task_id": task_id,
                "decision": "accepted",
                "note_sha256": "e" * 64,
                "artifacts": {"review.md": sha256},
            }
        )
        signature = private_key.sign(payload)
        decide(self.store, self.clock, _public_key(private_key), payload, signature, home=self.path)

    def review(self, task_id):
        return self.path / "tasks" / str(task_id) / "artifacts" / "review.md"

    def put(self, name):
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("content")

    def write(self, sql, *values):
        with transaction(self.conn):
            return self.conn.execute(sql, values).lastrowid

    def write_row(self):
        """An audit row of something else, now."""
        with transaction(self.conn):
            now = self.clock.now()
            append_audit(self.conn, at=now, task_id=None, actor="user", action="pinned", meta={})

    def state(self, task_id):
        [state] = self.conn.execute("SELECT state FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return state

    def everything(self):
        """The whole database, and every path in ``tasks/`` and ``evidence/`` with its times."""
        paths = [path for top in ("tasks", "evidence") for path in (self.path / top).rglob("*")]
        files = {str(path): (path.lstat().st_mode, path.lstat().st_mtime_ns) for path in paths}
        return list(self.conn.iterdump()), files


@pytest.fixture
def home(short_tmp, monkeypatch):
    monkeypatch.setattr(sweep_module, "size_of", lambda parent, name: SIZES.get(name, 500))
    with serve(short_tmp) as daemon:
        yield Home(daemon)


@pytest.fixture
def known(home):
    """A home with something of each kind to delete."""
    home.add(7, days=31)
    home.add_attempt(7)
    home.add(10, days=4, files=("spec.md", "run/x", "source.git/x", "work/a.txt"))
    home.add(11, days=1)
    return home


@pytest.fixture
def run(capsys, short_tmp):
    """Run a command on ``short_tmp``. Returns its exit code, its output and its error output."""

    def run_main(*argv):
        try:
            code = main(["--home", str(short_tmp), *argv])
        except SystemExit as exit_:  # how argparse ends a usage error
            code = exit_.code
        return code, *capsys.readouterr()

    return run_main


@pytest.fixture
def one_hour_ahead_of_utc():
    # A POSIX rule, so the test doesn't need the machine's time zone database.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "XYZ-1")
        time.tzset()
        yield
    time.tzset()


def _public_key(private_key):
    raw = private_key.public_key().public_bytes_raw()
    return "ed25519:" + base64.b64encode(raw).decode("ascii")


def _entry(**fields):
    entry = {"kind": "workspace", "task_id": 9, "path": "tasks/9/work", "bytes": 1200}
    return entry | {"failed": False} | fields


def _result(*deletions, **fields):
    size = sum(entry["bytes"] for entry in deletions if not entry["failed"])
    return {"deletions": deletions, "bytes": size, "held_until": None, "kept": []} | fields


def _answer(result):
    return saying(json.dumps({"rpc": "2.0", "api": 1, "id": 1, "result": result}).encode() + b"\n")


def _refuse(monkeypatch, *refused):
    """Let the deletion of these names fail."""

    def remove(parent, name):
        if name in refused:
            raise OSError(errno.EACCES, "refused")
        remove_entry(parent, name)

    monkeypatch.setattr(sweep_module, "remove_entry", remove)


# What is printed for a known home

KNOWN = """\
purge      task 7   1.2 kB   evidence/uid-7
purge      task 7   1.2 MB   tasks/7
workspace  task 10  0.6 kB   tasks/10/run
workspace  task 10  99.9 kB  tasks/10/source.git
workspace  task 10  310 MB   tasks/10/work
5 folders, 311 MB """


def test_clean_prints_what_it_deleted_and_the_sum(known, run):
    assert run(*DRY_RUN) == (0, f"{KNOWN}would be deleted\n", "")
    assert (known.path / "tasks/7").exists()

    assert run(*CLEAN) == (0, f"{KNOWN}deleted\n", "")
    assert not (known.path / "tasks/7").exists()
    assert not (known.path / "evidence/uid-7").exists()
    assert [path.name for path in (known.path / "tasks/10").iterdir()] == ["spec.md"]
    assert (known.path / "tasks/11/work").exists()

    assert run(*CLEAN) == (0, "nothing to delete\n", "")
    assert run(*DRY_RUN) == (0, "nothing to delete\n", "")


@both_commands
def test_with_json_stdout_is_the_daemons_result(known, run, command):
    code, out, err = run(*command, "--json")
    assert (code, err, out.count("\n")) == (0, "", 1)
    result = json.loads(out)
    assert result.keys() == {"deletions", "bytes", "held_until", "kept"}
    first = {"kind": "purge", "task_id": 7, "path": "evidence/uid-7", "bytes": 1200}
    if command == CLEAN:
        first["failed"] = False
    assert (len(result["deletions"]), result["deletions"][0]) == (5, first)
    assert result["bytes"] == sum(SIZES.values())


@both_commands
def test_no_terminal_is_needed(known, command):
    before = known.everything()
    done = subprocess.run(
        [sys.executable, "-I", "-m", "evalwright.cli.main", *command, "--home", str(known.path)],
        input="",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert (done.returncode, done.stderr) == (0, "")
    assert len(done.stdout.splitlines()) == 6
    assert (known.everything() == before) == (command == DRY_RUN)


# Tasks that are kept


@pytest.mark.parametrize("status", ["TAMPERED", "UNVERIFIED"])
def test_a_review_that_is_not_intact_is_kept(short_tmp, run, status):
    signer = Ed25519PrivateKey.generate()
    configured = signer if status == "TAMPERED" else Ed25519PrivateKey.generate()
    config = {"signing": {"public_key": _public_key(configured)}}
    (short_tmp / "config.yaml").write_text(json.dumps(config))
    line = f"kept       task 7  its decision is {status}: look with evalwright show 7\n"
    with serve(short_tmp) as daemon:
        home = Home(daemon)
        home.add_decided(7, signer)
        if status == "TAMPERED":
            home.review(7).write_text("changed")
        for _ in range(3):  # so that the days are no step of the clock
            home.clock.advance(10 * DAY)
            home.write_row()
        before = home.everything()

        assert run(*DRY_RUN) == (0, f"{line}nothing to delete\n", "")
        assert home.everything() == before

        code, out, _ = run(*CLEAN)  # stderr has the daemon's log too
        assert (code, out) == (0, f"{line}nothing to delete\n")
        assert home.review(7).exists()
        assert home.state(7) == ("waiting_gate" if status == "TAMPERED" else "done")


def test_the_kept_tasks_come_after_the_paths(short_tmp, run):
    kept = [{"task_id": 7, "decision": "unverified"}, {"task_id": 12, "decision": "tampered"}]
    with fake_daemon(short_tmp / "evalwright.sock", _answer(_result(_entry(), kept=kept))):
        code, out, err = run(*CLEAN)
    assert (code, err) == (0, "")
    assert out == (
        "workspace  task 9   1.2 kB  tasks/9/work\n"
        "kept       task 7   its decision is UNVERIFIED: look with evalwright show 7\n"
        "kept       task 12  its decision is TAMPERED: look with evalwright show 12\n"
        "1 folder, 1.2 kB deleted\n"
    )


# After a step of the clock


def test_after_a_step_of_the_clock_nothing_is_deleted(home, run, one_hour_ahead_of_utc):
    home.write_row()
    home.clock.advance(20 * DAY)
    home.add(9, days=0)
    files = home.everything()[1]
    # 20 hours after 2028-01-17 08:00 UTC, in local time.
    held = "nothing is deleted before 2028-01-18 05:00: the clock went far ahead, check it\n"

    path = "workspace  task 9  310 MB  tasks/9/work\n"
    assert run(*DRY_RUN) == (0, f"{path}1 folder, 310 MB would be deleted\n{held}", "")

    code, out, _ = run(*CLEAN)  # stderr has the daemon's log too
    assert (code, out) == (1, f"nothing to delete\n{held}")
    assert home.everything()[1] == files

    code, out, _ = run(*CLEAN, "--json")
    assert (code, json.loads(out)["held_until"]) == (1, START + 20 * DAY + 20 * 3600)


# Deletions that fail


def test_what_is_not_deleted_is_named_and_exits_1(known, monkeypatch, run):
    _refuse(monkeypatch, "source.git", "uid-7")

    code, out, _ = run(*CLEAN)  # stderr has the daemon's log too

    assert code == 1
    assert out == (
        "purge      task 7   NOT DELETED  evidence/uid-7\n"
        "purge      task 7   1.2 MB       tasks/7\n"
        "workspace  task 10  0.6 kB       tasks/10/run\n"
        "workspace  task 10  NOT DELETED  tasks/10/source.git\n"
        "workspace  task 10  310 MB       tasks/10/work\n"
        "3 folders, 311 MB deleted, 2 failed: "
        "see the daemon's log, then run evalwright clean again\n"
    )
    left = ["evidence/uid-7", "tasks/10/source.git"]
    assert [name for name in left if (known.path / name).exists()] == left
    assert not (known.path / "tasks/7").exists()

    assert run(*CLEAN, "--json")[0] == 1


def test_the_longest_last_line_fits(short_tmp, run):
    deletions = [_entry(bytes=99_900, failed=n % 2 == 0) for n in range(2000)]
    result = _result(*deletions) | {"bytes": 99_900_000}
    with fake_daemon(short_tmp / "evalwright.sock", _answer(result)):
        code, out, _ = run(*CLEAN)
    last = out.splitlines()[-1]
    assert (code, last[:46]) == (1, "1000 folders, 99.9 MB deleted, 1000 failed: se")
    assert len(last) <= MAX_COLUMNS


# Without an answer


@both_commands
def test_no_daemon_is_exit_3(short_tmp, run, command):
    code, out, err = run(*command)
    assert (code, out) == (3, "")
    assert "no daemon is running" in err


@both_commands
def test_a_daemon_that_never_answers_is_exit_1(short_tmp, monkeypatch, run, command):
    assert clean_module.CLEAN_SECONDS == 600
    monkeypatch.setattr(clean_module, "CLEAN_SECONDS", 0.2)
    with fake_daemon(short_tmp / "evalwright.sock", silent) as daemon:
        code, out, err = run(*command)
    hint = MAYBE if command == CLEAN else "check the daemon's output, then try again"
    assert (code, out) == (1, "")
    assert err == f"evalwright: the daemon did not answer in time: {hint}\n"
    [request] = map(json.loads, daemon.requests)
    method = "clean.run" if command == CLEAN else "clean.plan"
    assert (request["method"], request["params"]) == (method, {})


@both_commands
def test_ctrl_c_is_exit_1(short_tmp, monkeypatch, run, command):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(clean_module, "call", interrupted)
    code, out, err = run(*command)
    assert (code, out) == (1, "")
    assert (err == f"evalwright: interrupted: {MAYBE}\n") == (command == CLEAN)
    assert ("deleting" in err) == (command == CLEAN)


@both_commands
@pytest.mark.parametrize(
    "result",
    [
        {},
        _result() | {"deletions": [1]},
        _result() | {"deletions": [_entry(bytes="big")]},
        _result() | {"kept": [{"task_id": 7}]},
    ],
    ids=["empty", "not-an-entry", "size", "kept"],
)
def test_an_answer_of_the_wrong_shape_is_exit_1(short_tmp, run, command, result):
    with fake_daemon(short_tmp / "evalwright.sock", _answer(result)):
        code, out, err = run(*command)
    assert (code, out, len(err.splitlines())) == (1, "", 1)
    assert "the daemon's answer has the wrong shape" in err
    assert (MAYBE in err) == (command == CLEAN)


# Paths, sizes and the task


def test_a_name_with_a_line_break_or_an_escape_sequence_is_one_line(home, run):
    name = "source\n\x1b[2J\u202e.git"
    home.add(9, days=4, files=(f"{name}/x",))
    escaped = r"tasks/9/source\n\x1b[2J\u202e.git"
    line = f"workspace  task 9  0.5 kB  {escaped}\n1 folder, 0.5 kB "
    assert run(*DRY_RUN) == (0, f"{line}would be deleted\n", "")
    assert run(*CLEAN) == (0, f"{line}deleted\n", "")


@pytest.mark.parametrize("char", ["x", "\n", "\x1b", "\u4e00", "\udcff"])
def test_a_long_name_is_cut_in_the_middle(short_tmp, run, char):
    path = f"tasks/9/source{char * 300}.git"
    with fake_daemon(short_tmp / "evalwright.sock", _answer(_result(_entry(path=path)))):
        code, out, err = run(*CLEAN)
        printed = json.loads(run(*CLEAN, "--json")[1])["deletions"][0]["path"]
    assert (code, err, printed) == (0, "", path)
    first, last = out.removesuffix("\n").split("\n")
    assert first.isprintable()
    assert first.startswith("workspace  task 9  1.2 kB  tasks/9/source")
    assert first.count("...") == 1
    assert first.endswith(".git")
    width = sum(2 if c == "\u4e00" else 1 for c in first)
    assert MAX_COLUMNS - 3 <= width <= MAX_COLUMNS
    assert last == "1 folder, 1.2 kB deleted"


@pytest.mark.parametrize("excess", [0, 1])
def test_a_path_is_only_cut_if_it_does_not_fit(short_tmp, run, excess):
    path = "tasks/9/source".ljust(MAX_COLUMNS - len("workspace  task 9  1.2 kB  ") + excess, "x")
    with fake_daemon(short_tmp / "evalwright.sock", _answer(_result(_entry(path=path)))):
        line = run(*CLEAN)[1].splitlines()[0]
    assert len(line) == MAX_COLUMNS
    assert line.endswith(path) == (excess == 0)


@pytest.mark.parametrize(
    ("size", "shown"),
    [
        (0, "0.0 kB"),
        (1_234, "1.2 kB"),
        (99_949, "99.9 kB"),
        (99_950, "100 kB"),
        (310_000, "310 kB"),
        (999_499, "999 kB"),
        (999_500, "1.0 MB"),
        (310_400_000, "310 MB"),
        (999_999_999, "1.0 GB"),
        (4_200_000_000_000, "4200 GB"),
    ],
)
def test_sizes_have_one_decimal_under_100(short_tmp, run, size, shown):
    with fake_daemon(short_tmp / "evalwright.sock", _answer(_result(_entry(bytes=size)))):
        out = run(*CLEAN)[1]
    assert out == f"workspace  task 9  {shown}  tasks/9/work\n1 folder, {shown} deleted\n"


def test_without_a_task_its_part_of_the_line_is_left_out(short_tmp, run):
    entry = _entry(kind="cache", task_id=None, path="cache/x")
    with fake_daemon(short_tmp / "evalwright.sock", _answer(_result(entry))):
        out = run(*CLEAN)[1]
    assert out == "cache      1.2 kB  cache/x\n1 folder, 1.2 kB deleted\n"
