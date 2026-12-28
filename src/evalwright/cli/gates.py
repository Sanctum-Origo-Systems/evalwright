"""``gates``, ``approve`` and ``reject``: the user's signed decisions on gates (FR-14).

SPEC.md#signed-actions. The hashes that a decision signs are printed before the key store asks for
anything, and the files aren't read again after that: the daemon refuses one that changes later.

What a command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import base64
import hashlib
import sys
from collections.abc import Callable
from pathlib import Path

from evalwright.cli import tasks
from evalwright.cli.client import ClientError, call, load_config
from evalwright.cli.text import one_line
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.security import signing
from evalwright.security.keystore import KeyStore
from evalwright.security.keystore_linux import LinuxFileKeyStore
from evalwright.security.keystore_macos import MacKeychainKeyStore
from evalwright.security.tty import NoTerminalError
from evalwright.worker.folders import _open_artifacts, _replace, hash_artifacts

NOTE_FILE = "gate_note.txt"  # in the task's artifacts/

_NONCE_BYTES = 16

_REFUSAL_HINTS = {
    ErrorCode.BAD_SIGNATURE: (
        "check that signing in config.yaml names your key, and restart the daemon if that changed"
    ),
    ErrorCode.STALE_SIGNATURE: "run the command again and sign within 5 minutes",
    ErrorCode.REPLAY: "run the command again",
}


def add_commands(
    commands: argparse._SubParsersAction, add_flags: Callable[[argparse.ArgumentParser], None]
) -> None:
    """Add this module's commands. ``add_flags`` gives a command's parser the global flags."""
    gates = commands.add_parser("gates", help="list the tasks that wait for your decision")
    add_flags(gates)
    gates.set_defaults(func=_cmd_gates)
    approve = commands.add_parser("approve", help="sign that you accept a task's draft")
    approve.add_argument(
        "--edited",
        dest="decision",
        action="store_const",
        const="edited",
        default="accepted",
        help="accept it with your own changes to its files",
    )
    reject = commands.add_parser("reject", help="sign that you reject a task's draft")
    reject.set_defaults(decision="rejected")
    for command in (approve, reject):
        add_flags(command)
        command.takes_note = True
        command.add_argument("task_id", metavar="<task id>", type=_task_id, help="the task's ID")
        command.add_argument(
            "--note", metavar="<text>", help=f"keep this text in the task's artifacts/{NOTE_FILE}"
        )
        command.set_defaults(func=_cmd_decide)


def _task_id(text: str) -> int:
    try:
        return int(text)
    except ValueError:
        # Not repeated: it may be a word of a note without quotes.
        raise argparse.ArgumentTypeError("it is not a whole number") from None


def _cmd_gates(args: argparse.Namespace) -> int:
    result = call("gate.list", {}, home=args.home, timeout=tasks.CALL_SECONDS)
    tasks.report(args, result, lambda: [_gate_line(gate) for gate in result["gates"]])
    return 0


def _gate_line(gate: dict[str, object]) -> str:
    status = "TAMPERED" if gate["status"] == "tampered" else gate["status"]
    return f"task {gate['task_id']} {status}"


def _cmd_decide(args: argparse.Namespace) -> int:
    if not args.tty.is_interactive():
        raise NoTerminalError
    key_id = load_config(args.home).data["signing"]["key_id"]
    gate_id, evidence = _find_gate(args)
    hashes = _hash_files(args, evidence)
    for path, sha256 in hashes.items():
        changed = "" if sha256 == evidence[path] else "  (changed)"
        print(one_line(f"{sha256}  {path}{changed}"), file=sys.stderr, flush=True)

    # An argument may hold bytes that aren't UTF-8. They are kept as they are.
    note = (args.note or "").encode("utf-8", "surrogateescape")
    payload = signing.canonical(
        {
            "v": 1,
            "kind": "gate_decision",
            "key_id": key_id,
            "nonce": args.rand(_NONCE_BYTES).hex(),
            "ts": args.clock.now(),
            "gate_id": gate_id,
            "task_id": args.task_id,
            "decision": args.decision,
            "note_sha256": hashlib.sha256(note).hexdigest(),
            "artifacts": hashes,
        }
    )
    signature = _key_store(args, key_id).sign(payload)
    # Before the decision is sent, so that a stored one never lacks its note.
    if args.note is not None:
        _write_note(args, note)
    _send(args, payload, signature)
    return 0


def _find_gate(args: argparse.Namespace) -> tuple[int, dict[str, str]]:
    """The ID of the task's gate, and the path and sha256 of each of its files in the evidence.

    Raises ``NOT_FOUND`` for an unknown task, and ``INVALID_STATE`` for one that can't be decided.
    """
    listed = call("gate.list", {}, home=args.home, timeout=tasks.CALL_SECONDS)
    # After the list, which reopens the task if it finds the stored decision tampered.
    task = tasks.call_for_task("task.show", args)
    look = f"look at the task with evalwright show {args.task_id}"
    with tasks.expected_shape():
        gate = next((gate for gate in listed["gates"] if gate["task_id"] == args.task_id), None)
        if gate is None:
            raise _invalid_state(args, "it has no open or tampered gate", look)
        if task["state"] != "waiting_gate":  # it was purged, or made done by hand
            problem = f"it is {task['state']}, so its {gate['status']} gate takes no decision"
            raise _invalid_state(args, problem, look)
        gate_id, evidence = gate["gate_id"], dict(gate["artifacts"].items())
    if not evidence:
        raise _invalid_state(args, "its gate has no files to decide on", look)
    return gate_id, evidence


def _hash_files(args: argparse.Namespace, evidence: dict[str, str]) -> dict[str, str]:
    """The sha256 of each of the gate's files as it is now.

    Raises ``INVALID_STATE`` if one is missing or unsafe, and for ``accepted`` if one was changed.
    """
    folder = _task_dir(args) / "artifacts"
    try:
        hashes = hash_artifacts(_task_dir(args), evidence)
    except OSError as error:
        problem = f"{error.filename or 'a file'} can't be read safely: {error.strerror}"
        hint = f"put the real file in {folder}, not a link"
        raise _invalid_state(args, problem, hint) from error
    except ValueError as error:
        problem = "a path in its evidence is not a plain file name"
        hint = "cancel the task and add it again"
        raise _invalid_state(args, problem, hint) from error
    missing = [path for path in evidence if path not in hashes]
    if missing:
        raise _invalid_state(args, f"missing: {', '.join(missing)}", f"put it back in {folder}")
    changed = [path for path in evidence if hashes[path] != evidence[path]]
    if changed and args.decision == "accepted":
        problem = f"changed after the attempt: {', '.join(changed)}"
        raise _invalid_state(args, problem, "use --edited if the change is your own")
    return hashes


def _write_note(args: argparse.Namespace, note: bytes) -> None:
    try:
        with _open_artifacts(_task_dir(args)) as artifacts:
            _replace(artifacts, NOTE_FILE, note)
    except OSError as error:
        path = _task_dir(args) / "artifacts" / NOTE_FILE
        raise ClientError(
            f"nothing was decided, because the note can't be written: {error.strerror}: "
            f"check {path}, then try again"
        ) from error


def _send(args: argparse.Namespace, payload: bytes, signature: bytes) -> None:
    params = {
        "payload": payload.decode("utf-8"),
        "sig": base64.b64encode(signature).decode("ascii"),
    }
    maybe = f"the decision may have been stored: look with evalwright show {args.task_id}"
    with tasks.without_an_answer(maybe):
        result = tasks.call_for_task("gate.decide", args, params, _REFUSAL_HINTS)
        tasks.report(
            args,
            result,
            lambda: [f"task {result['task_id']} {result['state']}, decision {args.decision}"],
            done=f"the decision on task {args.task_id} was stored, but ",
        )


def _key_store(args: argparse.Namespace, key_id: str) -> KeyStore:
    """The store in which ``evalwright init`` made the key."""
    if args.platform == "darwin":
        return MacKeychainKeyStore(key_id, args.tty)
    return LinuxFileKeyStore(args.home, args.tty)


def _task_dir(args: argparse.Namespace) -> Path:
    return args.home / "tasks" / str(args.task_id)


def _invalid_state(args: argparse.Namespace, problem: str, hint: str) -> EvalwrightError:
    message = f"task {args.task_id}: {problem}"
    return EvalwrightError(ErrorCode.INVALID_STATE, message, {"hint": hint})
