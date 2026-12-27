"""Which methods each identity may call: the table of SPEC.md#identities-and-scopes."""

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Identity, IdentityKind

USER_SIGNED = "user_signed"
"""The key in ``SCOPES`` for a ``user`` whose signature was verified. It is no identity kind."""

_USER = frozenset(
    {
        "task.add",
        "task.list",
        "task.show",
        "task.cancel",
        "task.pin",
        "label.raise",
        "gate.list",
        "audit.get",
        "audit.verify",
        "clean.plan",
        "clean.run",
        "doctor.daemon",
        "eval.run",
        "eval.report",
        "daemon.ping",
    }
)

# The only copy of the table. It holds every method, built or not, so that a call outside the
# caller's scope is refused as such even before the method has a handler.
SCOPES: dict[str, frozenset[str]] = {
    IdentityKind.USER: _USER,
    USER_SIGNED: _USER | {"gate.decide", "label.lower"},
    IdentityKind.WORKER: frozenset({"worker.heartbeat", "worker.finish"}),
    IdentityKind.WORKER_BRIDGE: frozenset({"worker.report_status", "note.propose"}),
    IdentityKind.PERSONAL_AGENT: frozenset(),
}

_ATTEMPT_KINDS = frozenset({IdentityKind.WORKER, IdentityKind.WORKER_BRIDGE})


def authorize(identity: Identity, method: str, params: dict[str, object]) -> None:
    """Return if ``identity`` may make this call, else raise ``FORBIDDEN_SCOPE``.

    A worker's token is only good for its own attempt, which ``params`` must name. A ``user``
    has the signed methods only if its ``public_key`` is set, which is up to the code that
    verifies signatures: nothing in ``params`` counts as one here.

    It doesn't look at ``revoked_at``: what a revoked token may still do is up to the caller. It
    writes no audit row either: the RPC layer catches the error and writes the ``refused`` row.
    """
    if method not in _methods_of(identity) or (
        identity.kind in _ATTEMPT_KINDS and not _is_own_attempt(identity, params)
    ):
        raise EvalwrightError(ErrorCode.FORBIDDEN_SCOPE, "this identity may not make this call")


def _methods_of(identity: Identity) -> frozenset[str]:
    if identity.kind is not IdentityKind.USER:
        return SCOPES[identity.kind]
    if identity.token_hash is not None:  # a call with a token never gets the user's scope
        return frozenset()
    return SCOPES[USER_SIGNED if identity.public_key else IdentityKind.USER]


def _is_own_attempt(identity: Identity, params: dict[str, object]) -> bool:
    attempt_id = params.get("attempt_id")
    return type(attempt_id) is int and attempt_id == identity.attempt_id  # True == 1 == 1.0
