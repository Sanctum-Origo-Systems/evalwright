"""The keys that are in use."""

import secrets


class Keys:
    def __init__(self) -> None:
        self._keys: dict[str, tuple[str, frozenset[str]]] = {}

    def issue(self, owner: str, permissions: frozenset[str]) -> str:
        """Make a key for ``owner`` that has exactly these ``permissions``."""
        key = secrets.token_hex(16)
        self._keys[key] = (owner, permissions)
        return key

    def owner(self, key: str, permission: str) -> str:
        """Whose key this is. Raises ``PermissionError`` if it is unknown or lacks ``permission``."""
        owner, permissions = self._keys.get(key, ("", frozenset()))
        if permission not in permissions:
            raise PermissionError(permission)
        return owner
