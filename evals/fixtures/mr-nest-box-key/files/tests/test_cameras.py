import pytest

from src.cameras import camera_key, key_hint, send_picture
from src.grants import Keys


def test_a_camera_can_send_a_picture():
    keys, album = Keys(), []
    send_picture(keys, camera_key(keys, 7), b"a wren", album)
    assert album == [("nest box 7", b"a wren")]


def test_an_unknown_key_is_refused():
    album = []
    with pytest.raises(PermissionError):
        send_picture(Keys(), "0" * 32, b"a wren", album)
    assert album == []


def test_the_hint_is_the_start_of_the_key():
    assert key_hint("abcd" + "0" * 28) == "abcd"
