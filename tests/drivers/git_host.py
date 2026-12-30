"""Stand-ins for ``ssh`` and ``git`` and the hosts behind them, for tests of the drivers.

``GitHost`` puts a small ``ssh`` script first on ``PATH``. It never opens a connection: it
serves bare repositories from a temporary folder. What it does is set through files, because
the environment of the commands under test holds nothing a test could add.

It answers for one host name. Asked for any other, it fails as ``ssh`` does when nothing answers.

``HttpsHost`` does the same for github.com with a ``git`` script, which runs the real git and has
it read from that folder instead.
"""

import os
import shlex
import shutil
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

# Each `ls-remote` and each `fetch` is an ask. `wait` and `exit` hold the number of the first ask
# that they are for, and `exit` the code too. The working folder is git's, so it isn't changed.
_GIT_SCRIPT = """#!/bin/sh
folder={folder}
n=1
while ! mkdir "$folder/calls/$n" 2>/dev/null; do n=$((n + 1)); done
printf '%s\\n' "$@" >"$folder/calls/$n/args"
env >"$folder/calls/$n/env"
ask=0
for arg; do
  case $arg in ls-remote | fetch) ask=1 ;; esac
done
if [ $ask = 1 ]; then
  while ! mkdir "$folder/asks/$ask" 2>/dev/null; do ask=$((ask + 1)); done
  if [ -e "$folder/wait" ] && [ $ask -ge "$(cat "$folder/wait")" ]; then
    exec 3>"$folder/alive"
    echo waiting >&3
    read -r _ <"$folder/gate"
    exec 3>&-
  fi
  if [ -e "$folder/exit" ]; then
    read -r first code <"$folder/exit"
    if [ $ask -ge "$first" ]; then exit "$code"; fi
  fi
fi
if [ ! -e "$folder/strict" ]; then
  GIT_ALLOW_PROTOCOL=$GIT_ALLOW_PROTOCOL:file
  export GIT_ALLOW_PROTOCOL
fi
exec {git} -c "url.file://$folder/repos/.insteadOf=https://github.com/" "$@" \\
  2>"$folder/calls/$n/stderr"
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


class _Host:
    """A stand-in, its repositories and the environment that finds it."""

    def __init__(self, folder: Path, program: str, script: str) -> None:
        self._folder = folder
        self._real_git = shutil.which("git")
        self.bin = folder / "bin"
        self.home = folder / "home"
        for path in (self.bin, self.home, folder / "calls", folder / "repos"):
            path.mkdir(parents=True)
        self.gate = folder / "gate"  # a FIFO that nothing opens for writing
        os.mkfifo(self.gate)
        os.mkfifo(folder / "alive")
        stand_in = self.bin / program
        names = {"folder": shlex.quote(str(folder)), "git": shlex.quote(self._real_git)}
        stand_in.write_text(script.format(**names), encoding="utf-8")
        stand_in.chmod(0o755)
        self.environ = {
            "PATH": f"{self.bin}:{os.environ.get('PATH', os.defpath)}",
            "HOME": str(self.home),
        }

    # Repositories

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
            [self._real_git, f"--git-dir={repo}", *args], env=env, input=stdin, capture_output=True
        )
        assert done.returncode == 0, done.stderr
        return done.stdout.decode().strip()

    # A stand-in that waits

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


class GitHost(_Host):
    """A GitLab host, with the stand-in for ``ssh``."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder, "ssh", _SCRIPT)
        self.serve_as(HOST)

    def url(self, project: str) -> str:
        return f"ssh://git@{HOST}/{project}.git"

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


class HttpsHost(_Host):
    """github.com, with the stand-in for ``git``. An ask is an ``ls-remote`` or a ``fetch``."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder, "git", _GIT_SCRIPT)
        (folder / "asks").mkdir()

    def url(self, project: str) -> str:
        return f"https://github.com/{project}.git"

    def repository(self, project: str) -> Path:
        """Like the other one's. As GitHub does, it serves commits by SHA and without files."""
        is_new = not (self._folder / "repos" / f"{project}.git").exists()
        path = super().repository(project)
        if is_new:
            with open(path / "config", "a", encoding="ascii") as config:
                config.write("[uploadpack]\n\tallowFilter = true\n\tallowAnySHA1InWant = true\n")
        return path

    def pull_request(self, project: str) -> tuple[str, str]:
        """Pull request 7, whose head is on no branch, as with a fork. Returns head and target."""
        target = self.commit(project, {"a.txt": b"one\n"})
        head = self.commit(project, {"a.txt": b"two\n"}, parents=(target,), ref="refs/pull/7/head")
        return head, target

    # What the stand-in does

    def exit_with(self, code: int, first: int = 1) -> None:
        """Exit with ``code`` instead of running git, from the ask with the number ``first`` on."""
        (self._folder / "exit").write_text(f"{first} {code}\n", encoding="ascii")

    def wait(self, first: int = 1) -> None:
        """Wait on a FIFO, until killed, from the ask ``first`` on. Needs ``once_up``."""
        (self._folder / "wait").write_text(str(first), encoding="ascii")

    def leave_the_protocols(self) -> None:
        """Don't allow git to read files. So nothing can be read from here any more."""
        (self._folder / "strict").touch()

    # What it was asked

    @property
    def asks(self) -> list[str]:
        """The command of every ask, in order."""
        return [arg for call in self.calls for arg in call.args if arg in ("ls-remote", "fetch")]

    @property
    def errors(self) -> list[str]:
        """What git printed to stderr, for each call that ran it."""
        paths = (self._folder / "calls").glob("*/stderr")
        return [
            path.read_text(encoding="utf-8")
            for path in sorted(paths, key=lambda path: int(path.parent.name))
        ]
