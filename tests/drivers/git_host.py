"""A stand-in for ``ssh`` and the host behind it, for tests of the GitLab driver.

``GitHost`` puts a small ``ssh`` script first on ``PATH``. It never opens a connection: it
serves bare repositories from a temporary folder. What it does is set through files, because
the environment of the commands under test holds nothing a test could add.

It answers for one host name. Asked for any other, it fails as ``ssh`` does when nothing answers.
"""

import os
import shlex
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

HOST = "gitlab.example.test"
GIT_HOST = "ssh.gitlab.example.test"  # where git is, if the website's host doesn't serve it

# The last argument is `git-upload-pack '/<project>.git'`, or `git@<host>` for a login. `alive`
# is open for writing for as long as the script or its child lives. Nothing opens `gate`, so
# reading it waits forever.
_SCRIPT = """#!/bin/sh
cd {folder} || exit 99
n=1
while ! mkdir "calls/$n" 2>/dev/null; do n=$((n + 1)); done
printf '%s\\n' "$@" >"calls/$n/args"
env >"calls/$n/env"
for arg; do
  case $arg in
    "git@$(cat serves)") ;;
    git@*)
      printf 'ssh: connect to host %s port 22: Connection timed out\\n' "${{arg#git@}}" >&2
      exit 255 ;;
  esac
done
if [ -e stderr ]; then cat stderr >&2; fi
if [ -e child ] || [ -e wait ]; then
  exec 3>alive
  if [ -e child ]; then (read -r _ <gate) & fi
  echo waiting >&3
  if [ -e wait ]; then read -r _ <gate; fi
  exec 3>&-
fi
if [ -e exit ]; then exit "$(cat exit)"; fi
for last; do :; done
case $last in
  "git-upload-pack '/"*"'") path=${{last#*\\'}}; exec git-upload-pack "repos${{path%\\'}}" ;;
  git@*) exit 0 ;;
esac
exit 98
"""

_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_AUTHOR_NAME": "Quick Fox",
    "GIT_AUTHOR_EMAIL": "fox@example.test",
    "GIT_AUTHOR_DATE": "1700000000 +0000",
    "GIT_COMMITTER_NAME": "Quick Fox",
    "GIT_COMMITTER_EMAIL": "fox@example.test",
    "GIT_COMMITTER_DATE": "1700000000 +0000",
}


@dataclass(frozen=True)
class Call:
    """One start of the stand-in."""

    args: list[str]
    env: dict[str, str]

    @property
    def host(self) -> str:
        """The host that was asked for."""
        (host,) = (arg.removeprefix("git@") for arg in self.args if arg.startswith("git@"))
        return host


class GitHost:
    """The stand-in, its repositories and the environment that finds it."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self.bin = folder / "bin"
        self.home = folder / "home"
        for path in (self.bin, self.home, folder / "calls", folder / "repos"):
            path.mkdir(parents=True)
        self.gate = folder / "gate"  # a FIFO that nothing opens for writing
        os.mkfifo(self.gate)
        os.mkfifo(folder / "alive")
        ssh = self.bin / "ssh"
        ssh.write_text(_SCRIPT.format(folder=shlex.quote(str(folder))), encoding="utf-8")
        ssh.chmod(0o755)
        self.serve_as(HOST)
        self.environ = {
            "PATH": f"{self.bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(self.home),
        }

    # Repositories

    def url(self, project: str) -> str:
        return f"ssh://git@{HOST}/{project}.git"

    def repository(self, project: str) -> Path:
        """The bare repository of ``project``, new if there is none."""
        path = self._folder / "repos" / f"{project}.git"
        if not path.exists():
            path.mkdir(parents=True)
            self._git(path, "init", "--quiet", "--bare", "--template=", "--initial-branch=main")
        return path

    def commit(
        self,
        project: str,
        files: dict[str, bytes],
        *,
        parents: tuple[str, ...] = (),
        ref: str = "refs/heads/main",
        message: str = "Change files",
    ) -> str:
        """Commit exactly ``files``, by name in the top folder, and point ``ref`` at it."""
        repo = self.repository(project)
        blobs = {
            name: self._git(repo, "hash-object", "-w", "--stdin", stdin=content)
            for name, content in files.items()
        }
        listing = "".join(f"100644 blob {sha}\t{name}\n" for name, sha in blobs.items())
        tree = self._git(repo, "mktree", stdin=listing.encode())
        onto = [arg for parent in parents for arg in ("-p", parent)]
        commit = self._git(repo, "commit-tree", tree, *onto, "-m", message)
        self._git(repo, "update-ref", ref, commit)
        return commit

    def _git(self, repo: Path, *args: str, stdin: bytes = b"") -> str:
        env = {"PATH": self.environ["PATH"], **_GIT_ENV}
        done = subprocess.run(
            ["git", f"--git-dir={repo}", *args], env=env, input=stdin, capture_output=True
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.decode().strip()

    # What the stand-in does. All but ``serve_as`` is only for the host that is served.

    def serve_as(self, name: str) -> None:
        """Answer for the host ``name`` only, instead of ``HOST``."""
        (self._folder / "serves").write_text(name, encoding="ascii")

    def exit_with(self, code: int) -> None:
        """Exit with ``code`` instead of serving."""
        (self._folder / "exit").write_text(str(code), encoding="ascii")

    def print_to_stderr(self, text: str) -> None:
        """Print ``text`` to stderr first."""
        (self._folder / "stderr").write_text(text, encoding="utf-8")

    def start_child(self) -> None:
        """Start a child that waits and that the stand-in leaves behind. Needs ``once_up``."""
        (self._folder / "child").touch()

    def wait(self) -> None:
        """Wait on a FIFO, until killed. Needs ``once_up``."""
        (self._folder / "wait").touch()

    @contextmanager
    def once_up(self, action: Callable[[], object] = lambda: None) -> Iterator[None]:
        """Call ``action`` in another thread once the stand-in, and its child, are there.

        Leaving returns when both are dead, and blocks if they don't die: use ``no_hang``.
        """
        errors: list[BaseException] = []

        def follow() -> None:
            with open(self._folder / "alive", "rb") as alive:
                alive.readline()
                try:
                    action()
                except BaseException as error:
                    errors.append(error)
                alive.read()

        thread = threading.Thread(target=follow, daemon=True)
        thread.start()
        yield
        thread.join()
        assert errors == []

    # What it was asked

    @property
    def calls(self) -> list[Call]:
        """Every start of the stand-in, in order."""
        folders = sorted((self._folder / "calls").iterdir(), key=lambda path: int(path.name))
        return [
            Call(
                (folder / "args").read_text(encoding="utf-8").splitlines(),
                dict(
                    line.split("=", 1)
                    for line in (folder / "env").read_text(encoding="utf-8").splitlines()
                ),
            )
            for folder in folders
        ]
