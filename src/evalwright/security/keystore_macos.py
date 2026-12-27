"""The macOS key store: the private key in a login keychain item that trusts no application.

SPEC.md#signed-actions sets the item's access: every read of the key raises the OS dialog.
"""

import base64
import os
import subprocess
from collections.abc import Callable

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.security import signing
from evalwright.security.keystore import KeyStoreError
from evalwright.security.tty import NoTerminalError, Tty

SERVICE = "evalwright"  # the item's service. Its account is the key ID.

_SECURITY = "/usr/bin/security"
_KEYCHAIN = "login.keychain-db"
_NOT_FOUND = 44  # the exit code of ``security`` for an item that isn't there
_SEED_BYTES = 32

# Runs a program, given as an argument list, with the given stdin.
type Runner = Callable[[list[str], bytes], subprocess.CompletedProcess[bytes]]


def run_security(argv: list[str], stdin: bytes) -> subprocess.CompletedProcess[bytes]:
    """Run ``argv`` without a shell. Its output is captured, since it may hold the key."""
    return subprocess.run(argv, input=stdin, capture_output=True, check=False)


class MacKeychainKeyStore:
    """An Ed25519 key in the login keychain, found by its ``key_id``, which config keeps.

    With an empty ``key_id`` there is no key yet. ``public_key`` reads the item, which raises the
    dialog, unless this instance has made or already read the key. ``rand(n)`` returns n random
    bytes.

    An error never quotes the output of ``security``, only its exit code. Python can't wipe
    memory: the private key is dropped, in that no reference to it outlives the call that used it.
    """

    def __init__(
        self,
        key_id: str,
        tty: Tty,
        *,
        run: Runner = run_security,
        rand: Callable[[int], bytes] = os.urandom,
    ) -> None:
        self._key_id = key_id
        self._tty = tty
        self._run = run
        self._rand = rand
        self._public_key: str | None = None

    def exists(self) -> bool:
        return bool(self._key_id) and self._has_item(self._key_id)

    def create(self) -> str:
        self._require_terminal()
        if self.exists():
            raise EvalwrightError(
                ErrorCode.INVALID_STATE,
                f"the keychain already has the signing key {self._key_id}: "
                "delete that item to make a new key",
            )
        private = Ed25519PrivateKey.from_private_bytes(self._rand(_SEED_BYTES))
        public_raw = private.public_key().public_bytes_raw()
        key_id = signing.key_id(public_raw)
        self._add_item(key_id, private.private_bytes_raw().hex())
        self._key_id = key_id
        self._public_key = _config_form(public_raw)
        return self._public_key

    def public_key(self) -> str:
        if self._public_key is None:
            self._public_key = _config_form(self._read().public_key().public_bytes_raw())
        return self._public_key

    def sign(self, payload: bytes) -> bytes:
        return self._read().sign(payload)

    def delete(self) -> None:
        """Delete the key's item, for a caller that can't keep a key it has just made."""
        done = self._run([_SECURITY, "delete-generic-password", *_item(self._key_id)], b"")
        if done.returncode != 0:
            raise KeyStoreError(
                f"cannot delete the unused signing key {self._key_id} from the keychain (security "
                f"exited {done.returncode}): delete that item in Keychain Access"
            )
        self._key_id, self._public_key = "", None

    def _require_terminal(self) -> None:
        if not self._tty.is_interactive():
            raise NoTerminalError

    def _has_item(self, key_id: str) -> bool:
        # Without -w this reads the item's attributes only, which raises no dialog.
        done = self._run([_SECURITY, "find-generic-password", *_item(key_id)], b"")
        if done.returncode not in (0, _NOT_FOUND):
            # Not the same as no key: taking it for that would replace a key that is there.
            raise KeyStoreError(
                f"cannot look up the signing key in the keychain (security exited "
                f"{done.returncode}): unlock the login keychain, then try again"
            )
        return done.returncode == 0

    def _add_item(self, key_id: str, secret: str) -> None:
        # The command goes in on stdin: any process can see another's arguments. No value here
        # needs quoting, as each is hex or a constant. -T "" is the empty trusted-app list.
        command = f'add-generic-password -s {SERVICE} -a {key_id} -T "" -w {secret} {_KEYCHAIN}\n'
        done = self._run([_SECURITY, "-i"], command.encode("ascii"))
        if done.returncode != 0:
            raise KeyStoreError(
                f"no signing key made, the keychain refused it (security exited "
                f"{done.returncode}): unlock the login keychain, then try again"
            )
        # The exit code of -i is that of a session, so check that its one command worked.
        if not self._has_item(key_id):
            raise KeyStoreError(
                "no signing key made, the keychain did not store it: "
                "unlock the login keychain, then try again"
            )

    def _read(self) -> Ed25519PrivateKey:
        self._require_terminal()
        if not self._key_id:
            raise EvalwrightError(ErrorCode.NOT_FOUND, "no signing key yet: make one first")
        done = self._run([_SECURITY, "find-generic-password", "-w", *_item(self._key_id)], b"")
        if done.returncode == _NOT_FOUND:
            raise EvalwrightError(
                ErrorCode.NOT_FOUND,
                f"the keychain has no signing key {self._key_id}: make one first",
            )
        if done.returncode != 0:
            raise KeyStoreError(
                f"the keychain did not give the signing key (security exited {done.returncode}): "
                "try again and choose Allow in the dialog"
            )
        try:
            private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(done.stdout.decode()))
            is_the_key = signing.key_id(private.public_key().public_bytes_raw()) == self._key_id
        except ValueError:  # not text, not hex, or not 32 bytes
            is_the_key = False
        if not is_the_key:
            raise KeyStoreError(
                f"the keychain item {self._key_id} does not hold that signing key: "
                "delete it, then make a new key"
            )
        return private


def _item(key_id: str) -> list[str]:
    """The arguments that select the key's item."""
    return ["-s", SERVICE, "-a", key_id, _KEYCHAIN]


def _config_form(public_raw: bytes) -> str:
    return "ed25519:" + base64.b64encode(public_raw).decode("ascii")
