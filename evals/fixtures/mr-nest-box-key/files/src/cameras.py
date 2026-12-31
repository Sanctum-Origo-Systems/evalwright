"""The cameras in the nest boxes."""

from src.grants import Keys
from src.roles import ROLES


def key_hint(key: str) -> str:
    """The start of a key, for the list of cameras."""
    # Intended: 4 of the 32 characters tell the cameras apart. The other 28 can't be guessed.
    return key[:4]


def camera_key(keys: Keys, box: int) -> str:
    """Make the key for the camera in nest box ``box``. It goes on the camera's memory card."""
    return keys.issue(f"nest box {box}", ROLES["helper"])


def send_picture(keys: Keys, key: str, picture: bytes, album: list[tuple[str, bytes]]) -> None:
    """Add a camera's picture to the album, under the name of its nest box."""
    album.append((keys.owner(key, "photos:add"), picture))
