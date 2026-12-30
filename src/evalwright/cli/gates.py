"""``gates``, ``approve`` and ``reject``: the user's signed decisions on gates (FR-14).

SPEC.md#signed-actions. The hashes that a decision signs are printed before the key store asks for
anything, and the files aren't read again after that: the daemon refuses one that changes later.

A note is first written to a file of its own. It becomes ``gate_note.txt`` once the daemon has
stored the decision, so a refused command never changes the note of a stored one.

What a command raises, ``main`` prints as one line and turns into the exit code.
"""

import argparse
import base64
import errno
import hashlib
import json
import os
import stat
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from evalwright.cli import tasks
from evalwright.cli.client import ClientError, NoUsableAnswerError, call, load_config
from evalwright.cli.text import one_line
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskState
from evalwright.security import signing
from evalwright.security.keystore import KeyStore
from evalwright.security.keystore_linux import KEY_FILE, LinuxFileKeyStore
from evalwright.security.keystore_macos import MacKeychainKeyStore
from evalwright.security.tty import NoTerminalError
from evalwright.worker.folders import _create, _mode, _open_artifacts, hash_artifacts

NOTE_FILE = "gate_note.txt"  # in the task's artifacts/

_NONCE_BYTES = 16

_DRAFT_ONLY = (
    "you decide on the review draft only: this doesn't approve or reject the merge request"
)

# A daemon that starts with another public key can't check the stored decisions.
_OTHER_KEY = (
    "with another key in the config, all earlier decisions are UNVERIFIED until the right key is "
    "back"
)

_REFUSAL_HINTS = {
    ErrorCode.BAD_SIGNATURE: (
        "put back the key that made the earlier decisions, in the key store and in signing in "
        f"config.yaml, then restart the daemon; {_OTHER_KEY}"
    ),
    ErrorCode.STALE_SIGNATURE: "run the command again and sign within 5 minutes",
    ErrorCode.REPLAY: "run the command again",
}


def add_commands(
    commands: argparse._SubParsersAction, add_flags: Callable[[argparse.ArgumentParser], None]
) -> None:
    """Add this module's commands. ``add_flags`` gives a command's parser the global flags."""
    gates = commands.add_parser("gates", help="list the review drafts that wait for your decision")
    add_flags(gates)
    gates.set_defaults(func=_cmd_gates)
    approve = commands.add_parser(
        "approve", help="sign that you accept a task's review draft, not its merge request"
    )
    approve.add_argument(
        "--edited",
        dest="decision",
        action="store_const",
        const="edited",
        default="accepted",
        help="accept it with your own changes to its files",
    )
    reject = commands.add_parser(
        "reject", help="sign that you reject a task's review draft, not its merge request"
    )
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
    return f"task {gate['task_id']} {tasks.shown_gate_status(gate['status'])}"


def _cmd_decide(args: argparse.Namespace) -> int:
    if not args.tty.is_interactive():
        raise NoTerminalError
    key_id = _key_id(args)  # before any request: gate.list may reopen decisions
    gate_id, evidence = _find_gate(args)
    hashes = _hash_files(args, evidence)
    for path, sha256 in hashes.items():
        changed = "" if sha256 == evidence[path] else "  (changed)"
        print(one_line(f"{sha256}  {path}{changed}"), file=sys.stderr, flush=True)
    print(_DRAFT_ONLY, file=sys.stderr, flush=True)

    # An argument may hold bytes that aren't UTF-8. They are kept as they are.
    note = (args.note or "").encode("utf-8", "surrogateescape")
    nonce = args.rand(_NONCE_BYTES).hex()
    payload = signing.canonical(
        {
            "v": 1,
            "kind": "gate_decision",
            "key_id": key_id,
            "nonce": nonce,
            "ts": args.clock.now(),
            "gate_id": gate_id,
            "task_id": args.task_id,
            "decision": args.decision,
            "note_sha256": hashlib.sha256(note).hexdigest(),
            "artifacts": hashes,
        }
    )
    signature = _sign(args, key_id, payload)
    # Before the decision is sent, so that a stored one never lacks its note.
    kept = None if args.note is None else f"{NOTE_FILE}.{nonce}"
    _keep_note(args, kept, note)
    result = _send(args, payload, signature, gate_id, kept)
    stored = f"the decision on task {args.task_id} was stored"
    with tasks.without_an_answer(f"{stored}: look with evalwright show {args.task_id}"):
        _place_note(args, kept, stored)
        tasks.report(
            args,
            result,
            lambda: [f"task {result['task_id']} {result['state']}, decision {args.decision}"],
            done=f"{stored}, but ",
        )
    return 0


def _key_id(args: argparse.Namespace) -> str:
    """The ID of the key in the config. Raises ``NOT_FOUND`` if there is none."""
    key = load_config(args.home).data["signing"]
    if key["key_id"] and key["public_key"]:
        return key["key_id"]
    message = f"the config of {args.home} has no signing key"
    hint = (
        "if this home had one, put that back in signing in config.yaml, and if it never had one, "
        f"run evalwright init and restart the daemon; {_OTHER_KEY}"
    )
    raise EvalwrightError(ErrorCode.NOT_FOUND, message, {"hint": hint})


def _sign(args: argparse.Namespace, key_id: str, payload: bytes) -> bytes:
    """The signature of ``payload``. Raises ``NOT_FOUND`` if the key store doesn't have the key."""
    try:
        return _key_store(args, key_id).sign(payload)
    except EvalwrightError as error:
        if error.code != ErrorCode.NOT_FOUND:
            raise
        # Not the store's own text: it says to make a key, and init would put that in the config.
        place = "the login keychain" if args.platform == "darwin" else args.home / KEY_FILE
        message = f"the signing key {key_id} that the config names is not in {place}"
        hint = f"restore that key from a backup; {_OTHER_KEY}"
        raise EvalwrightError(ErrorCode.NOT_FOUND, message, {"hint": hint}) from error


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
            raise _invalid_state(args, "it has no open, tampered or unverified gate", look)
        is_unverified = gate["status"] == "unverified"  # then its task is still done
        if task["state"] != ("done" if is_unverified else "waiting_gate"):
            # It was purged, or its state was changed by hand.
            problem = f"it is {task['state']}, so its {gate['status']} gate takes no decision"
            raise _invalid_state(args, problem, look)
        if is_unverified and task["purged_at"] is not None:
            problem = "it was purged, so its unverified gate takes no decision"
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


def _keep_note(args: argparse.Namespace, kept: str | None, note: bytes) -> None:
    """Write the note to a new file named ``kept`` in ``artifacts/``. With None there is no note.

    Raises ``ClientError`` if that fails, or if ``gate_note.txt`` is a folder: ``_place_note``
    can't replace one, and then it's too late to stop the decision.
    """
    try:
        with _open_artifacts(_task_dir(args)) as artifacts:
            with suppress(FileNotFoundError):
                if stat.S_ISDIR(_mode(artifacts, NOTE_FILE)):
                    raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), NOTE_FILE)
            if kept is None:
                return
            file = _create(artifacts, kept)
            try:
                with file:
                    file.write(note)
            except BaseException:
                os.unlink(kept, dir_fd=artifacts)
                raise
    except OSError as error:
        raise ClientError(
            f"nothing was decided, because the note file can't be changed: {error.strerror}: "
            f"check {_artifact(args, NOTE_FILE)}, then try again"
        ) from error


def _drop_note(args: argparse.Namespace, kept: str | None) -> None:
    """Remove ``kept`` after a refusal. The refusal is the error to report, so a failure isn't."""
    if kept is not None:
        with suppress(OSError), _open_artifacts(_task_dir(args)) as artifacts:
            os.unlink(kept, dir_fd=artifacts)


def _place_note(args: argparse.Namespace, kept: str | None, stored: str) -> None:
    """Make ``kept`` the task's ``gate_note.txt``. Without a note, remove an earlier one.

    ``stored`` starts the error's text: the decision holds, whatever fails here.
    """
    path = _artifact(args, NOTE_FILE)
    try:
        with _open_artifacts(_task_dir(args)) as artifacts:
            if kept is not None:
                os.replace(kept, NOTE_FILE, src_dir_fd=artifacts, dst_dir_fd=artifacts)
            else:
                with suppress(FileNotFoundError):
                    os.unlink(NOTE_FILE, dir_fd=artifacts)
    except OSError as error:
        if kept is None:
            problem, hint = "an earlier note can't be removed", f"remove {path}"
        else:
            problem = "its note can't be put in place"
            hint = f"rename {_artifact(args, kept)} to {NOTE_FILE}"
        raise ClientError(f"{stored}, but {problem}: {error.strerror}: {hint}") from error


def _send(
    args: argparse.Namespace, payload: bytes, signature: bytes, gate_id: int, kept: str | None
) -> dict[str, object]:
    """Send the decision and return the daemon's answer, which confirms that it was stored.

    A refusal removes the note in ``kept``. If the decision may have been stored, the note stays
    and the error names it.
    """
    params = {
        "payload": payload.decode("utf-8"),
        "sig": base64.b64encode(signature).decode("ascii"),
    }
    maybe = f"the decision may have been stored: look with evalwright show {args.task_id}"
    if kept is not None:
        maybe += f", and if it was, rename its note {_artifact(args, kept)} to {NOTE_FILE}"
    with tasks.without_an_answer(maybe):
        try:
            result = tasks.call_for_task("gate.decide", args, params, _REFUSAL_HINTS)
        except NoUsableAnswerError:
            raise
        except Exception as error:
            if isinstance(error, ClientError) and error.code is not None:
                # Not one of the package's codes, so the daemon may have failed after storing it.
                what = f"the daemon answered with the error {error.message} ({error.code})"
                raise NoUsableAnswerError(what, maybe) from error
            _drop_note(args, kept)  # refused, or never sent
            raise
        expected = {"gate_id": gate_id, "task_id": args.task_id, "state": TaskState.DONE}
        answered = {name: result.get(name) for name in expected}
        if json.dumps(answered) != json.dumps(expected):  # as JSON, because in Python True == 1
            raise NoUsableAnswerError("the daemon's answer doesn't confirm the decision", maybe)
    return result


def _key_store(args: argparse.Namespace, key_id: str) -> KeyStore:
    """The store in which ``evalwright init`` made the key."""
    if args.platform == "darwin":
        return MacKeychainKeyStore(key_id, args.tty)
    return LinuxFileKeyStore(args.home, args.tty)


def _task_dir(args: argparse.Namespace) -> Path:
    return args.home / "tasks" / str(args.task_id)


def _artifact(args: argparse.Namespace, name: str) -> Path:
    return _task_dir(args) / "artifacts" / name


def _invalid_state(args: argparse.Namespace, problem: str, hint: str) -> EvalwrightError:
    message = f"task {args.task_id}: {problem}"
    return EvalwrightError(ErrorCode.INVALID_STATE, message, {"hint": hint})
