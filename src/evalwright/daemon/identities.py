"""Who is calling: the two tokens of each attempt, and the identity a token stands for.

SPEC.md#identities-and-scopes. Only a token's sha256 is stored. Nothing here writes an audit
row: the RPC layer catches the error of a refused token and writes the ``refused`` row.
"""

import base64
import hashlib
import hmac
import secrets
import sqlite3
from collections.abc import Callable, Collection

from evalwright.core.clock import Clock
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import Identity, IdentityKind
from evalwright.store.base import Store
from evalwright.store.repo import add_worker_identity_rows

TOKEN_BYTES = 32
_TOKEN_CHARS = 43  # the length of a token: TOKEN_BYTES in base64, without the padding

_OWNER = "user"  # the one owner there is

# The caller without a token. It has no row in ``identities``.
UNSIGNED_USER = Identity(
    id=0,
    kind=IdentityKind.USER,
    owner=_OWNER,
    task_id=None,
    attempt_id=None,
    token_hash=None,
    public_key=None,
    key_id=None,
    created_at=0,
    revoked_at=None,
)


def issue_tokens(
    store: Store,
    task_id: int,
    attempt_id: int,
    clock: Clock,
    *,
    rng: Callable[[int], bytes] = secrets.token_bytes,
) -> tuple[str, str]:
    """Make an attempt's ``(runner_token, bridge_token)`` and store their hashes.

    This is the only time the tokens can be read. ``rng(n)`` returns ``n`` random bytes; it is
    called for the runner token first. The rows are a transaction of their own: inside an open
    one, use ``issue_tokens_in``.
    """
    tokens, token_hashes = _new_pair(rng)
    store.add_worker_identities(
        owner=_OWNER,
        task_id=task_id,
        attempt_id=attempt_id,
        token_hashes=token_hashes,
        at=clock.now(),
    )
    return tokens


def issue_tokens_in(
    conn: sqlite3.Connection,
    task_id: int,
    attempt_id: int,
    *,
    at: int,
    rng: Callable[[int], bytes] = secrets.token_bytes,
) -> tuple[str, str]:
    """``issue_tokens`` as part of the caller's transaction on ``conn``, created ``at``.

    Committing is up to the caller. Raises ``RuntimeError`` if no transaction is open.
    """
    tokens, token_hashes = _new_pair(rng)
    add_worker_identity_rows(
        conn,
        owner=_OWNER,
        task_id=task_id,
        attempt_id=attempt_id,
        token_hashes=token_hashes,
        at=at,
    )
    return tokens


def resolve(store: Store, token: object) -> Identity:
    """The identity of a call made with ``token``, or the unsigned ``user`` if it is None.

    A revoked token still resolves, with ``revoked_at`` set: what it may do is up to the caller.
    Raises ``BAD_TOKEN`` for a string that was never issued, for a value of any other type and
    for a token whose row is damaged. A database error is none of these and propagates.
    """
    if token is None:
        return UNSIGNED_USER
    if not isinstance(token, str):
        raise EvalwrightError(ErrorCode.BAD_TOKEN, "the token is not a string")
    token_hash = _hash(token)
    try:
        identity = store.identity_by_token_hash(token_hash)
    except ValueError as error:  # the row's kind is not an IdentityKind
        raise EvalwrightError(ErrorCode.BAD_TOKEN, "unknown token") from error
    if identity is None or not hmac.compare_digest(identity.token_hash, token_hash):
        raise EvalwrightError(ErrorCode.BAD_TOKEN, "unknown token")
    return identity


def find_tokens(text: str, token_hashes: Collection[str]) -> set[str]:
    """The tokens in ``text`` whose hash is in ``token_hashes``, wherever in it they start.

    It makes about one hash per character, so it is only for a short text.
    """
    starts = range(len(text) - _TOKEN_CHARS + 1)
    candidates = {text[start : start + _TOKEN_CHARS] for start in starts}
    return {candidate for candidate in candidates if _hash(candidate) in token_hashes}


def revoke_attempt(store: Store, attempt_id: int, clock: Clock) -> None:
    """Revoke both tokens of an attempt. One that is already revoked keeps its first time."""
    store.revoke_identities(attempt_id, at=clock.now())


def _new_pair(
    rng: Callable[[int], bytes],
) -> tuple[tuple[str, str], dict[IdentityKind, str]]:
    """A new ``(runner_token, bridge_token)``, and the hash to store for each."""
    runner_token, bridge_token = _new_token(rng), _new_token(rng)
    token_hashes = {
        IdentityKind.WORKER: _hash(runner_token),
        IdentityKind.WORKER_BRIDGE: _hash(bridge_token),
    }
    return (runner_token, bridge_token), token_hashes


def _new_token(rng: Callable[[int], bytes]) -> str:
    """URL-safe base64 without its padding, like ``secrets.token_urlsafe``."""
    return base64.urlsafe_b64encode(rng(TOKEN_BYTES)).rstrip(b"=").decode("ascii")


def _hash(token: str) -> str:
    # A JSON string may hold a lone surrogate, which plain UTF-8 can't encode.
    return hashlib.sha256(token.encode("utf-8", "surrogatepass")).hexdigest()
