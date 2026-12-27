"""Who is at the other end of a Unix socket: the peer's UID, as the kernel reports it.

A reader takes a connected ``AF_UNIX`` stream socket and returns a UID or raises ``OSError``. What
to do with a foreign UID, or with the error, is the server's job.
"""

import socket
import struct
import sys

# Python's socket module has only the running platform's names, so each has a fallback.
SO_PEERCRED: int = getattr(socket, "SO_PEERCRED", 17)
SOL_LOCAL: int = getattr(socket, "SOL_LOCAL", 0)
LOCAL_PEERCRED: int = getattr(socket, "LOCAL_PEERCRED", 1)
XUCRED_VERSION = 0

_UCRED = struct.Struct("iII")  # pid, uid, gid
_XUCRED = struct.Struct("IIh16I")  # cr_version, cr_uid, cr_ngroups, cr_groups[16]
_NO_UID = 0xFFFF_FFFF  # (uid_t)-1, which Linux reports for a socket that has no peer


def linux_peer_uid(sock: socket.socket) -> int:
    """The peer's UID from ``SO_PEERCRED``. Raises ``OSError`` if it can't be read."""
    _pid, uid, _gid = _read(sock, socket.SOL_SOCKET, SO_PEERCRED, _UCRED)
    if uid == _NO_UID:
        raise OSError("SO_PEERCRED: the socket has no peer")
    return uid


def macos_peer_uid(sock: socket.socket) -> int:
    """The peer's UID from ``LOCAL_PEERCRED``. Raises ``OSError`` if it can't be read."""
    version, uid, *_groups = _read(sock, SOL_LOCAL, LOCAL_PEERCRED, _XUCRED)
    if version != XUCRED_VERSION:
        raise OSError(f"LOCAL_PEERCRED: unknown xucred version {version}")
    return uid


def peer_uid(sock: socket.socket) -> int:
    """The peer's UID on this platform: the server's default credential reader."""
    if sys.platform == "linux":
        return linux_peer_uid(sock)
    if sys.platform == "darwin":
        return macos_peer_uid(sock)
    raise OSError(f"no peer credentials on platform {sys.platform}")


def _read(sock: socket.socket, level: int, option: int, layout: struct.Struct) -> tuple[int, ...]:
    raw = sock.getsockopt(level, option, layout.size)
    if len(raw) < layout.size:
        raise OSError(f"peer credentials: got {len(raw)} bytes, expected {layout.size}")
    return layout.unpack(raw)
