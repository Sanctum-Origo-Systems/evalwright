"""``task.list`` and ``task.show`` on the daemon's socket (SPEC.md#identities-and-scopes)."""

import base64
import hashlib
import json
import uuid
from contextlib import closing

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from task_daemon import FIXTURE_URL, NOW, serve

from evalwright.core.types import TaskState
from evalwright.daemon.identities import issue_tokens
from evalwright.daemon.task_views import clean_status, show_task
from evalwright.security import signing
from evalwright.store import db
from evalwright.store.repo import transaction

FORBIDDEN_SCOPE = 1001
NOT_FOUND = 1006
INVALID_PARAMS = -32602

MR = {"class": "mr_review", "template": "mr", "source": FIXTURE_URL}
TOKEN = "ghp_" + "ab" * 18  # fictitious, in a shape the scanner knows


@pytest.fixture
def daemon(short_tmp):
    with serve(short_tmp) as running:
        yield running


def _add(daemon, **params):
    return daemon.call("task.add", **MR, **params)["result"]["task_id"]


def _write(daemon, sql, *values):
    with transaction(daemon.conn):
        return daemon.conn.execute(sql, values).lastrowid


def _set_state(daemon, task_id, state):
    _write(daemon, "UPDATE tasks SET state = ? WHERE id = ?", state, task_id)


def _add_attempt(daemon, task_id, n=1, state="running", terminal_reason=None):
    """Its ID differs from the task's and falls as ``n`` grows, so that a mix-up shows."""
    return _write(
        daemon,
        "INSERT INTO attempts (id, uid, task_id, n, endpoint, harness, harness_version, state, "
        "started_at, terminal_reason, evidence_dir) "
        "VALUES (?, ?, ?, ?, 'fake', 'fake', '1.0.0', ?, 7, ?, 'evidence-dir')",
        task_id * 10 + 9 - n,
        f"uid-{task_id}-{n}",
        task_id,
        n,
        state,
        terminal_reason,
    )


def _add_gate(daemon, task_id, attempt_id, status):
    _write(
        daemon,
        "INSERT INTO gates (task_id, attempt_id, status, opened_at) VALUES (?, ?, ?, 7)",
        task_id,
        attempt_id,
        status,
    )


class _FakeKeys:
    """A key store in memory. Unlike those of ``FakeKeyStore``, its signatures can be verified."""

    def __init__(self, seed):
        self._private = Ed25519PrivateKey.from_private_bytes(bytes([seed]) * 32)
        raw = self._private.public_key().public_bytes_raw()
        self.key_id = signing.key_id(raw)
        self._public_key = "ed25519:" + base64.b64encode(raw).decode("ascii")

    def public_key(self):
        return self._public_key

    def sign(self, payload):
        return self._private.sign(payload)


OWNER, OTHER = _FakeKeys(1), _FakeKeys(2)


def _configure(home, keys):
    """Write the config of ``home``. A daemon that is serving doesn't read it again."""
    key = {"key_id": keys.key_id, "public_key": keys.public_key()}
    (home / "config.yaml").write_text(json.dumps({"signing": key}))


@pytest.fixture
def signed_daemon(short_tmp):
    """A daemon with the public key of ``OWNER`` in its config."""
    _configure(short_tmp, OWNER)
    with serve(short_tmp) as running:
        yield running


def _draft(daemon, task_id):
    return daemon.task_dir(task_id) / "artifacts" / "review.md"


def _add_waiting(daemon):
    """A task that waits at an open gate, with one file to decide on."""
    task_id = _add(daemon)
    _set_state(daemon, task_id, "waiting_gate")
    attempt_id = _add_attempt(daemon, task_id, state="ok", terminal_reason="ok")
    _add_gate(daemon, task_id, attempt_id, "open")
    draft = _draft(daemon, task_id)
    draft.parent.mkdir()
    draft.write_bytes(b"draft")
    _write(
        daemon,
        "INSERT INTO evidence_files (attempt_id, path, bytes, sha256) VALUES (?, ?, ?, ?)",
        *(attempt_id, "review.md", 5, hashlib.sha256(b"draft").hexdigest()),
    )
    return task_id


def _decide(daemon, task_id, decision):
    """Sign a decision on the task's draft as it is now, and send it. Returns what is stored."""
    gate = daemon.conn.execute("SELECT id FROM gates WHERE task_id = ?", (task_id,)).fetchone()
    used = daemon.conn.execute("SELECT count(*) FROM approvals").fetchone()
    sha256 = hashlib.sha256(_draft(daemon, task_id).read_bytes()).hexdigest()
    fields = {
        "v": 1,
        "kind": "gate_decision",
        "key_id": OWNER.key_id,
        "nonce": uuid.UUID(int=used[0] + 1).hex,
        "ts": daemon.clock.now(),
        "gate_id": gate[0],
        "task_id": task_id,
        "decision": decision,
        "note_sha256": "ef" * 32,
        "artifacts": {"review.md": sha256},
    }
    payload = signing.canonical(fields)
    signature = base64.b64encode(OWNER.sign(payload)).decode("ascii")
    response = daemon.call("gate.decide", payload=payload.decode("utf-8"), sig=signature)
    assert response["result"]["state"] == "done"
    return fields | {"payload": payload.decode("utf-8"), "signature": signature}


def _decision(daemon, task_id):
    shown = _show(daemon, task_id)
    return shown["gate_status"], shown["decision"], shown["decided_at"]


def _list(daemon, **params):
    response = daemon.call("task.list", **params)
    assert response["api"] == 1
    return response["result"]["tasks"]


def _show(daemon, task_id):
    response = daemon.call("task.show", task_id=task_id)
    assert response["api"] == 1
    return response["result"]


def _ids(tasks):
    return [task["task_id"] for task in tasks]


def _live(daemon):
    """A task with a live attempt: its ID, the attempt's ID and its two tokens."""
    task_id = _add(daemon)
    _set_state(daemon, task_id, "running")
    attempt_id = _add_attempt(daemon, task_id)
    return task_id, attempt_id, issue_tokens(daemon.store, task_id, attempt_id, daemon.clock)


def _report(daemon, attempt_id, bridge, text):
    response = daemon.call("worker.report_status", bridge, attempt_id=attempt_id, text=text)
    assert response["result"] == {"ok": True}


# task.list


def test_the_list_has_every_task_newest_first(daemon):
    first, second = _add(daemon), _add(daemon)
    _write(daemon, "UPDATE tasks SET label = 'private', pinned = 1 WHERE id = ?", second)
    common = {
        "class": "mr_review",
        "template": "mr",
        "source": FIXTURE_URL,
        "state": "queued",
        "created_at": NOW,
        "finished_at": None,
        "purged_at": None,
        "attempts": 0,
    }
    assert _list(daemon) == [
        {"task_id": second, "label": "private", "pinned": True, **common},
        {"task_id": first, "label": "public", "pinned": False, **common},
    ]


def test_the_list_counts_each_tasks_own_attempts(daemon):
    none, two, one = _add(daemon), _add(daemon), _add(daemon)
    _add_attempt(daemon, two, n=1, state="worker_lost", terminal_reason="worker_lost")
    _add_attempt(daemon, two, n=2)
    _add_attempt(daemon, one)
    counts = [(task["task_id"], task["attempts"]) for task in _list(daemon)]
    assert counts == [(one, 1), (two, 2), (none, 0)]


def test_pinned_is_a_boolean(daemon):
    pinned, unpinned = _add(daemon), _add(daemon)
    _write(daemon, "UPDATE tasks SET pinned = 1 WHERE id = ?", pinned)
    listed = {task["task_id"]: task["pinned"] for task in _list(daemon)}
    # Not with ==, for which 1 is True and 0 is False.
    assert listed[pinned] is True
    assert listed[unpinned] is False
    assert _show(daemon, pinned)["pinned"] is True
    assert _show(daemon, unpinned)["pinned"] is False


def test_an_empty_store_lists_no_tasks(daemon):
    assert _list(daemon) == []


def test_state_and_limit_filter_the_list(daemon):
    ids = [_add(daemon) for _ in range(4)]
    for task_id in ids[:3]:
        _set_state(daemon, task_id, "running")

    assert _ids(_list(daemon, state="queued")) == [ids[3]]
    assert _ids(_list(daemon, state="running")) == [ids[2], ids[1], ids[0]]
    assert _list(daemon, state="done") == []
    assert _ids(_list(daemon, limit=1)) == [ids[3]]
    assert _ids(_list(daemon, limit=2, state="running")) == [ids[2], ids[1]]
    assert _list(daemon, limit=0) == []
    assert len(_list(daemon, limit=None, state=None)) == 4


@pytest.mark.parametrize("state", list(TaskState))
def test_every_task_state_is_a_filter(daemon, state):
    task_id = _add(daemon)
    _set_state(daemon, task_id, state)
    assert _ids(_list(daemon, state=state)) == [task_id]


@pytest.mark.parametrize(
    "params",
    [
        {"state": "ghost"},
        {"state": ""},
        {"state": 5},
        {"state": ["queued"]},
        {"limit": -1},
        {"limit": True},
        {"limit": "1"},
        {"limit": 1.0},
        {"limit": 2**63},
        {"stat": "queued"},
    ],
    ids=repr,
)
def test_invalid_list_params_are_refused(daemon, params):
    _add(daemon)
    assert daemon.call("task.list", **params)["error"]["code"] == INVALID_PARAMS


# task.show


def test_a_queued_task_has_no_attempts_and_no_results(daemon):
    task_id = _add(daemon)
    assert _show(daemon, task_id) == {
        "task_id": task_id,
        "class": "mr_review",
        "template": "mr",
        "source": FIXTURE_URL,
        "label": "public",
        "state": "queued",
        "pinned": False,
        "created_at": NOW,
        "finished_at": None,
        "purged_at": None,
        "not_before": 0,
        "fail_code": None,
        "fail_reason": None,
        "attempts": [],
        "status_line": None,
        "gate_status": None,
        "decision": None,
        "decided_at": None,
        "files": [],
    }


def test_it_shows_the_tasks_own_attempts_in_order(daemon):
    other, task_id = _add(daemon), _add(daemon)
    _add_attempt(daemon, other)
    second = _add_attempt(daemon, task_id, n=2)
    first = _add_attempt(daemon, task_id, n=1, state="worker_lost", terminal_reason="worker_lost")
    attempts = _show(daemon, task_id)["attempts"]
    fields = ("attempt_id", "n", "state", "terminal_reason", "started_at")
    assert [tuple(attempt[name] for name in fields) for attempt in attempts] == [
        (first, 1, "worker_lost", "worker_lost", 7),
        (second, 2, "running", None, 7),
    ]


def test_it_shows_an_attempts_metadata_without_its_uid_and_evidence_folder(daemon):
    task_id = _add(daemon)
    shown = {
        "n": 3,
        "state": "killed",
        "error_code": "error-code",
        "terminal_reason": "timeout",
        "endpoint": "endpoint-name",
        "harness": "harness-name",
        "harness_version": "1.2.3",
        "model": "model-name",
        "started_at": 101,
        "ended_at": 102,
        "duration_ms": 103,
        "num_turns": 104,
        "input_tokens": 105,
        "output_tokens": 106,
        "cost_usd": 0.25,
    }
    hidden = {
        "uid": "attempt-uid",
        "task_id": task_id,
        "evidence_dir": str(daemon.config.home / "evidence" / "attempt-uid"),
        "worker_kind": "local_cli",
        "credential_mode": "none",
        "quota_pool": "pool-name",
        "quota_used": 0.5,
        "selftest_id": 8,
    }
    _write(
        daemon,
        "INSERT INTO selftests (id, endpoint, harness_version, policy_hash, auth_path, passed, "
        "report_sha256, at) VALUES (8, 'endpoint-name', '1.2.3', 'p', 'cloud_profile', 1, 'r', 0)",
    )
    row = {"id": 42} | shown | hidden
    columns = daemon.conn.execute("SELECT name FROM pragma_table_info('attempts')")
    assert set(row) == {name for (name,) in columns}  # a new column belongs in one of the two
    _write(
        daemon,
        f"INSERT INTO attempts ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        *row.values(),
    )

    response = _show(daemon, task_id)

    assert response["attempts"] == [{"attempt_id": 42, **shown, "files": []}]
    assert str(daemon.config.home) not in json.dumps(response)


def test_every_part_of_the_answer_is_from_the_same_moment(daemon):
    task_id = _add(daemon)
    seen = []

    def write_before_the_attempts_are_read(statement):
        if "FROM attempts" in statement and not seen:
            seen.append(statement)
            _add_attempt(daemon, task_id)
            _set_state(daemon, task_id, "running")

    with closing(db.connect(daemon.config.db_path())) as reader:
        reader.set_trace_callback(write_before_the_attempts_are_read)
        before = show_task(reader, {"task_id": task_id}, {}, public_key="")
        after = show_task(reader, {"task_id": task_id}, {}, public_key="")

    assert (before["state"], before["attempts"]) == ("queued", [])
    assert (after["state"], len(after["attempts"])) == ("running", 1)


def test_it_shows_the_status_of_the_newest_gate(daemon):
    task_id, other = _add(daemon), _add(daemon)
    attempt_id = _add_attempt(daemon, task_id, state="ok", terminal_reason="ok")
    _add_gate(daemon, task_id, attempt_id, "closed")
    _add_gate(daemon, task_id, attempt_id, "open")
    _add_gate(daemon, other, _add_attempt(daemon, other), "tampered")
    assert _show(daemon, task_id)["gate_status"] == "open"


def test_a_newer_gate_does_not_hide_a_tampered_one(daemon):
    task_id = _add(daemon)
    attempt_id = _add_attempt(daemon, task_id, state="ok", terminal_reason="ok")
    _add_gate(daemon, task_id, attempt_id, "tampered")
    _add_gate(daemon, task_id, attempt_id, "open")
    assert _show(daemon, task_id)["gate_status"] == "tampered"


@pytest.mark.parametrize(
    ("statuses", "shown"),
    [
        (["decided"], "unverified"),
        (["decided", "open"], "unverified"),
        (["decided", "tampered"], "tampered"),
        (["tampered", "decided"], "tampered"),
    ],
    ids=str,
)
def test_without_a_key_a_decided_gate_is_unverified(daemon, statuses, shown):
    """No newer gate hides it, but a tampered one matters more."""
    task_id = _add(daemon)
    attempt_id = _add_attempt(daemon, task_id, state="ok", terminal_reason="ok")
    for status in statuses:
        _add_gate(daemon, task_id, attempt_id, status)
    assert _show(daemon, task_id)["gate_status"] == shown
    stored = daemon.conn.execute("SELECT status FROM gates ORDER BY id").fetchall()
    assert stored == [(status,) for status in statuses]


def test_it_shows_each_tasks_own_decision_and_its_time(signed_daemon):
    daemon = signed_daemon
    accepted, edited, rejected = [_add_waiting(daemon) for _ in range(3)]
    daemon.clock.advance(10)
    _decide(daemon, accepted, "accepted")
    daemon.clock.advance(10)
    _draft(daemon, edited).write_text("changed by hand")
    _decide(daemon, edited, "edited")
    daemon.clock.advance(10)
    _decide(daemon, rejected, "rejected")
    daemon.clock.advance(1000)

    assert _decision(daemon, accepted) == ("decided", "accepted", NOW + 10)
    assert _decision(daemon, edited) == ("decided", "edited", NOW + 20)
    assert _decision(daemon, rejected) == ("decided", "rejected", NOW + 30)


def test_without_a_decision_there_is_none_to_show(signed_daemon):
    daemon = signed_daemon
    without_gate, waiting, cancelled = _add(daemon), _add_waiting(daemon), _add_waiting(daemon)
    assert daemon.call("task.cancel", task_id=cancelled)["result"]["state"] == "cancelled"
    assert _decision(daemon, without_gate) == (None, None, None)
    assert _decision(daemon, waiting) == ("open", None, None)
    assert _decision(daemon, cancelled) == ("closed", None, None)


def test_a_tampered_decision_is_not_shown_but_a_new_one_is(signed_daemon):
    daemon = signed_daemon
    task_id = _add_waiting(daemon)
    _decide(daemon, task_id, "accepted")
    _draft(daemon, task_id).write_text("changed later")
    for _ in range(2):  # the call that finds it, and one after that
        assert _decision(daemon, task_id) == ("tampered", None, None)

    daemon.clock.advance(60)
    _decide(daemon, task_id, "rejected")
    assert _decision(daemon, task_id) == ("decided", "rejected", NOW + 60)


def test_an_unverified_decision_is_shown_again_with_the_right_key_back(short_tmp):
    _configure(short_tmp, OWNER)
    with serve(short_tmp) as daemon:
        task_id = _add_waiting(daemon)
        daemon.clock.advance(10)
        _decide(daemon, task_id, "rejected")
    _configure(short_tmp, OTHER)
    with serve(short_tmp) as daemon:
        assert _decision(daemon, task_id) == ("unverified", None, None)
    _configure(short_tmp, OWNER)
    with serve(short_tmp) as daemon:
        assert _decision(daemon, task_id) == ("decided", "rejected", NOW + 10)


def test_nothing_else_of_the_approval_is_returned(signed_daemon):
    daemon = signed_daemon
    undecided, task_id = _add(daemon), _add_waiting(daemon)
    stored = _decide(daemon, task_id, "accepted")

    shown = _show(daemon, task_id)

    assert shown["decision"] == "accepted"
    assert shown.keys() == _show(daemon, undecided).keys()  # which has a test of its own
    returned = json.dumps(shown)
    for name in ("nonce", "key_id", "note_sha256", "signature", "payload"):
        assert name not in returned
        assert stored[name] not in returned
    assert stored["artifacts"]["review.md"] not in returned


def test_the_decision_is_from_the_same_moment_as_the_rest(signed_daemon):
    daemon = signed_daemon
    task_id = _add_waiting(daemon)
    _decide(daemon, task_id, "accepted")
    seen = []

    def write_before_the_attempts_are_read(statement):
        if "FROM attempts" in statement and not seen:
            seen.append(statement)
            _write(daemon, "UPDATE approvals SET decision = 'rejected'")
            _write(daemon, "UPDATE gates SET decided_at = 7")

    params, public_key = {"task_id": task_id}, OWNER.public_key()
    with closing(db.connect(daemon.config.db_path())) as reader:
        reader.set_trace_callback(write_before_the_attempts_are_read)
        before = show_task(reader, params, {}, public_key=public_key)
        after = show_task(reader, params, {}, public_key=public_key)

    assert (before["decision"], before["decided_at"]) == ("accepted", NOW)
    assert (after["decision"], after["decided_at"]) == ("rejected", 7)


def test_it_shows_why_a_task_failed(daemon):
    task_id = _add(daemon)
    code, reason = "PREFLIGHT_FAILED", "diff_empty: check that the change isn't merged"
    _write(
        daemon,
        "UPDATE tasks SET state = 'failed', fail_code = ?, fail_reason = ? WHERE id = ?",
        code,
        reason,
        task_id,
    )
    shown = _show(daemon, task_id)
    assert (shown["state"], shown["fail_code"], shown["fail_reason"]) == ("failed", code, reason)


def test_it_shows_files_as_paths_and_sizes(daemon):
    task_id, other = _add(daemon), _add(daemon)
    attempt_id = _add_attempt(daemon, task_id)
    artifact = "INSERT INTO artifacts (task_id, path, bytes, sha256) VALUES (?, ?, ?, ?)"
    evidence = "INSERT INTO evidence_files (attempt_id, path, bytes, sha256) VALUES (?, ?, ?, ?)"
    sha256 = "ab" * 32
    _write(daemon, artifact, task_id, "artifacts/review.md", 3100, sha256)
    _write(daemon, artifact, task_id, "artifacts/review.json", 2048, sha256)
    _write(daemon, artifact, other, "artifacts/other.md", 1, sha256)
    _write(daemon, evidence, attempt_id, "run.json", 500, sha256)
    _write(daemon, evidence, _add_attempt(daemon, other), "other.json", 1, sha256)

    shown = _show(daemon, task_id)

    assert shown["files"] == [
        {"path": "artifacts/review.json", "bytes": 2048},
        {"path": "artifacts/review.md", "bytes": 3100},
    ]
    assert shown["attempts"][0]["files"] == [{"path": "run.json", "bytes": 500}]
    assert sha256 not in json.dumps(shown)


@pytest.mark.parametrize("task_id", [99, 0, -1, 2**63, 2**70])
def test_an_unknown_task_is_not_found(daemon, task_id):
    _add(daemon)
    assert daemon.call("task.show", task_id=task_id)["error"]["code"] == NOT_FOUND


@pytest.mark.parametrize(
    "params",
    [{}, {"task_id": None}, {"task_id": "1"}, {"task_id": True}, {"task_id": 1, "id": 1}],
    ids=repr,
)
def test_invalid_show_params_are_refused(daemon, params):
    _add(daemon)
    assert daemon.call("task.show", **params)["error"]["code"] == INVALID_PARAMS


# The status line


def test_only_the_latest_status_is_shown(daemon):
    task_id, attempt_id, (_, bridge) = _live(daemon)
    assert _show(daemon, task_id)["status_line"] is None
    _report(daemon, attempt_id, bridge, "status-one")
    _report(daemon, attempt_id, bridge, "status-two")
    shown = _show(daemon, task_id)
    assert shown["status_line"] == "status-two"
    assert "status-one" not in json.dumps(shown)


def test_a_status_is_cleaned_and_then_redacted(daemon):
    task_id, attempt_id, (_, bridge) = _live(daemon)
    split = TOKEN[:20] + "\x1b[1m" + TOKEN[20:]
    text = f"\x1b[31mred\x1b[0m\nnext\a \u202eback {split} end"
    _report(daemon, attempt_id, bridge, text)

    shown = _show(daemon, task_id)

    assert shown["status_line"] == "red next back [REDACTED] end"
    assert TOKEN[:20] not in json.dumps(shown)
    assert TOKEN[20:] not in json.dumps(shown)
    assert daemon.daemon.statuses == {attempt_id: text}


def test_an_ended_attempt_has_no_status_line(daemon):
    task_id, attempt_id, (_, bridge) = _live(daemon)
    _report(daemon, attempt_id, bridge, "status-one")
    _write(
        daemon,
        "UPDATE attempts SET state = 'error', terminal_reason = 'error' WHERE id = ?",
        attempt_id,
    )
    assert _show(daemon, task_id)["status_line"] is None
    assert daemon.daemon.statuses == {attempt_id: "status-one"}

    # A retry doesn't bring the old line back, and has its own.
    retry = _add_attempt(daemon, task_id, n=2)
    assert _show(daemon, task_id)["status_line"] is None
    _, bridge = issue_tokens(daemon.store, task_id, retry, daemon.clock)
    _report(daemon, retry, bridge, "status-two")
    assert _show(daemon, task_id)["status_line"] == "status-two"


@pytest.mark.parametrize(
    ("text", "cleaned"),
    [
        ("plain Größe", "plain Größe"),
        ("a\r\nb\rc\td", "a b c d"),
        ("a\u2028b\u2029c\x85d\ve\ff", "a b c d e f"),
        ("a\n\nb", "a  b"),
        ("\x1b[1;38;5;9mred\x1b[m", "red"),
        ("\x9b31mred", "red"),
        ("\x1b]0;title\x07a\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\", "alink"),
        ("a\x1bP1$r0m\x1b\\b", "ab"),
        ("\x1b(Ba\x1b7b\x1bcc", "abc"),
        ("a\x1b[31", "a"),
        ("a\x1b", "a"),
        ("a\x1b[3\x1b[31mb", "ab"),
        ("a\x1b]0;never ends", "a"),
        ("a\x00b\x7fc\u200bd\u202ee\ufefff\ud800g", "abcdefg"),
    ],
    ids=ascii,
)
def test_clean_status(text, cleaned):
    assert clean_status(text) == cleaned


# What is never returned


def test_no_text_of_the_spec_or_an_artifact_is_returned(daemon):
    spec_marker, artifact_marker = "marker-in-the-spec", "marker-in-an-artifact"
    task_id = _add(daemon, text=spec_marker)
    folder = daemon.task_dir(task_id)
    (folder / "artifacts").mkdir()
    (folder / "artifacts" / "review.md").write_text(artifact_marker)
    _write(
        daemon,
        "INSERT INTO artifacts (task_id, path, bytes, sha256) VALUES (?, ?, ?, ?)",
        task_id,
        "artifacts/review.md",
        len(artifact_marker),
        "ab" * 32,
    )
    assert spec_marker in (folder / "spec.md").read_text()

    shown = _show(daemon, task_id)
    returned = json.dumps([_list(daemon), shown])

    assert shown["files"] == [{"path": "artifacts/review.md", "bytes": len(artifact_marker)}]
    assert spec_marker not in returned
    assert artifact_marker not in returned
    assert str(daemon.config.home) not in returned


def test_no_token_and_no_hash_is_returned_even_from_a_status(daemon):
    task_id, attempt_id, tokens = _live(daemon)
    secrets = [*tokens, *(hashlib.sha256(token.encode()).hexdigest() for token in tokens)]
    for secret in secrets:
        _report(daemon, attempt_id, tokens[1], f"it is x{secret}y")
        shown = _show(daemon, task_id)
        assert shown["status_line"] == "it is x[REDACTED]y"
        returned = json.dumps([_list(daemon), shown])
        assert [value for value in secrets if value in returned] == []


@pytest.mark.parametrize("before", ["it is ", ""], ids=["at the end", "alone"])
def test_a_token_that_ends_the_status_is_redacted(daemon, before):
    task_id, attempt_id, (_, bridge) = _live(daemon)
    _report(daemon, attempt_id, bridge, before + bridge)
    assert _show(daemon, task_id)["status_line"] == before + "[REDACTED]"


@pytest.mark.parametrize("which", [0, 1], ids=["runner", "bridge"])
@pytest.mark.parametrize("method", ["task.list", "task.show"])
def test_a_worker_token_is_refused_and_audited(daemon, method, which):
    task_id, attempt_id, tokens = _live(daemon)
    params = {"task_id": task_id} if method == "task.show" else {}
    before = daemon.audit()

    # Naming its own attempt doesn't help.
    response = daemon.call(method, tokens[which], attempt_id=attempt_id, **params)

    assert response["error"]["code"] == FORBIDDEN_SCOPE
    assert "result" not in response
    assert FIXTURE_URL not in json.dumps(response)
    meta = {"reason": "forbidden_scope", "method": method, "attempt_id": attempt_id}
    assert daemon.audit() == [*before, (NOW, None, f"worker:{attempt_id}", "refused", meta)]


def test_reading_writes_nothing(daemon):
    for state in TaskState:
        _set_state(daemon, _add(daemon), state)
    before = list(daemon.conn.iterdump())
    for task_id in _ids(_list(daemon)):
        _show(daemon, task_id)
    assert list(daemon.conn.iterdump()) == before


def test_reading_does_not_wait_for_a_writer(daemon):
    task_id = _add(daemon)
    with transaction(daemon.conn):
        daemon.conn.execute("UPDATE tasks SET state = 'preflight'")
        assert _ids(_list(daemon)) == [task_id]
        assert _show(daemon, task_id)["state"] == "queued"
