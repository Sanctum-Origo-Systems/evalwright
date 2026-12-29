"""``finalize()``: what a ``worker.finish`` does once ``rpc.py`` has let the call through.

SPEC.md#finalize, the daemon's side. The checks and the outcome rules are in the modules this one
imports. Here they are put in order, and what they decide is written in one transaction.
"""

import json
import os
import sqlite3
from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import NamedTuple

from evalwright.config.load import Config
from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode
from evalwright.core.types import GateStatus, Identity, Task, TaskState, TerminalReason
from evalwright.daemon.evidence import EvidenceCheck, verify_evidence
from evalwright.daemon.finalize_guards import (
    _check_token,
    check_finish,
    check_finish_in,
    request_sha256,
    revoke_tokens,
)
from evalwright.daemon.finalize_rules import FinishDecision, decide_finish
from evalwright.daemon.finish_params import FinishParams, parse_finish, settle_outcome
from evalwright.daemon.rpc import InvalidParamsError
from evalwright.daemon.selftests import record_sandbox_off_in
from evalwright.store.repo import SqliteStore, append_audit, apply_transition, transaction
from evalwright.worker.folders import RUNNER_FILES

_VOID_DETAIL = "evidence failed verification"

# The audit action of each state a finish can move a running task to.
_ACTIONS = {
    TaskState.WAITING_GATE: "gate_opened",
    TaskState.GRADED: "graded",
    TaskState.QUEUED: "requeued",
    TaskState.FAILED: "failed",
}


class _Attempt(NamedTuple):
    id: int
    task_id: int
    n: int
    evidence_dir: str


def finalize(
    conn: sqlite3.Connection,
    clock: Clock,
    config: Config,
    identity: Identity,
    params: Mapping[str, object],
) -> dict[str, object]:
    """Finish the attempt of ``identity`` and return ``{state, gate_id?, terminal_reason}``.

    ``conn`` is from ``db.connect``, already migrated, with no transaction open. ``identity`` is
    the runner token's, revoked or not, and ``rpc.py`` has matched it to ``params["attempt_id"]``.

    The same finish sent again gets the stored result, whatever has become of the token. Raises
    ``BAD_TOKEN``, ``LEASE_LOST`` or ``InvalidParamsError``, changing nothing, if the attempt can't
    be finished with this token or these params. A bad outcome, failed evidence included, is
    recorded and not raised.
    """
    if not isinstance(params.get("idempotency_key"), str):
        _check_token(conn, identity)
        raise InvalidParamsError("idempotency_key is not a string")
    stored = check_finish(conn, clock, identity, params)
    if stored is not None:
        return stored

    attempt = _Attempt(
        *conn.execute(
            "SELECT id, task_id, n, evidence_dir FROM attempts WHERE id = ?",
            (identity.attempt_id,),
        ).fetchone()
    )
    store = SqliteStore(conn, clock)
    fixture = store.get_task(attempt.task_id).eval_run_id is not None
    finish = settle_outcome(parse_finish(params), fixture=fixture)
    if not fixture:
        finish = _without_wrong_gate(finish)
    evidence = verify_evidence(Path(attempt.evidence_dir), finish.evidence)

    with transaction(conn):
        now = clock.now()  # read under the write lock, which may take a while to get
        # The evidence check takes a while too. The attempt may have ended in the meantime.
        stored = check_finish_in(conn, identity, params, at=now)
        if stored is not None:
            return stored
        task = store.get_task(attempt.task_id)  # the user may have cancelled it
        decision = decide_finish(
            fixture=fixture,
            task_state=task.state,
            attempt=attempt.n,
            outcome=finish.outcome,
            error_code=finish.error_code,
            caps_hit=finish.trajectory["caps_hit"],
            gate_artifacts=finish.gate_artifacts,
            evidence_paths=[entry.path for entry in finish.evidence],
            evidence_verified=evidence.passed,
            retry_delays=_retry_delays(config),
            now=now,
        )
        _write_records(conn, attempt, task, finish, evidence, decision, now)
        # By the code that was sent: the decision has another one if the evidence failed.
        if finish.error_code == ErrorCode.SANDBOX_OFF.name:
            record_sandbox_off_in(conn, attempt.id, at=now)
        gate_id = _move_task(conn, attempt, decision, now)
        result: dict[str, object] = {"state": decision.task_state.value}
        if gate_id is not None:
            result["gate_id"] = gate_id
        result["terminal_reason"] = decision.terminal_reason.value
        conn.execute("DELETE FROM leases WHERE attempt_id = ?", (attempt.id,))
        _insert(
            conn,
            "attempt_results",
            {
                "attempt_id": attempt.id,
                "idempotency_key": finish.idempotency_key,
                "request_sha256": request_sha256(params),
                "result_json": json.dumps(result),
                "at": now,
            },
        )
    revoke_tokens(conn, clock, attempt.id)
    return result


def _without_wrong_gate(finish: FinishParams) -> FinishParams:
    """Drop the gate request of a real ``ok`` that doesn't name exactly the class outputs.

    ``decide_finish`` then fails it like a finish without one. On any other outcome the request
    stays, since the audit notes that it was ignored.
    """
    if finish.outcome is not TerminalReason.OK or finish.gate_artifacts is None:
        return finish
    outputs = {entry.path for entry in finish.evidence} - RUNNER_FILES
    if outputs and set(finish.gate_artifacts) == outputs:
        return finish
    return replace(finish, gate_artifacts=None)


def _retry_delays(config: Config) -> tuple[int, ...]:
    """The delay in seconds after attempt 1, attempt 2 and so on."""
    scheduler = config.data["scheduler"]
    # The config may list more delays than there are retries.
    return tuple(60 * minutes for minutes in scheduler["backoff_minutes"][: scheduler["retries"]])


def _write_records(
    conn: sqlite3.Connection,
    attempt: _Attempt,
    task: Task,
    finish: FinishParams,
    evidence: EvidenceCheck,
    decision: FinishDecision,
    now: int,
) -> None:
    """Write how the attempt ended, and what it left: evidence, usage, trajectory and grades."""
    conn.executemany(
        # Two names can be the same once escaped. Then the first is kept: the evidence has failed
        # anyway, and an error here would turn a finished attempt into a lost worker.
        "INSERT INTO evidence_files (attempt_id, path, sha256, bytes) VALUES (?, ?, ?, ?) "
        "ON CONFLICT DO NOTHING",
        [
            (attempt.id, _printable(entry.path), entry.sha256, entry.bytes)
            for entry in evidence.observed
        ],
    )
    conn.execute(
        "UPDATE attempts SET terminal_reason = :terminal_reason, state = :state, "
        "error_code = :error_code, ended_at = :ended_at, cost_usd = :cost_usd, "
        "input_tokens = :input_tokens, output_tokens = :output_tokens, "
        "duration_ms = :duration_ms, num_turns = :num_turns, model = :model, "
        "harness_version = :harness_version WHERE id = :id",
        asdict(finish.usage)
        | {
            "id": attempt.id,
            "terminal_reason": decision.terminal_reason,
            "state": decision.attempt_state,
            "error_code": decision.error_code,
            "ended_at": now,
        },
    )
    _insert(
        conn,
        "trajectory_summaries",
        {
            **finish.trajectory,
            "attempt_id": attempt.id,
            "input_tokens": finish.usage.input_tokens,
            "output_tokens": finish.usage.output_tokens,
            "cost_usd": finish.usage.cost_usd,
        },
    )
    for score in finish.scores:
        _insert(
            conn,
            "scores",
            {
                "task_id": task.id,
                "attempt_id": attempt.id,
                "name": score["name"],
                "value_num": score["value"],
                "source": "check",
                "at": now,
            },
        )
    for grade in finish.grades:
        _insert(
            conn,
            "grader_results",
            {
                "eval_run_id": task.eval_run_id,
                "task_id": task.id,
                "attempt_id": attempt.id,
                "grader": grade["grader"],
                "grader_version": grade["version"],
                "passed": 0 if decision.void_grades else int(grade["passed"]),
                "value_num": grade["value"],
                "detail": _VOID_DETAIL if decision.void_grades else grade["detail"],
                "at": now,
            },
        )
    meta = {"attempt": attempt.n, "terminal_reason": decision.terminal_reason}
    if decision.gate_ignored:
        meta["gate_ignored"] = True
    append_audit(conn, at=now, task_id=task.id, actor="core", action="attempt_ended", meta=meta)


def _move_task(
    conn: sqlite3.Connection, attempt: _Attempt, decision: FinishDecision, now: int
) -> int | None:
    """Move the task to its next state and return the ID of the gate, if this opens one."""
    if decision.task_state is TaskState.CANCELLED:
        return None  # it already was
    meta: dict[str, object] = {"attempt": attempt.n}
    gate_id = None
    if decision.open_gate:
        gate_id = _insert(
            conn,
            "gates",
            {
                "task_id": attempt.task_id,
                "attempt_id": attempt.id,
                "status": GateStatus.OPEN,
                "opened_at": now,
            },
        )
        meta["gate_id"] = gate_id
    else:
        meta["reason"] = decision.terminal_reason
    apply_transition(
        conn,
        at=now,
        task_id=attempt.task_id,
        expected=TaskState.RUNNING,
        new=decision.task_state,
        actor="core",
        action=_ACTIONS[decision.task_state],
        meta=meta,
    )
    if decision.not_before is not None:
        conn.execute(
            "UPDATE tasks SET not_before = ? WHERE id = ?", (decision.not_before, attempt.task_id)
        )
    if decision.task_state is TaskState.FAILED:
        conn.execute(
            "UPDATE tasks SET fail_code = ?, fail_reason = ? WHERE id = ?",
            (decision.fail_code, decision.fail_reason, attempt.task_id),
        )
    return gate_id


def _printable(path: str) -> str:
    """An observed path as text SQLite can hold: each byte that isn't UTF-8 becomes ``\\xNN``."""
    return os.fsencode(path).decode("utf-8", errors="backslashreplace")


def _insert(conn: sqlite3.Connection, table: str, row: Mapping[str, object]) -> int:
    """Add a row, given as its columns by name, and return its rowid."""
    values = ", ".join(f":{column}" for column in row)
    return conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({values})", row).lastrowid
