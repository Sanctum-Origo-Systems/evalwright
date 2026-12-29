"""The fingerprint of the installed package, and the daemon's watch over it (FR-5a)."""

import shutil

import pytest

from evalwright.daemon.installation import PACKAGE, InstallationWatch, fingerprint

LINE = "evalwright: evalwright was updated: restart the daemon to run more tasks\n"


@pytest.fixture
def package(tmp_path):
    folder = tmp_path / "package"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.py").write_bytes(b"one")
    (folder / "b.sql").write_bytes(b"two")
    (folder / "sub/c.py").write_bytes(b"three")
    return folder


def _change_a_byte(folder):
    (folder / "sub/c.py").write_bytes(b"thref")


def _add(folder):
    (folder / "sub/d.py").touch()


def _remove(folder):
    (folder / "sub/c.py").unlink()


def _rename(folder):
    (folder / "a.py").rename(folder / "a2.py")


def _swap(folder):
    (folder / "a.py").write_bytes(b"two")
    (folder / "b.sql").write_bytes(b"one")


def test_two_copies_are_equal(package, tmp_path):
    shutil.copytree(package, tmp_path / "copy")
    assert fingerprint(package) is not None
    assert fingerprint(package) == fingerprint(tmp_path / "copy")


@pytest.mark.parametrize("change", [_change_a_byte, _add, _remove, _rename, _swap])
def test_a_changed_folder_differs(package, change):
    before = fingerprint(package)
    change(package)
    assert fingerprint(package) not in (None, before)


@pytest.mark.parametrize("parent", ["", "sub"])
def test_pycache_is_left_out(package, parent):
    before = fingerprint(package)
    cache = package / parent / "__pycache__"
    cache.mkdir()
    (cache / "a.cpython-313.pyc").write_bytes(b"code")
    assert fingerprint(package) == before


def test_a_missing_folder_has_none(package):
    assert fingerprint(package / "missing") is None


def test_a_file_that_cannot_be_read_gives_none(package):
    (package / "sub/d.py").symlink_to("missing")
    assert fingerprint(package) is None


def test_the_running_package_has_one():
    assert (PACKAGE / "daemon/installation.py").is_file()
    assert fingerprint(PACKAGE) is not None


def test_the_watch_compares_with_the_start_and_reports_each_change_once(package, capsys):
    watch = InstallationWatch(package)
    assert [watch.changed(), watch.changed()] == [False, False]
    assert capsys.readouterr() == ("", "")

    (package / "a.py").rename(package / "a2.py")
    assert [watch.changed(), watch.changed()] == [True, True]
    assert capsys.readouterr() == ("", LINE)

    (package / "a2.py").rename(package / "a.py")
    assert watch.changed() is False
    assert capsys.readouterr() == ("", "")

    package.rename(package.parent / "gone")
    assert watch.changed() is True
    assert capsys.readouterr() == ("", LINE)


def test_a_package_that_could_not_be_read_at_the_start_counts_as_changed(package):
    moved = package.rename(package.parent / "moved")
    watch = InstallationWatch(package)
    assert watch.changed() is True  # still missing: None equals nothing, not even None
    moved.rename(package)
    assert watch.changed() is True
