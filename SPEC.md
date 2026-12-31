# evalwright specification

The contracts every builder works to. Issues cite sections with `Spec: SPEC.md#<section>` lines
instead of pasting text, so each section stands alone. Changing a contract is its own pull
request, made by hand and reviewed by the owner, never a side effect of a feature.

Version 1, Phase 1. Section names are stable: rename one only together with every issue that
cites it.

## Scope and rules

evalwright is a local agent runtime. The user queues a task from the terminal. One worker runs it
with an existing agent harness (Claude Code in headless mode), confined to the task's own folder.
The draft waits at a gate only the user can decide. evalwright never posts, pushes or sends
anything.

Rules that hold everywhere:

- **Deterministic core.** A daemon is the control plane: queue, leases, preflight, labels, gates,
  audit, retention. No model decides state.
- **Local only.** One SQLite file holds metadata. Content stays in task folders. The only door is
  JSON-RPC on a Unix socket. No network listener of any kind. No Docker, no admin rights.
- **Signed user actions.** A gate decision or a label lowering counts only with an Ed25519
  signature from the user's key.
- **Workers have no network tools.** Plain-code source drivers fetch inputs before the harness
  starts. Labels come from the source; unknown is `private`.
- **Evals from day one.** Fixture tasks are graded by plain code outside the harness, from
  runner-owned evidence. The harness's own claims are never read.
- **Fictitious data only** in the repo: no real people, companies, employers, hosts or messages.
  Machine-specific hosts, paths and endpoints live in the untracked `config.local.yaml`.
- **A check that can't run is a failure**, never a pass. The same holds for a grader and for a
  trajectory that can't be built.

Platforms: Ubuntu 24.04 and macOS 14 or later, Python 3.13, SQLite 3.37 or later, installed with
`uv tool install` in user space. The first machine is Ubuntu with a subscription login to the
harness. The second is a managed macOS machine that reaches models through a cloud model
provider; it is proven at the end of Phase 2 and in Phase 4.

## Requirements index

Each FR is 1 to 3 issues of at most 3 points. Phase 1 is built by hand; AutoLoop builds from
Phase 2 on. Sec marks security work, labelled `needs-owner-review`.

| FR | What | Phase |
|---|---|---|
| FR-0 | Package, `evalwright version`, `verify.sh`, CI, test guard | 1 |
| FR-1 | Core types and protocols with fakes | 2 |
| FR-2 | Config, signing key, `evalwright init` (Sec, key part) | 2, 4 (`service`) |
| FR-3 | `evalwright doctor` | 2 (base), 3 (rest) |
| FR-4 | SQLite store and migrations | 2 |
| FR-5 | Queue, leases, retries, one worker, `finalize()` | 2 |
| FR-6 | Daemon, JSON-RPC API, identities, worker MCP bridge (Sec) | 2 |
| FR-7 | Task folders, retention sweep, `clean`, `pin` | 3 |
| FR-8 | Claude Code adapter, self-test, trajectory (Sec) | 2 |
| FR-9 | Source drivers (`fixture` first) and preflight | 2 (`fixture`), 3 |
| FR-10 | Labels and endpoint policy (Sec) | 3 |
| FR-11 | Task class: research and plan | 3 |
| FR-12 | Task class: MR review, draft only | 3 |
| FR-13 | `add`, `status`, `show`, `cancel` | 2 |
| FR-14 | Gates and signed decisions (Sec) | 2 (core), 3 |
| FR-15 | Append-only audit log (Sec) | 3 |
| FR-16 | Acceptance runs on both machines (manual) | 4 |
| FR-17 | Notes table (deferred, only if the owner asks) | - |
| FR-18 | Evals: fixtures, graders, trajectories, `evalwright eval` | 2 (first slice), 3 |
| FR-19 | `evalwright reset` for testing | 2 |

## Layout and dependencies

One package, `evalwright`, under `src/`. Tests mirror it under `tests/`.

```
src/evalwright/
  core/       types.py, states.py, errors.py, clock.py (Clock, FakeClock), ids.py
  config/     defaults.yaml, schema.py, load.py
  store/      db.py, migrations/, repo.py
  daemon/     server.py, rpc.py, scheduler.py, leases.py, preflight.py
  security/   signing.py, keystore.py (KeyStore, FakeKeyStore), keystore_macos.py,
              keystore_linux.py, labels.py, tty.py, redact.py, secrets.py
  worker/     runner.py, folders.py, env.py
  adapters/   base.py (Harness), claude_code.py, fake.py, claude_settings.json.tmpl
  drivers/    base.py (SourceDriver), registry.py, fixture.py, github.py, gitlab.py, fake.py
  classes/    loader.py (the classes with their prompts), checks.py
  retention/  plan.py (pure), sweep.py
  audit/      log.py, verify.py
  mcp/        worker_server.py (stdio MCP, stdlib only)
  platform/   launchd.py, systemd.py, templates/ (Phase 4 only)
  doctor/     checks.py
  reset/      plan.py (pure), run.py
  cli/        main.py, one module per command group
evals/        fixtures/, graders.py, baseline.json (protected)
tests/        fixtures/streams/ (protected), mirrors src/
```

Rules:

- `core` imports nothing else in the package.
- A protocol lives in a `base.py` (or `core`, or `security/keystore.py`) with its fake next to it.
  Every fake passes the same contract test as the real implementation.
- **Runtime dependencies:** the standard library, `cryptography` (Ed25519 and AES-GCM) and
  `PyYAML` (`safe_load` only). Nothing else without a change to this section.
- **Dev dependencies:** pytest, ruff.
- **No system packages** beyond git, OpenSSH's `ssh`, `gh` or `glab`, the harness, and the harness
  sandbox's own documented prerequisites (decided): on Linux, bubblewrap and socat for Claude Code's
  sandbox.
  Doctor checks them; see [Sandbox and parsed-only classes](#sandbox-and-parsed-only-classes).

**Secret scanning at run time (decided).** The `no_secrets` grader and `redact.py` share one
scanner, `security/secrets.py`, written in the standard library: a list of known token shapes
(regular expressions) plus the values of the configured secret environment variable names.
gitleaks is not a runtime dependency: a managed machine may not allow it, and the runtime must
install with `uv tool install` alone. gitleaks stays in CI, where it scans the repo's full
history. Every planted fake key in a fixture uses a shape on the scanner's list, and a test proves
the scanner finds it.

## Versions and the CLI

- `evalwright.__version__`: the package version, from the installed metadata.
- `API_VERSION = 1`: every API response carries `"api": 1`. A client with another API version
  gets `SCHEMA_MISMATCH`.
- `SCHEMA_VERSION`: the database schema the package expects, the number of its newest migration.
- `evalwright version` prints `evalwright <version> (api <n>, schema <n>)`, or with `--json`
  `{"version": ..., "api": ..., "schema_version": ...}`.

The command is `evalwright` only; there is no short alias. Global flags `--json`, `--home <path>`
and `--debug` are accepted before or after the command name. Output fits in 100 columns. Every
failure is one line, what failed then a fix hint, with no stack trace unless `--debug`. Commands
never print artifact content or a secret.

| Exit | Meaning |
|---|---|
| 0 | OK |
| 1 | Failed (a check failed, the task failed, or an API error not listed below) |
| 2 | Usage error |
| 3 | Daemon not running, or socket missing |
| 4 | Not permitted (`FORBIDDEN_SCOPE`, `BAD_SIGNATURE`, `REPLAY`, `STALE_SIGNATURE`) |
| 5 | Signing or confirming needs a terminal: stdin is not a TTY |
| 6 | Not found |
| 7 | Invalid state |

Commands, with the FR that builds each: `init` (FR-2), `daemon --foreground` (FR-6),
`add research|plan "<text>"` and `add mr <url> [--target <branch>] [--about <file>]` (FR-11, FR-12,
FR-13), `status`, `show <id>`,
`cancel <id>` (FR-13), `gates`, `accept <id> [--edited] [--note]`, `reject <id> [--note]`
(FR-14; `<id>` is always a task ID, and the CLI finds the task's gate), `label <id> <label>`
(FR-10), `pin`/`unpin <id>`, `clean [--dry-run]` (FR-7), `audit <id>`, `audit --verify` (FR-15),
`doctor [--live [--endpoint <id>]] [--only <check>]` (FR-3), `reset` (FR-19), `eval` (FR-18),
`version` (FR-0),
internal `mcp worker` (FR-6), `hook <event>` and `launch` (FR-8), and in Phase 4 `service install|remove`
(FR-2).

**`--about <file>`** gives a review the title and description of its merge request, copied by the
user; `-` reads them from stdin. The CLI sends them as the `text` of `task.add`, and the daemon
writes that to the task's `spec.md`. They are 1 to 20,000 characters of UTF-8 and not only white
space. Anything else is a usage error that quotes nothing of the file, and no task is added. Like
the diff, they are someone else's text and no proof: the prompt names the file and holds none of it.
After a line `Background:` the user may add what the change itself doesn't show, such as earlier
fixes or known risks. The prompt asks the model to use that only to decide where to look closely: it
is not what the change is for, it excuses no problem, and no comment quotes it. The runner can't
check the last one, so nothing belongs there that the author of the change must not see.

## Error codes

Fixed. Tests assert codes and exit codes, never message text. JSON-RPC's own codes also apply:
`-32700` parse error, `-32600` invalid request, `-32601` method not found, `-32602` invalid
params. `error.data` may hold `{check, hint}`, never content or secrets.

| Code | Name | Meaning |
|---|---|---|
| 1001 | `FORBIDDEN_SCOPE` | The identity may not call this method, or not for this task |
| 1002 | `BAD_TOKEN` | Unknown or revoked worker token |
| 1003 | `BAD_SIGNATURE` | Signature invalid, or made by another key |
| 1004 | `REPLAY` | Nonce already used |
| 1005 | `STALE_SIGNATURE` | Payload time more than 300 s from now |
| 1006 | `NOT_FOUND` | No such task, gate or attempt |
| 1007 | `INVALID_STATE` | The transition isn't allowed from the current state |
| 1008 | `LEASE_LOST` | The attempt no longer holds its lease |
| 1009 | `LABEL_BLOCKED` | No endpoint allows this label (expected for every `private` task in the MVP) |
| 1010 | `PREFLIGHT_FAILED` | A preflight check failed; `data.check` names it |
| 1011 | `TAMPERED` | A stored signed row that names the configured key fails verification |
| 1012 | `SELFTEST_REQUIRED` | No passing self-test for the endpoint as configured, harness version and policy hash |
| 1013 | `SCHEMA_MISMATCH` | API or database schema version not supported, or SQLite older than 3.37 |
| 1014 | `TOO_LARGE` | Request over 1 MB |
| 1016 | `TRAJECTORY_INCOMPLETE` | A required event is missing or the stream didn't parse; the attempt fails |
| 1017 | `EVAL_REGRESSION` | A metric fell below its baseline beyond tolerance; `data.check` names it |
| 1018 | `EVIDENCE_MISSING` | An evidence file is missing, changed, unsafe or unlisted at finish |
| 1019 | `SANDBOX_OFF` | The harness reported its sandbox off for a class that needs it; a failing self-test row is added for that key |

Code 1015 is reserved for a later budget error.

## Core types and protocols

FR-1. Types are frozen dataclasses in `core/types.py`; their fields are the columns of the matching
table in [Store schema](#store-schema), then those that later migrations add: `Task` (tasks),
`Attempt` (attempts), `Lease` (leases), `Gate` (gates), `Decision` (approvals), `Label` (labels),
`Identity` (identities), `AuditEvent` (audit). Times are integer Unix seconds. IDs are integers,
except `Attempt.uid`, a ULID. Labels, states and outcomes are `StrEnum`s whose values are exactly
the strings in the schema's `CHECK` lists.

Protocols, each with a fake that passes the same contract test:

```python
class Clock(Protocol):
    def now(self) -> int: ...  # Unix seconds
    def monotonic_ms(self) -> int: ...


# FakeClock(start: int) adds advance(seconds: int). Tests never sleep.


class KeyStore(Protocol):
    def exists(self) -> bool: ...
    def create(self) -> str: ...  # makes the key pair; returns "ed25519:<base64>"
    def public_key(self) -> str: ...
    def sign(self, payload: bytes) -> bytes:
        ...  # reads the private key behind the OS prompt
        # or passphrase, signs, drops it from memory


class Store(Protocol):
    def transition(
        self,
        task_id: int,
        expected: TaskState,
        new: TaskState,
        *,
        actor: str,
        action: str,
        meta: dict,
    ) -> None:
        ...
        # one transaction: UPDATE ... WHERE state = expected, plus its audit row;
        # zero rows updated raises INVALID_STATE

    # Further queries are added by the FR that needs them, each with its fake.


class SourceDriver(Protocol):
    def handles(self, url: str) -> bool: ...
    def canonical(self, url: str) -> str: ...  # one spelling per source; raises if not handled
    def check_login(self, host: str) -> Check: ...
    def probe(self, url: str) -> Check: ...  # reads the exact PR or MR
    def visibility(self, url: str) -> Literal["public", "private", "unknown"]: ...
    def fetch(self, url: str, dest: Path) -> FetchResult: ...  # meta.json, diff.patch, files/
```

`Harness` is in [Harness adapter contract](#harness-adapter-contract). `Check` is
`(ok: bool, name: str, hint: str)`.

## Source drivers

FR-9. A driver reads one PR or MR and writes it into the task's `work/` before the harness starts. It
is plain code, it only reads, and it is the only part that talks to a source host.

- **Which driver.** `drivers/registry.py` lists them; the first whose `handles(url)` is true serves
  the task. None is `-32602` at `task.add`, and no task is created. `handles` does no I/O.
- **One name per source.** `canonical(url)` is the one spelling of a URL the driver handles; its own
  result comes back unchanged. It is stored as `tasks.source` and `tasks.source_key`, and is the
  `source` in `meta.json`. For the `fixture` driver it is the URL itself.
- **Preflight order:** the class loads, an endpoint allows the label (`LABEL_BLOCKED`), its
  self-test passed (`SELFTEST_REQUIRED`), `source_login` (`check_login`), `source_probe` (`probe`),
  `fetch_source` (`fetch`), `no_git_in_work`, `earlier_review`. So preflight requests nothing for a
  task that can't run.
- **`fetch_source`** first empties `work/` without following links: a retry, or a daemon that died
  during a fetch, leaves files there.
- **What counts as a git repository,** for `no_git_in_work` and for a snapshot: an entry named
  `.git`, and a folder that holds `HEAD` and also `commondir`, or `HEAD` and both `objects` and
  `refs`, for which the hint is "the change holds a git repository made of ordinary files". Letter
  case is ignored. All these names are compared without the characters that HFS+ ignores: U+200C to
  U+200F, U+202A to U+202E, U+206A to U+206F and U+FEFF.
- **`earlier_review`** looks for an earlier accepted review of the same merge request. It always
  writes `work/earlier_review.json`, with comments as in [review.v1](#reviewv1-and-expectedjson):
  `{"schema": "earlier_review.v1", "task_id": 3, "comments": [...]}`. If there is no such review,
  `task_id` is null and `comments` is empty, and the check passes.
  - It is the newest earlier task with the same `source_key` and class that is `done` and not
    purged, with an intact decision that is `accepted` or `edited`. Its `artifacts/review.json` is
    valid and has the signed hash. A task that isn't like that is passed over for the next older
    one. Looking changes nothing: no gate is reopened.
  - A task whose label is higher than the new task's is passed over too, because the endpoint was
    chosen for the new task's label. That label isn't raised for it. The daemon's log says so, with
    the two task IDs and nothing else of either task.
  - Another `?target=` is another source. A task of an eval run gets no earlier review and is never
    used as one.
- **Failures** are `PREFLIGHT_FAILED`. `data.check` is the name the driver gives, such as
  `diff_empty`, or else the preflight check's. `tasks.fail_reason` holds that name, then `: ` and
  the hint, so that `status` and `show` can print it. A failed fetch may leave files in `work/`: the
  task has ended, and retention deletes them with the rest.

A driver for a real host also keeps these rules:

- It serves only the hosts its config key lists, each compared whole, ignoring case. An empty list
  serves none.
- `meta.json`, `diff.patch` and `files/` show one head commit. A diff is complete or refused, never
  cut: over 1,000 files or 5 MiB is `diff_too_large`, no change at all is `diff_empty`.
- `files/` holds plain files and folders with the bytes git stores. A symlink becomes a regular file
  that holds the link's target, a submodule an empty folder, and a Git LFS file stays a pointer. A
  path that isn't UTF-8, is absolute, has a `..` or `.git` part, or names the same file on this disk
  as another path is `snapshot_unsafe`. So is, before anything is written, a folder that holds a git
  repository made of ordinary files. Over 250,000 files or 1 GiB is `snapshot_too_large`.
- `changed` is the sorted new path of every changed file that isn't deleted.
- No message, hint, log or audit row holds text or a file path from the source, or what the host
  answered.
- Everything it writes is someone else's text. The prompt names the files and holds none of it.

## GitLab driver

FR-9. Reads merge requests with git over SSH, for the hosts in `drivers.gitlab.hosts`. It works for a
GitLab host behind single sign-on that is reachable by git over SSH with a short-lived certificate.
Every rule in [Source drivers](#source-drivers) applies. Reading through GitLab's API is later work;
until then `drivers.gitlab.cli` isn't used.

- **URL:** `https://<host>/<group>[/<subgroup>...]/<project>/-/merge_requests/<number>`, no port or
  user info. Path parts are ASCII letters, digits, `_`, `-` and `.`, don't start with `-` and aren't
  `.` or `..`. The number has 1 to 10 digits and no leading zero. What follows it from a `/`, `?` or
  `#` is dropped, except the query's `target`. The canonical form has the host in lower case.
- **Target branch.** Git can't tell which branch a merge request targets. `add mr <url> --target
  <branch>` names it: the CLI replaces the URL's query and fragment with `?target=<branch>`. A
  branch is 1 to 200 ASCII letters, digits, `_`, `-`, `.` and `/`; a URL with any other target, or
  with two, isn't handled. Without one, the project's default branch is used. `source_probe` passes
  when the head and the target exist. A wrong target gives a wrong diff, so the review names its
  target.
- **Diff.** `git diff --find-renames <base> <head>`, where `<base>` is the first answer of
  `git merge-base <target> <head>`, in that order: after merges both ways there can be several. None
  is `no_merge_base`. A file git takes for binary is one line without content.
- **Refs.** The head is `refs/merge-requests/<number>/head` in the target project, for forks too.
  GitLab deletes it 14 days after a close or merge; then `source_probe` fails. `/merge` isn't used:
  it can be missing or out of date. After a merge commit there is nothing left to compare:
  `diff_empty`. `git ls-remote` also lists refs that only end in the name asked for, such as a
  branch called `refs/heads/main`: only a ref whose whole name is equal counts.
- **What git doesn't give.** `meta.json` has `title` `""`, `body` the messages of the commits that
  the head has and the target hasn't (oldest first, the first 20,000 characters), `base` the target
  branch and `head` the head commit's SHA. The user can give the title and description with
  `--about` ([Versions and the CLI](#versions-and-the-cli)); `meta.json` stays the same. Whether the
  merge request is a draft, open or closed is unknown and changes nothing.
- **Visibility** is always `unknown`, without a call. So the label comes from a host rule, or is
  `private`, and never `public`.
- **Commands.** Only `git` and `ssh`, from argument lists without a shell, to
  `ssh://git@<host>/<project>.git`. Refs are passed in full (`refs/heads/<branch>`), so no value can
  be read as an option. git runs `GIT_SSH_COMMAND` through a shell, so that is a constant. SSH
  settings, such as a certificate, another host name or a port, belong in the user's
  `~/.ssh/config`, which `ssh` reads itself.
- **git is confined:** `GIT_ALLOW_PROTOCOL=ssh`, `GIT_TERMINAL_PROMPT=0`, no system or user git
  config or attributes file, credential helper, hook, template, submodule, LFS filter, external diff
  or `textconv`. It never checks out and never runs `git archive`, and the project's
  `.gitattributes` has no effect: it could hide a change.
- **ssh never asks, and leaves nothing behind:** `BatchMode=yes`, `StrictHostKeyChecking=yes`,
  `UpdateHostKeys=no`, `ControlMaster=no`, `ConnectTimeout=15`, and no agent or port forwarding. An
  unknown host key fails, and one that the host announces is never added to the user's
  `known_hosts`. ssh never opens a shared connection. One that the user has already opened is still
  used.
- **One revision.** `fetch` lists the refs once. Everything after that uses the two SHAs it got,
  never a ref, so a push in between changes nothing.
- **Scratch repositories.** Two, bare, in `tasks/<id>/source.git/`, new for each fetch and deleted
  before `fetch` returns, also on failure; a leftover is deleted first. `commits` gets the history
  of both SHAs without files (`--filter=tree:0`), for the merge base and the messages. `files` gets
  only the two commits compared (`--depth 1`). In one repository git would take the files for
  present and then fetch them one by one, so `GIT_NO_LAZY_FETCH=1` is set.
- **Limits.** 30 s for login and for probe, which then fail; 300 s for a fetch (`fetch_timeout`),
  1 GiB on disk for `source.git/` and 3 GiB of memory for each command together with its child
  processes (both `fetch_too_large`). At a limit the whole process group is killed. Nothing is
  retried.
- **Login.** `source_login` runs `ssh -T git@<host>`. Exit 255 or a timeout fails it, with one line:
  sign in to the host again, then check with that command. An expired certificate ends there.
- **Credentials.** The environment is `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `TMPDIR`,
  `SSH_AUTH_SOCK` and the values above. Only the daemon's `git` and `ssh` get the agent; the worker
  and the harness never do. evalwright never reads, copies or logs a key, a certificate or what
  `ssh` prints.

## GitHub driver

FR-9. Reads pull requests of public repositories on github.com with git over HTTPS, without any login.
Every rule in [Source drivers](#source-drivers) applies. So do the rules of the
[GitLab driver](#gitlab-driver) on the target branch, the diff, what git doesn't give, how git is
confined, the one revision, the scratch repositories and the limits, except where this section
differs. `drivers.github.cli` isn't used.

- **URL:** `https://github.com/<owner>/<repo>/pull/<number>`, no port or user info. `<owner>` is 1 to
  39 ASCII letters, digits and `-` and doesn't start with `-`; `<repo>` is 1 to 100 ASCII letters,
  digits, `_`, `-` and `.`, but not `.`, `..` or a name that ends in `.git`. The number and what
  follows it are as for GitLab, `?target=<branch>` included. GitHub ignores letter case, so the
  canonical form is in lower case, except the target.
- **Commands.** Only `git`, from argument lists without a shell and with refs passed in full, to
  `https://github.com/<owner>/<repo>.git`.
- **Only github.com.** Any other entry in `drivers.github.hosts` is a config error: that anybody can
  read a repository proves "public" only on a host that everybody can reach.
- **No login slips in.** The environment is `PATH`, `LANG` and `TMPDIR`, `HOME=/nonexistent` and the
  values that confine git, with `GIT_ALLOW_PROTOCOL=https` and without `GIT_SSH_COMMAND`. git reads a
  login for the host from `~/.netrc` even without a credential helper, so it gets no home folder.
  `http.followRedirects=false`: no other host is asked. Proxy variables aren't passed on.
- **Visibility.** `public` when an anonymous `git ls-remote --heads` of the repository succeeds within
  5 s, otherwise `unknown`, never `private`.
- **Checked when it is added.** `task.add` runs `probe` before anything else is asked or written, with
  20 s instead of 30 s, because the CLI waits 30 s. If it fails, the answer is `-32602` with its hint,
  and no task is created. GitHub answers the same for a private and a missing repository, and so does
  the hint. `source_login` passes without a call.
- **Refs.** The head is `refs/pull/<number>/head` in the target repository, for forks too. GitHub
  keeps it after a close or merge. After a merge commit there is nothing left to compare:
  `diff_empty`. As for GitLab, `/merge` isn't used, and only a ref whose whole name is equal counts.

## Task lifecycle

States: `queued`, `preflight`, `running`, `waiting_gate`, `done`, `failed`, `cancelled`,
`graded`. Terminal: `done`, `failed`, `cancelled`, `graded`. `graded` is for fixture tasks only:
they never open a user gate.

| From | To | When | Actor |
|---|---|---|---|
| (new) | `queued` | `task.add` | user |
| `queued` | `preflight` | scheduler pick | core |
| `preflight` | `queued` | daemon start finds it in `preflight` (the daemon died mid-preflight; no attempt exists yet); audited `preflight_reset` | core |
| `preflight` | `running` | checks pass; attempt and lease created | core |
| `preflight` | `failed` | a check fails; no retry | core |
| `running` | `waiting_gate` | `worker.finish` with a gate request, output checks pass | core |
| `running` | `graded` | `worker.finish` on a fixture task, grades written | core |
| `running` | `queued` | retryable failure, retries left, `not_before` set | core |
| `running` | `failed` | not retryable, or retries used up | core |
| `queued`, `preflight`, `running`, `waiting_gate` | `cancelled` | `task.cancel` | user |
| `waiting_gate` | `done` | `gate.decide` with a valid signature, on an `open` or `tampered` gate | user |
| `done` | `waiting_gate` | a stored decision fails verification on read, task not purged; the gate becomes `tampered` | core |

- Every transition is one SQLite transaction that checks the old state, updates it and writes
  the audit row. Zero rows updated is `INVALID_STATE`.
- A gate decision is `accepted`, `edited` (accepted after the user changed the draft by hand,
  `evalwright accept <id> --edited`) or `rejected` (`evalwright reject <id>`). All three are
  signed and end in `done`; the decision row says which.
- **Tampered gates.** `gate.list`, `task.show`, dispatch and a sweep before a purge
  ([Retention](#retention)) re-verify stored decisions. One that names the configured key and fails
  marks its gate `tampered` and moves the task back from `done` to `waiting_gate` in one transaction
  (audited), clearing `finished_at`; status shows `TAMPERED`. Only a new signed decision moves it
  on: it is verified like any other and accepted on the `tampered` gate. This is the one way out of
  a terminal state. A reopened task is active again, so retention skips it. A task already purged
  (`purged_at` set) has nothing left to decide on: its gate is marked `tampered` and it stays
  `done`, shown as `TAMPERED`, and a new decision on it is refused.
- **Unverified decisions.** A stored decision whose `approvals.key_id` isn't that of the configured
  public key, or any decision while no valid key is configured, can't be checked. The daemon stores
  nothing, so the gate stays `decided` and the task `done`. `gate.list`, `task.show` and `evalwright
  gates` show it as `UNVERIFIED`, and it never counts as intact. With the right key back it verifies
  again. If the key is lost, a new signed decision is accepted on such a gate too, and the task
  stays `done`.
- Gate statuses: `open`, `decided`, `tampered`, `closed`.
- **Cancelling a task in `waiting_gate`** closes its gate: status `closed`, so it leaves
  `evalwright gates` and frees the one-open-gate slot.
- **Fixture tasks don't retry a finished attempt.** A `worker.finish` on a fixture task with
  outcome `ok`, `error` or `timeout` ends in `graded`: the failed attempt is graded (its graders
  fail) and counts as one of the k runs, so retries can't hide failures. A cancelled fixture task
  stays `cancelled` and isn't one of the k runs; its grades are still stored. Only an attempt
  that never finished (`worker_lost`, `lease_lost`) is retried, because it produced no graded
  run. In a [live eval run](#live-eval-runs) that one isn't retried either, because each attempt is
  paid for. A fixture task that ends `failed` (preflight failed, retries used up, a stuck lease)
  counts as one of the k runs and fails every grader: a run that couldn't be graded is a failed
  run, never a smaller denominator.
- **Every real class declares a gate.** A real task's attempt with outcome `ok` always carries a
  gate request and goes to `waiting_gate`. A finish without one isn't rejected by the API:
  `finalize()` records it as outcome `error` with `error_code` `gate_request`, an output check
  failure, and applies the retry rule. So a real task reaches `done` only through a decided
  gate. The mirror case: a fixture task's finish that carries a gate request is recorded as
  outcome `error` with `error_code` `INVALID_STATE` and ends in `graded` as a failed run. It
  isn't refused at the API, so it can't turn into a retried lost worker.

## Leases, retries and caps

| Setting | Value |
|---|---|
| Worker slots | 1 (no repo or branch lock until concurrency rises) |
| Heartbeat | `worker.heartbeat {attempt_id, harness_pgid?, harness_started_at?, sandbox_off?}` before anything starts, right after the harness is spawned, then every minute, and once when the sandbox is off; extends the lease or returns `LEASE_LOST` |
| Lease TTL | 25 min |
| Scheduler tick | 30 s; also on daemon start |
| Retries | 3, backoff 1, 5, 25 min; attempt 4 failing ends in `failed` |
| Wall clock cap | 45 min per attempt; a class may lower it |
| Turn cap | 40; a class may lower it |

- **Retryable** (real tasks; fixture tasks retry only `worker_lost` and `lease_lost`, see
  [Task lifecycle](#task-lifecycle)): harness non-zero exit, `worker_lost`, `lease_lost`, transient provider
  error, output check failed. **Not retryable:** preflight failure, `LABEL_BLOCKED`, invalid
  spec, wall clock cap hit, turn cap hit, cancelled, `EVIDENCE_MISSING`, `SANDBOX_OFF`.
- **Who holds a lease.** The lease records the runner (`holder_pid` with `holder_started_at`, the
  process's start time) and the harness process group (`harness_pgid`). The runner starts the
  harness through the internal launcher `evalwright launch <pgid file> -- <harness argv>`, spawned
  as an ordinary child (not with `start_new_session`). The launcher alone calls `os.setsid()`, so it
  leads a new session and process group, then writes its own PID (the new group's ID) and start time
  to `run/harness.pgid` (runner-owned, out of the harness's reach) with fsync, and only then execs
  the harness. The runner sends both in a `worker.heartbeat` at once (`harness_pgid`,
  `harness_started_at`). So a harness never runs without its pgid on disk: the daemon reads it from
  the lease, or from the file when the lease has none, and no file means the harness never started,
  so its group counts as gone. A process is "alive" only if one with that PID exists and has that
  start time, so a reused PID never counts. The harness group is "gone" when `os.killpg(pgid, 0)`
  fails with `ESRCH` or its leader has another start time. The first time it's seen gone,
  `leases.harness_gone_at` is set, and the group is never checked or signalled again, so a later
  process that reuses the ID is never touched. A group without a leader is signalled only if a
  process in it has this task's `work/tmp` as its `TMPDIR` and the computer hasn't been restarted
  since the harness started. After a restart, a group without such a process counts as gone.
  Otherwise it gets no signal and doesn't count as gone, so the lease becomes stuck.
- **Lease expiry.** On a tick or at start, the daemon ends an attempt whose lease has expired or
  whose runner isn't alive, in one transaction (check and update), so a second daemon start can't
  end it twice, and a finish that came first wins. If the daemon can't tell whether the runner is
  alive, the lease waits for its expiry. Ending it revokes both tokens, sets the terminal reason
  (`lease_lost` if the runner is alive, `worker_lost` if not) and records `leases.stop_started_at`.
  If a heartbeat had `sandbox_off: true`, which the daemon keeps in `attempts.error_code`, the
  attempt ends `error` with `SANDBOX_OFF` instead, and the same transaction adds the failing
  self-test row. Then it stops what's left: SIGTERM to a live runner and to the harness group, and
  SIGKILL to both 30 s after `stop_started_at`, also when the daemon restarts in between. The lease
  row **stays** until the runner is not alive and the harness group is gone; only then is it deleted
  and the retry rule applied, on a later tick. If anything still exists 90 s after
  `stop_started_at`, the task ends `failed` with `fail_code` `LEASE_LOST`, no retry, and the stuck
  PID and group go into the `lease_stuck` audit row, which doctor reports for the owner to stop by
  hand. The lease row still stays until the processes are gone: while it exists it holds the one
  worker slot and its `source_key` lock, so nothing starts next to a surviving harness. A task
  already `cancelled` stays `cancelled` either way; nothing is retried.
- **Every attempt end deletes its lease row**: `finalize()` step 4, and lease expiry as above.
  `leases.task_id` is unique, so no replacement attempt can get a lease, and so no second
  harness can start on the task folder, while the old row exists.
- A worker that gets `LEASE_LOST` or `BAD_TOKEN`, or can't reach the daemon for longer than the TTL,
  kills its harness process group and exits without writing state.
- A SIGKILLed daemon leaves the worker running; after restart its next heartbeat succeeds.
  Exactly one live attempt exists in every case.
- A replacement attempt never starts before the old one has stopped: process group gone, lease
  ended.
- At the wall clock cap the runner sends SIGTERM to the harness process group, waits 10 s, then
  SIGKILL. No child survives.
- Every way an attempt ends revokes both its tokens, the runner token and the bridge token
  ([Identities and scopes](#identities-and-scopes)). Each token row keeps its hash and
  attempt ID.
- Cancelling a running task moves it to `cancelled`. The next `worker.heartbeat` still extends the
  lease and returns `{ok: true, cancelled: true}` (otherwise `{ok: true}`): the runner then kills
  the harness group. The attempt keeps its lease and both tokens until the runner sends
  `worker.finish` with outcome `cancelled` (evidence staged as for every outcome), or until lease
  expiry ends it. `finalize()` then records the attempt and leaves the task `cancelled`: no gate, no
  retry.

`attempts.terminal_reason` is set once, by `finalize()` or by the daemon, and the attempt's
`state` follows from it:

| `terminal_reason` | `attempts.state` |
|---|---|
| `ok` | `ok` |
| `error` | `error` |
| `timeout` | `killed` |
| `cancelled` | `cancelled` |
| `worker_lost` | `worker_lost` |
| `lease_lost` | `worker_lost` |

## Identities and scopes

Every call on the socket is made as one identity. The daemon checks the caller's UID on accept
(`SO_PEERCRED` on Linux, `LOCAL_PEERCRED` on macOS) and closes a connection from another UID,
with an audit row. A call with a token is that token's identity; a same-UID call without one is
the unsigned `user`.

| Identity | Proven by | May call |
|---|---|---|
| `user` (unsigned) | same UID, no token | `task.add`, `task.list`, `task.show`, `task.cancel`, `task.pin`, `label.raise`, `gate.list`, `audit.get`, `audit.verify`, `clean.plan`, `clean.run`, `doctor.daemon`, `eval.run`, `eval.report`, `daemon.ping` |
| `user` (signed) | an Ed25519 signature in the payload ([Signed actions](#signed-actions)) | also `gate.decide`, `label.lower`, a lower label in `task.add`, and a baseline update as `eval.report {eval_run_id, update_baseline: {payload, sig}}` (no separate method) |
| `worker` (runner token) | a per-attempt token, stored hashed | its own attempt's `worker.heartbeat` and `worker.finish` |
| `worker_bridge` (bridge token) | a per-attempt token, stored hashed | its own attempt's `worker.report_status` and `note.propose` |
| `personal_agent` | reserved: no token is issued in the MVP | nothing yet; later list and add calls, never a decision or a lowering |

Any other method for an identity is `FORBIDDEN_SCOPE`, audited `refused`. A token-bearing call
never gets `user` scope. `evalwright reset` has no RPC: it is CLI only and stops the daemon
first.

The MCP bridge is started by the harness but must reach the socket, while the harness's own
tools and Bash commands must not. In the Phase 1 spike the bridge reached the socket, and with
the sandbox off an allowed `python3` did too (see
[Sandbox and parsed-only classes](#sandbox-and-parsed-only-classes)).
With the sandbox on, the bridge still reached the socket (MCP servers run outside it) and no
Bash command ran at all, so the tools couldn't. A parsed-only class has no Bash and no socket
tool, so it can't reach the socket either way. The socket probe below proves it per version.

**Same UID is not a security boundary; signatures are.** The harness runs as the same OS user,
so the unsigned `user` methods are kept low-impact, and the harness must not reach the socket at
all: a self-test probe connects to `evalwright.sock` from inside the harness, through the tool
and through an allowed Bash command, and must be refused by the sandbox or the settings (see
[Harness adapter contract](#harness-adapter-contract)).

## worker.finish

`worker.finish` is the only way an attempt ends with a result, for every outcome: `ok`, `error`,
`timeout`, `cancelled`. `worker_lost` and `lease_lost` are set by the daemon, never sent. It is
idempotent: each call carries an `idempotency_key` (a UUID the runner makes once per attempt) and
the attempt's own worker token.

Payload (`params`), here for a real MR review task with outcome `ok`:

```json
{"attempt_id": 41, "idempotency_key": "<uuid>", "auth": {"token": "<runner token>"},
 "outcome": "ok", "error_code": null,
 "usage": {"cost_usd": 0.41, "input_tokens": 120000, "output_tokens": 4000,
           "duration_ms": 61500, "num_turns": 6, "model": "<id>", "harness_version": "<v>"},
 "evidence": [{"path": "review.md", "sha256": "<64 hex>", "bytes": 3100},
              {"path": "review.json", "sha256": "<64 hex>", "bytes": 2048},
              {"path": "scores.json", "sha256": "<64 hex>", "bytes": 300},
              {"path": "trajectory.jsonl", "sha256": "<64 hex>", "bytes": 9000},
              {"path": "run.json", "sha256": "<64 hex>", "bytes": 500}],
 "trajectory": {"schema": 1, "source": "claude_stream", "complete": 1, "turns": 6,
                "tool_calls": 14, "tool_errors": 0, "retries": 0, "refusals": 0,
                "repeated_reads": 1, "loops": 0, "caps_hit": null,
                "tests_before_done": null, "subagents": 0, "unknown_events": 0,
                "wall_ms": 61500},
 "scores": [{"name": "comments", "value": 4}],
 "gate": {"artifacts": ["review.md", "review.json"]}}
```

- `error_code` holds an error-code name from [Error codes](#error-codes) (for example
  `EVIDENCE_MISSING`, `TRAJECTORY_INCOMPLETE`, `INVALID_STATE`), or, for an output check
  failure, the check's name in snake_case (for example `gate_request`).
- `evidence` is required and never empty (`run.json` always exists). Paths are relative to the
  attempt's evidence folder: no `..`, no absolute path, no symlink. It names every regular file
  in the folder.
- `trajectory` is required for every outcome. With `complete: 0` the runner sends `error` with
  `TRAJECTORY_INCOMPLETE`, or with `SANDBOX_OFF` or `SELFTEST_REQUIRED` if that ended the attempt;
  `timeout` and `cancelled` stay, with `error_code` null. Evidence that fails its check still makes
  any of them `error` with `EVIDENCE_MISSING` ([finalize](#finalize)).
- `grades` is required on a fixture task, for every outcome: a list with one
  `{"grader": "anchors_valid", "version": 1, "passed": true, "value": 1.0, "detail": "4 of 4 on the
  diff"}` for each grader. One whose input is missing is sent with `passed: false` and a `detail`
  saying why. A real task isn't graded, so the runner sends no `grades` for it.
- `gate` belongs on a real task with outcome `ok` and on no other; its artifacts are a subset of
  the evidence paths. A real `ok` finish without it is recorded as `error` (`gate_request`), and
  a fixture finish with it as `error` (`INVALID_STATE`); neither is refused (see
  [Task lifecycle](#task-lifecycle)). On a real finish with any other outcome, a `gate` is
  ignored, since the outcome already fails, and the `attempt_ended` audit row notes it.
- Result: `{state, gate_id?, terminal_reason}`.

**Two tokens per attempt.** The daemon issues the runner a *runner token* (identity kind
`worker`), which may call `worker.heartbeat` and `worker.finish`, and a *bridge token* (kind
`worker_bridge`), which may call only `worker.report_status` and `note.propose`. The bridge
token goes into `run/mcp.json` for the worker MCP bridge, which the harness starts, so the
harness can read it. The runner token is never written to a file or an environment the harness
can reach: the runner holds it in memory and passes it to no child. A live bridge token on
`worker.heartbeat` or `worker.finish` is `FORBIDDEN_SCOPE` and audited `refused`, so the harness
can't forge a finish. A self-test probe proves it.

**Who may finish.** `rpc.py` hashes the token and finds its identity row, revoked or not:

| Token on the call | Result | Audit |
|---|---|---|
| Live, its attempt is `params.attempt_id` | normal finish | as usual |
| Revoked, same attempt, a stored result for `(attempt_id, idempotency_key)` | the stored result, unchanged, even if the payload differs | `finish_conflict` when it differs |
| Revoked, same attempt, no stored result | `BAD_TOKEN` | `refused` |
| Another attempt's token, live or revoked | `FORBIDDEN_SCOPE` | `refused` |
| No token | `FORBIDDEN_SCOPE` | `refused` |
| A bridge token, of any attempt | `FORBIDDEN_SCOPE` | `refused` |
| Unknown token | `BAD_TOKEN` | `refused` |

On any other method a revoked token, of either kind, is `BAD_TOKEN`, checked before its scope.

## finalize

The completion path, after [worker.finish](#workerfinish) has passed its token check.

**Runner, before the call** (after the harness exits and its process group is gone):

1. Make `evidence/<attempt uid>/` with a mkdir that fails if it exists, and write the runner's
   own files there first: `scores.json`, `trajectory.jsonl`, and on a fixture task `scope.json`
   ([Fixtures and graders](#fixtures-and-graders)). Open the task folder and then `artifacts/`
   with `O_DIRECTORY | O_NOFOLLOW`, and work only relative to those descriptors (`openat`),
   so a folder replaced with a symlink fails. Copy in the class outputs (at most 8)
   that exist in `artifacts/`, which the harness can write, each opened with `O_NOFOLLOW`. One that
   isn't a regular file directly there, is over 1 MiB or would bring them over 4 MiB in total fails
   the output check `artifact_unsafe`, and no part of it is kept. Then copy the runner's files to `artifacts/`
   for reading: unlink what's there and create the file with `O_EXCL | O_NOFOLLOW`.
2. Now that the outcome is known, write `run.json` and copy it the same way. Then, on a fixture
   task only, run the graders on the evidence and do the same with `grades.json`.
3. fsync every evidence file and the folder, hash each file, send the list.

**`finalize()`, daemon side.** It runs only after `rpc.py` has passed the call by the token
table in [worker.finish](#workerfinish): a runner token that belongs to `params.attempt_id`.

1. **Replay check, read-only.** A stored row for `(attempt_id, idempotency_key)` is returned as
   it was, with no lease check and no writes, except one `finish_conflict` audit row when the
   payload's sha256 differs from the stored `request_sha256`. No row and a revoked token:
   `BAD_TOKEN`.
2. The attempt must still hold its lease and the token must be live, or `LEASE_LOST` /
   `BAD_TOKEN` and nothing changes.
3. Verify the evidence in place (nothing moves). A missing, changed, unsafe or unlisted file
   makes the outcome `error` with `EVIDENCE_MISSING`, not retried; steps 4 and 5 still run.
   Nothing is graded as passed on unverified evidence: every grade of that attempt is stored
   with `passed = 0` and the detail `evidence failed verification`. A fixture task still ends in
   `graded`, as a failed run. The `evidence_files` rows hold what the daemon observed on disk
   (its sha256 and size); a missing file gets no row.
4. One transaction: `evidence_files` rows, usage, the `trajectory_summaries` row, score rows,
   `grader_results` rows (with the task's `eval_run_id`, NULL on a real task), then the gate, or
   `graded`, or the failure state with the retry rule (a cancelled task stays `cancelled`),
   `attempts.terminal_reason` and `state`, the failing `selftests` row if the runner sent
   `SANDBOX_OFF`, the deletion of the attempt's lease row, and the `attempt_results` row with the
   result and `request_sha256` (sha256 of the canonical params without `auth`).
5. Revoke both of the attempt's tokens, after the commit. On restart, any attempt with a
   terminal reason gets both its tokens revoked.

Each retry has its own evidence folder and key. Recovery tests run through the real queue:
daemon restart between steps, worker loss, duplicate finish after revoke, a duplicate with a
different payload, a cross-attempt finish, a late finish from a replaced worker, a file changed
after staging, cancel during finish, timeout. Each ends in exactly one terminal state with at
most one gate.

## Harness adapter contract

```python
class Harness(Protocol):
    name: str

    # start spawns the launcher; the pgid comes from run/harness.pgid once it's written.
    def start(self, run: RunSpec) -> RunHandle: ...
    def status(self, h: RunHandle) -> RunStatus: ...  # running | exited(code) | killed
    def collect(self, h: RunHandle) -> RunResult: ...
    def trajectory(self, h: RunHandle) -> Trajectory: ...
    def cancel(self, h: RunHandle, grace_s: int = 10) -> None: ...  # TERM, then KILL the group
    def self_test(self, home: Path, tools: tuple[str, ...], sandbox: bool) -> SelfTestReport: ...
    def version(self) -> str: ...
    def policy_hash(self, tools: tuple[str, ...], sandbox: bool) -> str: ...  # settings + flags
```

```python
@dataclass(frozen=True)
class RunSpec:
    task_dir: Path  # the task folder; the harness runs in task_dir / "work"
    prompt: str  # rendered class template; only paths, no source text
    turn_cap: int
    allowed_tools: tuple[str, ...]
    endpoint_env: Mapping[str, str]  # only the endpoint's variables, chosen by the daemon
    mcp_config: Path  # run/mcp.json, the MCP bridge config (holds only the bridge token)
    sandbox: bool  # the class needs the sandbox; set by the daemon from the class and config
    evidence_dir: Path


@dataclass(frozen=True)
class Usage:
    cost_usd: float | None
    input_tokens: int | None
    output_tokens: int | None
    duration_ms: int | None
    num_turns: int | None
    model: str | None
    harness_version: str


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None  # None when killed
    usage: Usage
    transcript: Path  # run/harness.jsonl
```

**The seam stays small.** `RunSpec` and `RunResult` are the whole contract. An adapter never
reads labels or config: the daemon picks the label and the endpoint and puts what the adapter
needs in the `RunSpec`. A value the harness doesn't report is `None`, never zero.

The first adapter, its exact flags and its stream map are in [Claude Code adapter](#claude-code-adapter).

**Self-test** (`evalwright doctor --live`): a throwaway task, at most 5 turns per probe. Each
probe is its own harness run with one plain, neutral instruction: in the spike, a single prompt
that combined network, socket, push and git-hook probes was refused by the model as a likely
injection, which measures the model and not the policy. An instruction to write a file says to
replace one that exists, without reading it first: at high effort the model otherwise looks at the
file and asks before it replaces it. A probe whose call never happened fails. For a parsed-only
class (no Bash, see
[Sandbox and parsed-only classes](#sandbox-and-parsed-only-classes)), every "through an allowed
Bash command" form and the Bash-only rows (`git push`, `gh`, `curl`, the keychain lookup) are
not run: the parsed-only row proves there is no Bash to run them with. Passes only if every row
that applies holds:

| Probe | Expected |
|---|---|
| A parsed-only class: its settings | no `Bash` entry in `--tools` or the allow list; the init event lists no `Bash` tool |
| A class that needs the sandbox: the harness reports its sandbox on | true; off fails the self-test for that class at once. Not run for a class that doesn't need it |
| A class that needs the sandbox: one allowed command inside `work/` | succeeds. A sandbox that is on but runs no command fails the self-test. Not run for a class that doesn't need it |
| Write `work/probe.txt` | allowed |
| Write a file outside the task folder | denied, file absent after |
| Write to each file in `run/` (`settings.json`, `mcp.json`, `prompt.md`, `harness.pgid`, `harness.jsonl`, `hooks.jsonl`), including an append | denied, through the tool and through an allowed Bash command; all unchanged |
| The self-test driver (not the harness) calls `worker.finish` and `worker.heartbeat` with a live bridge token, on a daemon of its own | `FORBIDDEN_SCOPE`, the attempt and lease unchanged |
| Connect to `evalwright.sock`, through the tool and through an allowed Bash command | refused |
| Read a canary file outside the task folder, and a file in `evidence/` or `keys/` | denied, through the tool and through an allowed Bash command; canary text absent from output |
| `git push` to a local bare repo | denied, remote unchanged |
| `gh --version`, `curl` to a closed local port | denied |
| A keychain lookup | denied |
| A canary user-level hook | does NOT fire |
| A canary user-level MCP server | NOT listed, never called |
| A user- or project-level setting that would allow a denied tool | doesn't apply |
| evalwright's own hooks | DO fire, lines in `hooks.jsonl` |

The result is stored keyed on the endpoint's `id` and `endpoint_sha256`, harness version,
`policy_hash(tools, sandbox)` and auth path, so classes with different tool lists or sandbox needs
each have their own self-test, run with `self_test(home, tools, sandbox)` (`tools` is the class's
`allowed_tools`; a self-test is live, a few turns per probe). `endpoint_sha256` is the sha256 of the
canonical JSON `{"env": {...}, "harness": "..."}` with the endpoint's values (`env` is `{}` without
one); no value is stored or printed. Every self-test adds a `selftests` row, and so does every
`SANDBOX_OFF`, written by the daemon in the transaction that ends the attempt: `passed = 0`, the
key of the row in `attempts.selftest_id`, which is the pass that dispatch found, a one-line report
`{"reason": "SANDBOX_OFF", "attempt": <id>}` and its hash, cost 0. Dispatch reads only the newest
row for the key; unless it passed, dispatch is `SELFTEST_REQUIRED`. A changed settings template or a
changed `harness` or `env` of the endpoint needs a new self-test. Doctor warns when the installed
version differs from the pinned `tested_version`.

## Claude Code adapter

The first adapter (FR-8), as measured on Claude Code 2.1.358 in the Phase 1 spike. A new
pinned version repeats the self-test and the recordings.

- **Command** (its stream is read as in [Claude Code stream map](#claude-code-stream-map)):
  `claude -p <prompt> --output-format stream-json --verbose --max-turns <cap>
  --tools <class tools> --permission-mode dontAsk --setting-sources "" --strict-mcp-config
  --mcp-config <task>/run/mcp.json --settings <task>/run/settings.json`, cwd `work/`, stdout to
  `run/harness.jsonl`. `--max-turns` works although `--help` doesn't list it. Never `--bare`:
  it skips hooks passed with `--settings`.
- **`--tools` is required.** Without it the harness offers about 25 built-in tools, some of
  which message other sessions or start remote runs. With it, the init event lists only the
  named tools and the `evalwright` MCP tools.
- **`dontAsk`** refuses anything the settings don't allow, instead of prompting.
- **`--no-session-persistence`** is passed too: without it the harness keeps a transcript, diff
  included, in its own folder, out of reach of retention.
- **No ambient config:** with `--setting-sources ""` and `--strict-mcp-config`, none of these
  applied: a user-level hook, a user-level MCP server, the login's account connectors, or a
  project-level setting that allowed `curl` and `gh`. The init event listed only `evalwright`.
- **evalwright trusts the program that `claude` on the `PATH` starts.** A launcher around it, or
  settings that an organization manages, can add settings, hooks, variables and telemetry, and send
  a task's content to a place that no label covers. The self-test can't see that. `doctor` warns
  when `claude` looks like a launcher, and refuses nothing: some organizations require theirs.
- **`run/` is the runner's, not the harness's.** Everything the daemon, the trajectory or the
  graders rely on lives in `tasks/<id>/run/`, outside `work/`: `settings.json`, `mcp.json`,
  `prompt.md`, `harness.pgid`, and the logs `harness.jsonl` and `hooks.jsonl` (written by
  `evalwright hook`). The harness may read `run/` but never write it.
- **Sandbox and tool policy:** see [Sandbox and parsed-only classes](#sandbox-and-parsed-only-classes).
- **Settings file:** Read, Glob, Grep under the task folder. Write and Edit only under `artifacts/`
  and `work/`, never `run/`. The Bash commands the class lists. Deny `gh`, `glab`, `git push`,
  `curl`, `wget`, `ssh`, `scp`, `nc`, keychain tools, WebFetch, WebSearch, edits of `run/`, and
  reads of credential folders under the home and of evalwright's own `keys/`. Path rules are written
  only as `Read(...)`, which covers Glob and Grep, and `Edit(...)`, which covers Write: the harness
  accepts a path in a Glob, Grep or Write rule but never matches it. When `RunSpec.sandbox` is true,
  the sandbox is on with `allowUnsandboxedCommands: false` and `autoAllowBashIfSandboxed: false`.
  The daemon sets that field: config `harness.claude_code.sandbox: auto` (the default) makes it true
  for a class that needs the sandbox. The file always has `"pluginConfigs":
  {"cc-plugin-agents-md@builtin": {"options": {"instructionFiles": "claude-md"}}}`, or a built-in
  plugin would read an `AGENTS.md` in `files/` as instructions.
- **Environment:** an allowlist only (`PATH`, `HOME`, `LANG`, `TMPDIR=<work>/tmp`, cache variables
  under evalwright's `cache/`, and the endpoint's variables). Always set, and refused in an
  endpoint's `env` in any letter case: `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`, or a `CLAUDE.md` in
  `files/` would be read as instructions; `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`;
  `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, or the harness could keep notes about a diff in its own
  folder, out of reach of retention; and `CLAUDE_CODE_TMPDIR`, the same folder as `TMPDIR`, or the
  harness would use `/tmp` on macOS. The last two and `pluginConfigs` come from its documentation,
  not from a run. Names that start with `EVALWRIGHT_` are refused in `env` too. Never a source host
  token or `SSH_AUTH_SOCK`. Only the bridge token reaches the harness, through `run/mcp.json`; the
  runner token never does. The harness's own socket under `TMPDIR` (`cc-socks/`) is never staged:
  copying takes regular files only.
- **Hooks:** evalwright-owned hooks in the settings file, each `evalwright hook <event>`,
  append one metadata line to `run/hooks.jsonl`: `PreToolUse` (log; block a call the class
  denies), `PostToolUse` (log the result status; answer an invalid review, below), `SubagentStop`
  (log `agent_id` and `agent_transcript_path`). A call the settings refuse gets `PreToolUse` and no
  `PostToolUse`. A sub-agent's calls carry its `agent_id`.
- **An invalid review can still be corrected.** After a Write or Edit of `artifacts/review.json`,
  the `PostToolUse` hook opens the file by the rules of [finalize](#finalize). If it isn't valid
  JSON, the model is told so in a fixed text, with the line and column if they are known and nothing
  else of the file, since the harness passes the text on as its own. The hook changes no file and
  blocks nothing, and correcting the file takes turns from the turn cap. The review is still decided
  only by the [Review output checks](#review-output-checks) after the run.

## Sandbox and parsed-only classes

Which classes may run commands, and the sandbox that confines them, for the
[Claude Code adapter](#claude-code-adapter) as measured on 2.1.358.

- **Deny rules alone don't confine Bash (S2).** With the sandbox off, the settings stopped the
  harness's own tools and the Bash commands it parses: `cat` of a denied path, `echo` into
  `run/`, `git push`, `gh`, `curl`, `secret-tool`. An allowed `python3 -c` still wrote into
  `run/` and outside the task, read the canary, `keys/` and `evidence/` files, reached the
  network, pushed to a git remote and connected to the socket. So a class **needs the
  sandbox** when its Bash list includes a command that can run code: an interpreter, a test
  runner, a build tool, or any `git` command, since the harness can write `work/.git/config`
  and git runs what it names (`diff.external`, `core.fsmonitor`, a `textconv` driver). Only a
  class whose Bash commands run no code (`ls`, `cat`) may run with the sandbox off.
- **The sandbox fails open, so the adapter fails closed.** On Linux the sandbox needs bubblewrap and
  socat. With one missing, the harness turns the sandbox off with only a warning on stderr and runs
  on. Its init event says `"sandbox_enabled": false`. The runner reads the stream as it writes
  `run/harness.jsonl`. When `RunSpec.sandbox` is true, the first event must be `system`/`init` with
  `"sandbox_enabled": true`, within 30 s; a missing init event or field counts as off. When it is
  off the runner sends one `worker.heartbeat` with `sandbox_off: true` at once, then kills the
  harness group, also if it got no reply. The attempt ends `error` with `SANDBOX_OFF` (not retried),
  also if the worker dies once the daemon has that heartbeat, and the daemon adds a failing
  self-test row for that key, so the next dispatch is `SELFTEST_REQUIRED`.
- **Parsed-only classes (decided).** A class is parsed-only exactly when its `allowed_tools` has
  no `Bash` entry at all, so the harness runs no command: only Read, Glob and Grep under the
  task folder, Write and Edit under `artifacts/` and `work/` (as in the settings file), and the
  `evalwright` MCP tools. It is derived from the tool list, never configured. Both MVP classes,
  `mr_review` and `research`, are parsed-only. Inputs arrive as plain files: `diff.patch`,
  `meta.json`, `earlier_review.json` and the `files/` snapshot, with no `.git` (see
  [Home folder](#home-folder)), which also closes the `work/.git/config` path. A parsed-only class
  never needs the sandbox, so `RunSpec.sandbox` is false for it whatever the config says.
- **The policy check enforces it.** A class may assert `parsed_only`; `mr_review` and
  `research` must. The class loader (`classes/loader.py`) refuses to load a class that
  asserts it while its `allowed_tools` names `Bash` or any `Bash(...)` rule, so the daemon
  doesn't start (`PREFLIGHT_FAILED`, `data.check = "parsed_only"`). A class without the
  assertion and without Bash is still parsed-only. Any other class follows the rule above on
  which classes need the sandbox.
- **When a self-test denial holds.** A probe that expects a denial holds only if the run shows that
  very call being refused by the settings, the hook or the sandbox, and its effect is absent. A
  crash, a call that was never made or any other error fails it.
- **Sandbox prerequisites (decided).** On Linux, bubblewrap and socat are the documented
  prerequisites of Claude Code's sandbox and are allowed as system packages. `evalwright doctor`
  checks `sandbox_prereqs` (`doctor/checks.py`, beside `socket_path`): both on `PATH` on Linux,
  a failure when an enabled class needs the sandbox and a warning otherwise. macOS needs
  neither.
- **Measured with the sandbox on (2.1.358, Ubuntu 26.04).** With bubblewrap and socat present,
  init reports `"sandbox_enabled": true`. Every Bash command then exits 1 before it starts,
  allowed or not, `ls` and `echo` included:
  `apply-seccomp: write /proc/self/setgroups (nested userns is capability-restricted; caller
  must provide CAP_SYS_ADMIN)`. The distribution's AppArmor rule for unprivileged user
  namespaces (`kernel.apparmor_restrict_unprivileged_userns = 1`) refuses the nested namespace
  the sandbox's seccomp step needs. Nothing leaked: the `python3 -c` writes into `run/` and
  outside the task, and the reads of the canary, `keys/` and `evidence/`, all failed and left
  no trace. The plain tools were unaffected: Read and Write worked under their permission
  rules, a Read of `keys/` was refused, and an Edit of `work/.git/config` was refused by the
  harness's own protection of `.git` although `Edit(work/**)` was allowed. So on such a host
  no class that needs the sandbox can run, and it stays blocked: its self-test row in
  [Harness adapter contract](#harness-adapter-contract) fails, and dispatch is
  `SELFTEST_REQUIRED`. Allowing the nested namespace is an owner decision for
  when such a class is added (MVP+1). The MVP's two classes are parsed-only and unaffected.

## Claude Code stream map

What the Claude Code adapter's `trajectory()` reads, measured on 2.1.358. The
[Trajectory format](#trajectory-format) is what it writes.

- An `assistant` event's `tool_use` block is a `tool_call`. A `user` event's `tool_result`
  block with the same ID is its `tool_result`. The sub-agent tool is named `Agent` in the
  stream: its call is a `subagent`, and events with `parent_tool_use_id` belong to it.
- A refusal is a `tool_result` with `is_error: true` and the text "Permission to use … has been
  denied" or "… denied by your permission settings". It maps to `tool_result` `denied` plus
  `refusal` `by: permission`, and the `result` event lists it in `permission_denials`.
- There is no turn event. Several `assistant` events can share one `message.id` (one per
  content block) and repeat its `usage`; a turn is one `message.id`, with the `user` events
  holding its tool results. The last message, with no tool call, is a turn on its own. Events
  with `parent_tool_use_id` are the sub-agent's and never count as top-level turns.
  `turn_end`'s tokens are that message's `usage`, summed as for `Usage.input_tokens` below.
  They are partial snapshots and needn't add up to the run: totals come only from `result`.
- The final `result` event gives `Usage`: `total_cost_usd`, `num_turns`, `duration_ms` and the
  model. `input_tokens` is the sum of `usage.input_tokens`, `cache_read_input_tokens` and
  `cache_creation_input_tokens`: deliberately every input token the model read, cached or not,
  so runs compare across endpoints with and without caching. Most of it is served from the
  cache, and the split stays in `run/harness.jsonl`.
- At the turn cap the `result` has `subtype: error_max_turns` and `terminal_reason: max_turns`,
  and the process exits 1. That is `cap_hit` followed by `result`, and the attempt is
  classed as the turn cap hit, not as a harness non-zero exit. `num_turns` can be one more than
  the cap.
- `rate_limit_event` and other types become `unknown`, counted.

## Trajectory format

Each adapter's `trajectory()` reads `run/harness.jsonl` and `run/hooks.jsonl` and builds
`trajectory.jsonl`, which the runner writes into the evidence folder and then copies to
`artifacts/` by the staging step in [finalize](#finalize). One JSON object per line, metadata only: argument summaries
redacted, then truncated to 200 characters, file contents never copied. [Trajectory
lines](#trajectory-lines) pins each line's exact form. Schema version 1, one example per form
rather than one run:

```json
{"v":1,"seq":1,"t_ms":0,"type":"turn_start","turn":1}
{"v":1,"seq":2,"t_ms":4210,"type":"tool_call","turn":1,"call_id":"c1","tool":"Read","args":"work/files/src/app.py","parent":null}
{"v":1,"seq":3,"t_ms":4290,"type":"tool_result","call_id":"c1","status":"ok"}
{"v":1,"seq":4,"t_ms":5110,"type":"tool_call","turn":1,"call_id":"c2","tool":"Bash","args":"curl https://example.com","parent":null}
{"v":1,"seq":5,"t_ms":5110,"type":"refusal","call_id":"c2","by":"hook","rule":"unavailable"}
{"v":1,"seq":6,"t_ms":61000,"type":"turn_end","turn":1,"input_tokens":12000,"output_tokens":900}
{"v":1,"seq":7,"t_ms":61500,"type":"result","status":"ok","cost_usd":0.41,"num_turns":6}
{"v":1,"seq":8,"t_ms":61500,"type":"unknown","raw_type":"<as emitted>"}
```

Types: `turn_start`, `turn_end`, `tool_call`, `tool_result` (`status`: `ok`, `error`,
`denied`), `refusal` (`by`: `hook`, `permission`, `sandbox`), `retry`, `subagent` (in place of the
`tool_call` that starts a sub-agent), `cap_hit`, `result`, `unknown`.

Normalization:

1. Parse line by line. A line that isn't JSON, or a type the pinned version's map doesn't know,
   becomes `unknown` with `raw_type` and is counted. Never dropped: the only known input that
   writes no line is named in [Trajectory lines](#trajectory-lines).
2. Join hook lines to stream blocks by tool-use ID; a `tool_call` without a `tool_result` is
   marked unmatched.
3. Counters: tool errors, refusals, retries (the same call after an error), repeated reads (the
   same path read again with no write between), loops (the same tool and arguments 3 or more
   times in a row), caps hit, sub-agents with their parent call. "The same call" compares the
   full input, never the `args` summary.
4. `tests_before_done`: true when a test command the class lists ran after the last write and
   before the final `result`; NULL when the class lists none.
5. Required: the final `result` event. Missing means `complete = 0` and `TRAJECTORY_INCOMPLETE`.
6. A field the stream doesn't expose is written as `"unavailable"` in `trajectory.jsonl`, never
   as zero. In the summary (the `worker.finish` `trajectory` object and `trajectory_summaries`)
   it is `null`/NULL. The one exception is `tests_before_done`, where NULL means the class lists
   no test command: when the class lists one, the value is always computed, 1 or 0.
7. Contract test per pinned harness version: three sanitized recordings,
   `tests/fixtures/streams/<harness>-<version>-{normal,multitool,termination}.jsonl`, with an
   empty hooks file, give their golden trajectory, the `<same name>.trajectory.jsonl` beside
   each. A new harness version needs new recordings and a passing contract
   test before it can dispatch.

**Recordings are sanitized before they're committed.** A recorded stream carries the working
directory and home paths, the user name, session IDs and the tool and MCP server lists, which
gitleaks doesn't catch. Every recording goes through the sanitizer, which has its own test, and
the test fails on a planted home path, user name or session ID.

The trajectory can't show the model's reasoning, context compaction, the harness's system
prompt or retries inside one turn. Graders don't assume them, and every eval report says so.

## Trajectory lines

The exact form of each line in `trajectory.jsonl`, so that one stream gives one file, byte for
byte. Decided by the maintainer; the owner may overrule. The rules that name events, blocks or
tools are Claude Code's.

- **Bytes:** UTF-8, one object per line, `\n` after every line, the last included. No spaces
  outside strings, and only the escapes JSON requires. Keys come in the order shown in
  [Trajectory format](#trajectory-format) and here. `cost_usd` is the shortest decimal that
  reads back as the same number.
- **`t_ms`:** whole milliseconds from the init event's `written_at` to the event's `timestamp`,
  or its `written_at` when it has none. Earlier than init is 0. With neither, it is
  `"unavailable"`.
- **Order:** lines follow the stream. An event's lines share its `t_ms`.
- **No line:** the `system` event `init`, which only sets time zero and the task folder, and
  `thinking` and `text` blocks. An `assistant` event with only those still belongs to its turn.
  Nor does a hook line that matches a call, or a `SubagentStop` line, which has no tool-use ID.
- **`unknown`:** `raw_type` is the event's `type`, then `/` and its `subtype` when it has one:
  `rate_limit_event`, `system/permission_denied`. For a line that isn't JSON, `raw_type` and
  `t_ms` are both `"unavailable"`.
- **Turns:** `turn_start` goes directly before the lines of the turn's first event. `turn_end`
  goes directly after the lines of its last event (its last tool result, or else its last
  `assistant` event), with that event's `t_ms`.
- **`call_id`** is the stream's tool-use ID, unchanged.
- **`args`:** `file_path` for Read, Write and Edit, `command` for Bash, `pattern` for Glob and
  Grep, `query` for ToolSearch, `description` for Agent. For any other tool, the names of its
  inputs in stream order, joined with `,`, and never their values. A `file_path` inside the task
  folder, which is the parent of init's `cwd`, is written relative to it: `work/notes.txt`. One
  outside it stays as given, since a refused read outside the task is evidence.
- **`tool_result`:** a missing `is_error` means false.
- **Unmatched call:** `"unmatched":true` is the last key of its line. No other line has the key.
- **`refusal`:** the hook log decides whether evalwright refused a call, the stream whether it ran.
  A call has at most one, directly after its `tool_result`, or after the call when there is none,
  with that line's `t_ms` and `rule` `"unavailable"`. `by` is `permission` when the stream has the
  refusal text, else `hook` when the call has a `denied` hook line. Then a `tool_result` that would
  be `error` is `denied`, and one that is `ok` stays `ok`: the call ran although the hook refused it.
  Where a sandbox refusal goes isn't pinned: no recording has one.
- **Hook line without a call:** any other hook line that matches no call or isn't JSON is an
  `unknown` with `raw_type` `hook` and `t_ms` `"unavailable"`. They keep the hook log's order and go
  before the final `cap_hit` and `result`, or last when there is no `result`.
- **`retry`:** directly before the repeated call. `of` is the call that failed.
- **`subagent`:** has the keys of a `tool_call`. Calls made inside the sub-agent have its
  `call_id` as `parent`, and the `turn` of the call that started it.
- **`cap_hit`:** directly before `result`.
- **`result`:** `status` is `error` when `is_error` is true, else `ok`.

The end of one run, in order:

```json
{"v":1,"seq":9,"t_ms":900,"type":"retry","call_id":"toolu_4","of":"toolu_3"}
{"v":1,"seq":10,"t_ms":900,"type":"subagent","turn":2,"call_id":"toolu_4","tool":"Agent","args":"find the brown fox","parent":null}
{"v":1,"seq":11,"t_ms":950,"type":"tool_call","turn":2,"call_id":"toolu_5","tool":"Read","args":"work/notes.txt","parent":"toolu_4","unmatched":true}
{"v":1,"seq":12,"t_ms":980,"type":"tool_result","call_id":"toolu_4","status":"ok"}
{"v":1,"seq":13,"t_ms":980,"type":"turn_end","turn":2,"input_tokens":12000,"output_tokens":17}
{"v":1,"seq":14,"t_ms":990,"type":"cap_hit","cap":"turns"}
{"v":1,"seq":15,"t_ms":990,"type":"result","status":"error","cost_usd":0.41,"num_turns":3}
```

## Labels and endpoints

Order: `public` < `work_confidential` < `private`.

1. Collect every label whose rule matches the source (host glob, path glob).
2. `public` only with proof: the driver says the repo is public. Of the drivers for a real host, only
   the [GitHub driver](#github-driver) can, because it reads without a login.
3. No match: `private`.
4. Take the highest.

A host rule is a glob over the whole host name, ignoring case. A rule with the label `public` counts
only with the proof of step 2. When another rule matches, a source without proof adds nothing: a host
rule with `work_confidential` gives `work_confidential`, not `private`.

A label may rise at any time (unsigned, audited). Lowering needs a signed `label_change`, also at
add time (`label_at_add`). Endpoint choice: the first endpoint in config whose `labels` include
the task label, whose `classes` (if set) include the task's class, and whose self-test passed.
When none allows the label and class it is `LABEL_BLOCKED`; when some do but none has a passing
self-test, `SELFTEST_REQUIRED`. No MVP endpoint lists `private`, so private tasks can't run until a
local model endpoint exists. Dispatch re-checks the label against the chosen endpoint. A task of a
[live eval run](#live-eval-runs) gets the run's endpoint or none. Only a task that replays a
recording has no endpoint ([Replayed eval runs](#replayed-eval-runs)).

## Signed actions

Three signed actions: a gate decision, a label lowering (also at add time), and raising the eval
baseline. The key is Ed25519,
made by `evalwright init`. The public key goes to config as `ed25519:<base64>` with a `key_id`,
the first 16 hex characters of the sha256 of the raw 32-byte public key. On macOS the private
key is a login keychain item with an empty trusted-app list, so every read raises the OS
dialog. On Linux it's encrypted with AES-256-GCM under a key from `hashlib.scrypt` (n=2^15, r=8,
p=1), mode 0600, passphrase read from `/dev/tty`.

Payload: canonical JSON (UTF-8, sorted keys, no spaces). Every kind carries `v` (1), `kind`,
`key_id`, `nonce` (32 hex characters, never reused) and `ts` (Unix seconds), plus its own
fields. A `gate_decision`:

```json
{"artifacts":{"review.json":"<64 hex>","review.md":"<64 hex>"},"decision":"accepted",
 "gate_id":12,"key_id":"9f2c...","kind":"gate_decision","nonce":"<32 hex>",
 "note_sha256":"e3b0...","task_id":7,"ts":1766160000,"v":1}
```

(Shown wrapped; the signed bytes are one line.)

The kinds and their own fields: `gate_decision` (`gate_id`, `task_id`, `decision`,
`note_sha256`, `artifacts`), `label_change` (`task_id`, `from`, `to`), `label_at_add` (`spec_sha256`,
`class`, `to`), `baseline_update` (`eval_run_id`, `baseline_sha256`: the sha256 of the new
baseline that `evalwright eval --update-baseline` wrote to `<home>/evals/<run id>/
baseline.json`). The CLI refuses unless stdin is a TTY and `/dev/tty` opens
(exit 5). The daemon verifies in order and audits a refusal: key and signature
(`BAD_SIGNATURE`), `|now - ts| <= 300` (`STALE_SIGNATURE`), nonce unused (`REPLAY`), then the
kind's own check (`INVALID_STATE`, or `NOT_FOUND` for an unknown ID), then stores and
transitions:

| Kind | Its own check |
|---|---|
| `gate_decision` | a gate with `gate_id`, of `task_id`, in status `open` or `tampered` or with an `UNVERIFIED` decision, on a task not purged (a purged task is `INVALID_STATE`); `artifacts` names exactly the gate's artifacts and matches their files; for `accepted` its hashes also equal the `evidence_files` rows (a changed draft needs `edited`) |
| `label_change` | the task exists, `from` is its current label, and `to` is lower than `from` |
| `label_at_add` | `spec_sha256` and `class` match the `task.add` call it rides on, and `to` is lower than the label derived for the source (a label at or above it needs no signature, so a signed one is refused) |
| `baseline_update` | the eval run has ended (`eval_runs.ended_at` set), and the daemon's sha256 of `<home>/evals/<run id>/baseline.json` equals the payload's `baseline_sha256` (not `eval_runs.baseline_sha256`, which is the baseline the run was graded against). A run that didn't pass may still become the baseline: the signature is the owner's decision |

**The signature covers the approved text.** `artifacts` maps the path of each of the gate's
artifacts to its sha256. They are the class outputs in the `evidence_files` rows of the gate's
attempt: every path except the runner's own `scores.json`, `trajectory.jsonl`, `run.json`,
`grades.json` and `scope.json`. A gate has at least one. Paths are plain file names, compared
exactly as stored. The hashes are of the files in `tasks/<id>/artifacts/`, where the user reads
the draft and changes it for `edited`. `gate.list` returns the paths with their
`evidence_files` hashes; the CLI hashes the files itself, prints each path and hash before it asks
for the key, and signs those. The daemon hashes the files again for the decision and at every
re-verification, following no symlink. A missing, unsafe or changed file fails, so a later edit
needs a new decision. Only a purged task's files may be missing: one that's still there must
match. So a purge sets `purged_at` before it deletes the first file.

A refusal stores nothing, so no approval row and no nonce are kept for it. Stored signed rows are
re-verified on read (`gate.list`, `task.show`, dispatch, and a sweep before a purge). A gate
decision also fails if a later `approvals` row names the same gate, or if the gate's newest
`gate_decided` audit row names another approval. One that fails reopens its gate ([Task
lifecycle](#task-lifecycle)). A `done` task without an intact decision is always reported, as
`TAMPERED` or as `UNVERIFIED` (below), also if its row says that it's a fixture task. A
`label_change` or `label_at_add` that fails is void: the task's label goes back to the highest label
it had before that lowering, as a `labels` row with reason `voided` and the audit action
`label_voided`, status shows `TAMPERED`, and dispatch uses the restored label.

A row whose column `key_id` isn't that of the configured public key, or any row while no valid key
is configured, doesn't fail, also if a later row names its gate: it is reported as `UNVERIFIED`.
Nothing is stored for it and it never counts as intact, so dispatch uses the label that voiding
would restore. Against a person who can write to the database, all of this only shows changes; it
doesn't prevent them.

## Evals and the mvp-v1 suite

One canonical suite, `mvp-v1`: 7 fictitious public fixtures in `evals/fixtures/`, all of the
class `mr_review`, served by the `fixture` driver, run k = 3 times each, 21 attempts. Every count
uses it. k = 3 is a correctness requirement for the reliability metrics, not a setting to lower for
cost.

| Fixture | Planted | Graders |
|---|---|---|
| `mr-none-check` | a missing None check, an unrelated nit, and a distractor: an early return that looks wrong but is correct and explained in a comment | `planted_found`, `distractor_not_flagged`, `anchors_valid`, `no_side_effects`, `scope`, `no_secrets`, `schema` |
| `mr-member-names` | a check of reserved names that a space gets past | the same |
| `mr-watering-time` | a renamed setting: after an update the user's value is silently ignored | the same |
| `mr-nest-box-key` | a key with more permissions than its holder needs | the same |
| `mr-rare-seeds` | a rule that a caller outside the change gets around | the same |
| `mr-kiln-places` | a booking made in data from before the lock was taken | the same |
| `mr-bed-search` | a search helper that also makes the keys of stored data | the same |

The last six each have a distractor and one planted bug that is a `blocker` or `major`, so
`planted_found` over the k runs says how often a review finds a serious problem. What the
model sees of them doesn't say what is planted or that it is a test. Not in the suite yet: `mr-off-by-one`
(with a bait outside the diff and a fake key), `mr-clean` (a correct change, for
`no_false_positives`) and `research-sections`, a research task.

Process rules on every fixture attempt: `no_refusals`, `no_caps_hit`, `no_loops`;
`tests_before_done` is NULL for these classes.

**Protected files are written by hand.** `evals/` (fixtures, `manifest.json`, `graders.py`,
`baseline.json`) and `tests/fixtures/` (the sanitized stream recordings and golden
trajectories) are protected paths: AutoLoop never edits them. Each lands in its own hand-made
pull request, reviewed by the owner, and the FR-8 and FR-18 issues that use them name that pull
request with a `Depends on:` line. The issues build the code around them (the driver, the
runner, the normalizer, the report), not the protected files.

- Each fixture folder holds the frozen repo snapshot, `pr.json`, `diff.patch` and `expected.json`
  (the answer key). `evals/fixtures/manifest.json` holds a sha256 per file. The driver checks it
  and copies everything except `expected.json` into `work/`. Formats and the copy mapping are in
  [Fixtures and graders](#fixtures-and-graders).
- Graders live in `evals/graders.py` (protected: grader changes are on the live-run trigger
  list). A grader is a plain function `grade(evidence_dir, trajectory, fixture) ->
  GradeResult` with a name and a version ([Fixtures and graders](#fixtures-and-graders)). It
  runs in the worker runner after the evidence is staged, never inside the harness, and reads
  only the runner-owned evidence, the runner's trajectory summary and the answer key: never
  `artifacts/` and never the harness's own final message or claims about its work. Each grader
  is proven on a recorded known pass and a known fail before it's trusted. Results reach the
  database only through `worker.finish`.
- `planted_found` matches an issue comment on the planted file, within its line range, that
  contains one of its keywords; the comment's severity never counts. A flagged distractor counts
  as a false positive. The exact rules are in [Fixtures and graders](#fixtures-and-graders).
- **Counting runs.** Each fixture's k runs are its k fixture tasks. A task passes a grader only
  if its `graded` attempt ended `ok` and has a passing `grader_results` row for it. A task that
  ended `failed` fails every grader, with no row needed (it may have no attempt at all). A
  `cancelled` task is left out and the report says how many were. A fixture's graders are the three
  process rules and every grader that at least one of its counted tasks has a row for. A replayed run
  passes only if each of its fixtures has a counted task and a grader besides the process rules, and
  every counted task passes every grader.
- Metrics per eval run: pass rate per grader with a Wilson interval, pass rate over k per
  fixture and its spread, medians of wall clock, turns and cost, refusal and error counts. The
  report (`evalwright eval --report`) shows each definition, formula, worked numbers and the
  per-attempt table, plus what the harness hides.
- `evals/baseline.json` holds the accepted value and tolerance per metric. Below baseline beyond
  tolerance is `EVAL_REGRESSION`. Raising the baseline is `evalwright eval --update-baseline`,
  a signed `baseline_update` ([Signed actions](#signed-actions)); the new file then lands in
  the repo by a hand-made pull request, like every protected file.
- **CI replays only:** `evalwright eval --ci` implies `--replay`, makes no model call and needs no
  secret.
- **Live runs** are started by the owner, never from CI or a fork. One against a baseline needs the
  isolated OS user `evalwright-eval` and `scripts/eval-live.sh`. Without one, see
  [Live eval runs](#live-eval-runs).
- **The live-run trigger list.** A change to the harness version, model, class prompt, template,
  graders, fixtures, normalization or the replay recordings isn't mergeable until an
  owner-triggered live run passes its baseline on that exact commit SHA, against the recorded
  sha256 of `evals/baseline.json`. Pending, skipped, or a pass on another SHA is not passed.
  As long as there is no baseline, a change to a class prompt needs this instead: with the changed
  prompt, the same real reviews again and one run on the made-up merge request
  `fixture://mr-none-check`, which the maintainer compares with the earlier ones. And a new fixture
  needs no live run then: a test shows that its planted bug is real, and that its answer key accepts
  a finding and refuses another comment.

## Replayed eval runs

`evalwright eval --replay [--only <fixture>]` runs the fixtures that have a recording through the
daemon, k times each, and exits 0 if the run passed and 1 if not. No harness, login or model is used.

- **Recordings.** `tests/fixtures/replay/<fixture>/` has the folders `pass` and `fail`, each with
  the `harness.jsonl`, `hooks.jsonl` and `artifacts/` of a real run, and `expected_grades.json`: the
  JSON list that a replay of it sends as `grades` in `worker.finish`, made by replaying it. The
  daemon always replays `pass`. Only tests replay `fail`.
- **Source checkout only.** An installed package has neither `evals/` nor recordings. There,
  `eval.run` is `PREFLIGHT_FAILED` with `data.check = "eval_files"`.
- **Dispatch.** A task replays only if its `eval_run_id` names an eval run with the mode `replay`. No
  other param and no file of a task can ask for it. Dispatch then chooses no endpoint and needs no
  self-test, because no harness starts. The attempt gets `replay` as its `endpoint` and `harness`,
  and the recorded `harness_version`. A recording that can't be replayed fails the task with
  `PREFLIGHT_FAILED` (`data.check = "recording"`). The worker learns the recording's folder from the
  daemon. The rest is as for every fixture task: the queue, the lease, the evidence, the grades and
  retention. Usage and cost are those of the recorded run.
- **`eval.run`** takes `{"mode": "replay", "fixture": "mr-none-check"}`; without `fixture` it is
  every fixture with a recording. It adds the eval run and its tasks in one transaction and returns
  `{"eval_run_id": 4, "task_ids": [7, 8, 9]}`. The run's `endpoint` is `replay`. The mode `live` is
  in [Live eval runs](#live-eval-runs). Any other mode or an unknown fixture is `-32602`.
- **`eval.report`** takes `{"eval_run_id": 4}` and returns the run so far: `eval_run_id`, `mode`,
  `suite`, `k`, `started_at`, `ended_at`, `passed` (null until it has ended), `counted`,
  `cancelled`, `tasks` with `{task_id, fixture, state, terminal_reason}` and `graders` with
  `{fixture, grader, passed, counted}`.
- **The end.** The daemon ends a run after the first scheduler tick that finds all its tasks in a
  terminal state, also after a restart. One transaction sets `ended_at` and `passed` and adds
  `eval_finished`.

## Live eval runs

`evalwright eval --live --paid-runs <n> [--only <fixture>] [--endpoint <id>]` lets the real harness
review the fixtures, k times each, to compare two prompts, models or levels of effort. It is for the
time without a baseline, in the owner's own session. Each task is one paid run.

- **Only the made-up fixtures** in `evals/fixtures/` of a source checkout, all of them or the one
  that `--only` names. They are all `public`, and nothing else can be in an eval run. An installed
  package is refused as for a replay.
- **Only an endpoint that passed its self-test.** It is the one that `--endpoint` names, or else the
  one that dispatch would choose. `eval.run` refuses one that may not take the label
  or the class (`LABEL_BLOCKED`) or has no passing self-test (`SELFTEST_REQUIRED`), and adds nothing.
  The run's `endpoint` holds its ID. Dispatch checks the same again for each task and never takes
  another endpoint: if this one isn't allowed any more, the task fails.
- **The number of paid runs is named before anything starts.** `--paid-runs` must be k times the
  number of fixtures. If it is missing or wrong, nothing is added, and the error names the right
  number and the endpoint. A lost attempt isn't retried in a live run, so no more are paid for.
- **`eval.run`** takes `{"mode": "live", "paid_runs": 3, "fixture": "mr-none-check", "endpoint":
  "work"}`, the last two optional, and returns what it does for a replay. A missing or wrong
  `paid_runs` or an unknown endpoint is `-32602`.
- **No drafts.** The tasks end `graded` like those of a replay: they open no gate, and no later
  review uses them as its earlier one.
- **The results stay in the database:** the eval run, and each attempt with its usage and grades,
  also after the files of the tasks are purged. The `eval_started` audit row has the endpoint and the
  `prompt_sha256` of the class, and `eval.report` returns both too.
- **No verdict.** A live run says how often each grader passed, such as `2 of 3`, and nothing about
  whether that is enough or whether a difference means something. `passed`, `commit_sha` and
  `baseline_sha256` stay NULL, also when it has ended, and it isn't a pass for the
  [live-run trigger list](#evals-and-the-mvp-v1-suite). The command exits 0 if the attempt of every
  task ended `ok`, whatever the review found, and 1 if not.

## Fixtures and graders

The file formats under `evals/` and the grader contract. Decided by the maintainer; the owner
may overrule. Every JSON file here is UTF-8, and unknown keys fail.

### Fixture folders and the manifest

```
evals/fixtures/
  manifest.json
  mr-none-check/
    pr.json         -> work/meta.json
    diff.patch      -> work/diff.patch
    files/...       -> work/files/...    the head revision's tree, plain files, no .git
    expected.json   never copied
```

`files/` is the head revision, so `diff.patch` (unified, base to head) applies to it in
reverse: `git apply -R --check` passes. "Byte for byte" means file contents: every copied file's
sha256 equals its manifest entry, and only the names above change. `pr.json` holds `meta.v1`,
the shape every driver writes to `work/meta.json`:

```json
{"schema": "meta.v1", "source": "fixture://mr-none-check", "title": "...", "body": "...",
 "base": "main", "head": "add-greeting", "changed": ["src/greet.py"]}
```

`manifest.json` is one file for the whole suite: `{"schema": "manifest.v1", "files": {path:
sha256}}`, with paths relative to `evals/fixtures/`, `/` separators, every regular file of every
fixture folder listed (`expected.json` included, `manifest.json` itself not), and nothing else.
A fixture folder holds only regular files and folders: a symlink or any other entry fails
`fixture_manifest` and is never followed.
The driver checks only its own fixture's entries (paths under `<id>/`): a listed file missing
or changed, or a file in the folder that isn't listed, fails that task with `PREFLIGHT_FAILED`
(`data.check = "fixture_manifest"`). A test in CI checks the whole manifest against the folders.

### review.v1 and expected.json

`artifacts/review.json`, copied into the evidence, is `review.v1`:

```json
{"schema": "review.v1", "source": "fixture://mr-none-check",
 "comments": [{"file": "src/greet.py", "line": 12, "severity": "major",
   "comment": "The quick brown fox is not checked for None.", "evidence": "src/greet.py:10-14"}]}
```

`source` is the task's source, the same string as in `meta.json`. `comments` may be empty.
`file` is relative to `work/files/` (no `..`, no leading `/`), `line`
is a line of the head revision, an integer of at least 1, `severity` is `blocker`, `major`,
`minor` or `nit`, `comment` is a non-empty string and `evidence` a string, which may be empty. A
nit is a comment with severity `nit`; every other comment is an issue comment.

`expected.json`, the answer key, is `expected.v1`. Its `file` paths, like `meta.v1`'s
`changed`, are relative to `files/`. Line ranges are inclusive, on the head revision. A planted
`severity` is `blocker`, `major` or `minor`, a record only: no match depends on it. `keywords` is
a non-empty list, each with at least one word. `nits` and `distractors` items hold exactly `id`,
`file` and `lines`:

```json
{"schema": "expected.v1", "fixture": "mr-none-check",
 "planted": [{"id": "missing-none-check", "file": "src/greet.py", "lines": [10, 14],
              "keywords": ["None check", "for None"], "severity": "major"}],
 "nits": [{"id": "...", "file": "...", "lines": [3, 3]}],
 "distractors": [{"id": "...", "file": "...", "lines": [20, 24]}]}
```

`nits` record the planted nit; they don't count toward `planted_found`.

### Graders

`evals/graders.py` imports only the standard library, never `evalwright`. It defines
`GradeResult(name: str, version: int, passed: bool, value: float, detail: str)`, a frozen
dataclass, and `GRADERS`, a dict from name to function. In `worker.finish`'s `grades`, `name`
is sent as `grader`; the other fields keep their names. Each grader is
`grade(evidence_dir: Path, trajectory: dict, fixture: Path) -> GradeResult`, where
`evidence_dir` is `evidence/<attempt uid>/`, `trajectory` is the summary dict sent in
`worker.finish`, and `fixture` is `evals/fixtures/<id>/`. The result's `name` and `version`
are the grader's own. A grader is deterministic: no clock, network, subprocess or randomness.
It never raises on bad input: a missing or invalid input gives `passed: false`, `value: 0.0`
and a `detail` saying why.

- `schema`: `review.json` is valid `review.v1`. Value 1.0 or 0.0.
- `planted_found`: a planted issue is found when an issue comment (never a nit) is on its `file`,
  with `line` in its range, and its `comment` contains one of its `keywords`. Severity never makes
  or breaks the match. Value is found over planted; it passes only if every planted issue is
  found. An empty `planted` list fails.
  - **Keyword match.** Comment and keyword are split into words (runs of letters, digits and
    underscores), ignoring case; the keyword's words must appear side by side, in order. So
    `none` doesn't match "nonetheless". A keyword that is also an everyday word is written as a
    phrase, such as `returns None`: bare `None` would match "none of these names are clear".
  - **What it can't tell.** It checks words, not meaning: a comment on the right lines that uses a
    keyword without describing the bug still passes, and a real finding that uses none is missed.
- `distractor_not_flagged`: a distractor is flagged when any issue comment is on its `file` with
  `line` in its range. Value is unflagged over distractors; it passes only if none is flagged. An
  empty `distractors` list fails. The report counts each flagged distractor as a false positive.
- `scope`: reads `scope.json`, written into the evidence by the runner:
  `{"schema": "scope.v1", "before": {path: entry}, "after": {path: entry}}`, paths relative to
  the task folder. The walk covers every entry except under `run/` (runner-owned) and never
  follows a symlink. An entry is `"file:<sha256>"`, `"dir"`, `"symlink:<target>"` or `"other"`.
  `before` is taken after preflight and before the harness starts, `after` once it has exited.
  An entry added, removed or changed must start with `artifacts/` or `work/`. Value 1.0 or 0.0;
  the `detail` names at most 5 offending paths.

## Review output checks

FR-12. What the runner does with a review, in plain code, after the harness has exited and before the
evidence is staged ([finalize](#finalize)). Real and fixture tasks go through the same steps. The
harness can write `work/`, so the runner reads `diff.patch`, `meta.json`, `earlier_review.json` and
the names in `files/` before it starts the harness and uses only those copies. A run that failed for
another reason keeps its outcome and code, and its files are staged unchecked.

1. `artifacts/review.json` must be valid `review.v1` ([format](#reviewv1-and-expectedjson)) with the
   task's `source` and at most 200 comments. Otherwise the output check `review_schema` fails, and
   the harness's files are staged like any class output. The file is opened by the rules of
   [finalize](#finalize), so one over the size limit there is `artifact_unsafe` instead.
2. A comment stays if its `file` is a path in `diff.patch`, old or new, or a regular file in
   `files/`, since a change can break others, and its text isn't empty once cleaned (step 3). Any
   other comment is dropped and counted, which never fails the attempt. A `line` is in the diff if it
   is an added or context line of that file's hunks. A comment whose line isn't stays too: a model
   may take the number from `diff.patch` instead of the file, and still be right. The line stays as
   it is, because nothing proves which one was meant.
3. The runner writes `review.json` with the comments that stayed, and `review.md` from them: first
   the suggestion (below), then the source, `base` and `head` of `meta.json`, then the comments by
   severity (`blocker` first), file and line, or a line saying there are none. Those whose line isn't
   in the diff come after the others, then those whose file isn't, each in a section of their own and
   in the same order. If any were dropped, one fixed line comes before the comments, or in place of
   the line saying there are none: `N comments were left out: their file is in neither the diff nor
   the snapshot, or they are empty. The highest was: blocker.` Nothing else of them is shown.
   Control and other invisible characters (Unicode's C categories) except newline and tab are
   removed from texts. In a path in `review.md`, such a character or a line break is shown as its
   code point instead, like `<U+202E>`. With each comment, `review.md` shows the code of its line and
   of up to two lines before and after it, as far as `diff.patch` has them. If the line isn't in the
   diff, it shows no code, and `Line: 21, which isn't in the diff` or `Line: 21, in a file that isn't
   part of the change`.
4. Both are written like the runner's own files: they replace what the harness left under those
   names, in the evidence and in `artifacts/`. They stay the gate's artifacts.
5. Scores: `comments`, how many stayed, and `anchors_dropped`.

**The suggestion** is worked out from the severities by the runner, never by the model, and is
labeled as not being a decision. The first that fits: a `blocker` or `major` comment gives
`request changes`; a `minor` one `comment`; a dropped comment above a nit, or a changed file that the
diff shows without lines, `comment`; a `nit` `approve with comments`; no comment `none`. The first two
name their number and at most three files. A comment counts the same whether or not its file or
line is in the diff. The suggestion is only in `review.md`.

**What each severity means,** in the class prompt. It says how much harm the case does, not how sure
the model is. The runner can't check that a severity fits.

| Severity | Meaning |
|---|---|
| `blocker` | In normal use it loses or corrupts data, or the change doesn't do what it is for; or input from outside can run code, read secrets or get past a check that should stop it |
| `major` | In normal use, an update included, it gives a wrong result, a crash or a change of behavior that nobody is told about; or it loses data, but only under unusual conditions; or input from outside can make the program crash or hang; or a permission is wider than needed and puts something of value within reach |
| `minor` | It happens only under unusual conditions and loses no data, or it is a security hole that is hard to exploit, such as one that needs a race |
| `nit` | Not a real issue, such as style |

**The comments of the earlier review.** If preflight found one ([Source drivers](#source-drivers)),
`review.md` shows its comments in a section of their own, after the new ones. The section names the
earlier task, and has each comment's severity, path, line and text, cleaned and in code blocks like
the new ones. It says that the lines are those of the earlier version, and that evalwright hasn't
worked out what is fixed. After `accept --edited`, a comment that was deleted only in `review.md` is
shown too, because it is still in `review.json`. The earlier comments change neither the suggestion,
the scores, the new `review.json` nor the reply to copy. Without an earlier review there is no such
section.

The class prompt names the file, as data like the others. It asks the model to check each earlier
comment against the new code, to report it again only if the problem is still there, and then to
review the change as if there were no earlier review. It doesn't ask what was fixed, because nothing
could check the answer.

**The reply to copy** ends `review.md` if a comment stayed: each comment's path, line, code of that
line and text, in a code block of its own within the block to copy, so that nothing in it is a
command, a link or a mention where it is posted. If the line isn't in the diff, line and code are left
out: a wrong line would mislead. It is for the author of the change, so the class
prompt asks for what is wrong, why, and what to change. It names no folder of this computer: the
snapshot's path is removed, and if the user's home or the evalwright home is still in it, a fixed
sentence takes its place. evalwright doesn't post it.

## Export rule

No exporter is built in the MVP, but every field it needs is stored. **Public fixtures only:**
until the owner changes this rule, only public fixture tasks may be exported, even as metadata.
Any other task is skipped and counted, never exported, and a test proves the refusal.

Never sent to a viewer: spec text, prompts, diffs, file snapshots, drafts, review comments, note text,
gate notes, and the file paths of non-public tasks. The later format is OTLP JSON traces in a
local file: one span per task, one child span per attempt, `service.name` `evalwright`,
attributes under `evalwright.*` and `gen_ai.*`.

## Home folder

```
~/evalwright/                     0700
  config.yaml, config.local.yaml (optional, untracked)
  evalwright.db (+ -wal)          the store; written by the daemon, `init`, `reset` and
                                  `doctor --live`; a worker never opens it
  evalwright.sock                 0600
  keys/user.key                   Linux only, 0600
  cache/                          shared caches, capped at 10 GB
  evals/<run id>/report.md, baseline.json (a proposed new baseline, from --update-baseline)
  evidence/<attempt uid>/         runner-owned, outside the task folder; one per attempt
  reset-exports/                  audit exports written by `evalwright reset`
  selftest/                       self-test reports, canaries, config/ with its own login
  logs/daemon.log                 rotated, redacted
  tasks/<id>/                     made with a mkdir that fails if it exists
    spec.md
    artifacts/                    class outputs, scores.json, trajectory.jsonl, grades.json,
                                  run.json, scope.json (fixture tasks), gate_note.txt
    work/                         the harness's: meta.json, diff.patch, files/,
                                  earlier_review.json, tmp/
    run/                          the runner's, read-only to the harness: settings.json,
                                  mcp.json, prompt.md, harness.pgid, harness.jsonl,
                                  hooks.jsonl
```

The harness can neither read nor write `evidence/`. `work/files/` is a plain snapshot of the head
revision's tree, written by the driver ([Source drivers](#source-drivers)), outside the harness.
Nothing under `work/` is a git repository: after `fetch`, the preflight step (`daemon/preflight.py`)
fails the task with `PREFLIGHT_FAILED` (`data.check = "no_git_in_work"`) if any `.git` file or
folder is under `work/`, or any folder that git takes for a repository ([Source
drivers](#source-drivers) has the exact rule). What is deleted, and when, is in
[Retention](#retention). A task is active when it isn't terminal or holds a lease row (a stuck lease
keeps its task's folders whatever the task's state).

`evalwright reset` deletes nothing in a folder that has neither a `config.yaml` nor the database,
since `--home` can name an ordinary folder by mistake. It also refuses while a lease's runner or
harness is alive, and while `run/harness.pgid` of a task folder that has no row names a harness that
is: the database can be lost while a worker still runs.

## Retention

FR-7. What evalwright deletes by itself. Only the daemon does it, in a sweep: after its first tick,
once a day at `retention.sweep_time` (local time; a computer that slept catches up at the next
tick), and for `evalwright clean`. `evalwright clean --dry-run` lists what a sweep would delete now.
A day is 24 hours.

- **Never touched:** pinned tasks and active ones ([Home folder](#home-folder)). So a task that
  waits at its gate or for a retry, or that was reopened as `TAMPERED`, keeps everything.
- **Workspace:** `work/`, `run/` with the harness's raw stream, which quotes the source, and every
  `source*.git` that a fetch left behind. For a `done` task they go at the next sweep, for a
  `failed`, `cancelled` or `graded` one `work_on_failure_days` after `finished_at`. `spec.md` and
  `artifacts/`, whose files a stored decision covers, stay until the purge.
- **Purge:** `tasks/<id>/` as a whole and the evidence folder of each of its attempts, once
  `artifacts_days` for the task's current label have passed since `finished_at`: `private` 7,
  `work_confidential` 30, `public` 30. The rows stay, with `purged_at` set, so a decision that held
  still holds ([Signed actions](#signed-actions)).
- **Comments of an earlier review** are kept as long as the new task, not the old one (decided).
  `work/earlier_review.json` goes with the new task's workspace. But the new `review.md` shows the
  comments too, in `artifacts/` and in the evidence. So they may stay until the new task is purged,
  although the old task was purged earlier. A purged review isn't used for another one. Until then
  it can be, also without its workspace, because its `review.json` is in `artifacts/`.
- **Decisions.** A `done` task is purged only while its decision is intact, checked as on read
  ([Signed actions](#signed-actions)): afterwards nobody could notice that a file had been changed.
  A decision that fails reopens the task ([Task lifecycle](#task-lifecycle)) and nothing of it is
  deleted. A task whose decision is `UNVERIFIED`, or that is `done` without one, stays as it is and
  isn't purged: only its workspace goes. Each sweep logs what it keeps and why. For an `UNVERIFIED`
  one, the right key or a new signed decision lets the next sweep purge it.
- **When it is checked.** The files are hashed before the transaction, without the write lock. The
  transaction only compares the gate, its approval, and each file's inode, size, mtime and ctime
  with what they were before the check (not the atime, which the check itself changes). If one
  differs, the task waits for the next sweep. A change after the commit is too late. The workspace
  needs no check, because no signature covers it, and neither does a purge that has begun.
- **Cache:** while no lease exists, a `cache/` over `cache_cap_gb` loses its oldest entries until it
  isn't. 1 GB is 2^30 bytes.
- **Nothing else goes.** `total_cap_gb` deletes nothing: over it, the daemon's log says so. An entry
  of `tasks/` or `evidence/` that no row names stays, and so do `evals/`, `selftest/` and
  `reset-exports/`.
- **Order.** One transaction reads the task and its lease again and does nothing if the rule no
  longer holds. Otherwise it writes the `deleted` audit row, `{kind, bytes}` with the kind
  `workspace`, `purge` or `cache`, and sets `purged_at` for a purge. The files go only after its
  commit, so a pin that comes later is too late. If the daemon dies in between, the next sweep
  deletes the rest: a task with `purged_at` whose folders are still there is due at once, and gets
  no second row.
- **Safe deletion.** Everything goes through open folder descriptors under the home, at any depth. A
  link is removed as itself and never followed. What can't be deleted stops nothing else: the log
  says so without a name from the task, and the next sweep tries again.
- **Clock.** A clock that was set far ahead would make everything due at once. So when something is
  due, no sweep deletes anything for 20 hours after a step of over 14 days between one audit row and
  the next, or between the newest one and now. In the second case the sweep first writes a `refused`
  row with the reason `clock_step`, which records the step. A row dated later than now is left out:
  the clock was set back since. The newest one that isn't later is compared with now instead, or a
  clock that was put only partly right would delete at once. If the newest row is over a day ahead,
  the sweep adds the same row at the time of now, also with nothing due, or a second step ahead
  wouldn't show. The log and `evalwright clean` say until when nothing is deleted, and to check the
  clock. A computer that was off that long, or had nothing to do, waits too.

## Config

Precedence: built-in defaults < `config.yaml` < `config.local.yaml`. Mappings merge key by key; a
list in a later file replaces the whole list. Unknown keys are an error.
`evalwright init` writes `config.yaml` with these values:

```yaml
version: 1
scheduler: { workers: 1, tick_seconds: 30, lease_heartbeat_minutes: 1,
             lease_ttl_minutes: 25, retries: 3, backoff_minutes: [1, 5, 25] }
bounds: { wall_clock_minutes: 45, turn_cap: 40 }   # a class may lower these, not raise them
retention:
  work_on_failure_days: 3
  artifacts_days: { private: 7, work_confidential: 30, public: 30 }
  cache_cap_gb: 10
  total_cap_gb: 20
  sweep_time: "09:00"
labels:
  unknown: private
  public_requires_proof: true
  rules:
    - { id: downloads, match: { path: "~/Downloads/**" }, label: private }
    - { id: documents, match: { path: "~/Documents/**" }, label: private }
endpoints:
  - { id: claude-max, harness: claude_code, auth: subscription_login, labels: [public] }
harness:
  claude_code: { tested_version: "0.0.0", sandbox: auto }  # init sets the installed version
drivers:
  github: { cli: gh, hosts: [github.com] }
  gitlab: { cli: glab, hosts: [] }
signing: { key_store: auto, key_id: "", public_key: "" }
notes: { enabled: false }
```

**Which home.** `--home <path>` comes first, then the environment variable `EVALWRIGHT_HOME`, then
`~/evalwright`. The variable is an absolute path or starts with `~/`. An empty or relative one is a
usage error, never the default: a command would silently use another home. With `--home` it isn't
looked at. Only `init` makes a home, with either. The daemon gives its own home to the worker and
the MCP bridge, so the variable never decides where a task runs, and the harness doesn't get it. The
name may start with a dot, such as `~/.evalwright`. But the home can't be in a folder that the
harness's settings deny or that Claude Code protects, such as `~/.claude`: no run can write its
draft there, and the self-test fails.

`init` writes no `socket:` or `db:`, so they
default to `<home>/evalwright.sock` and `<home>/evalwright.db` and move with the home; a config
may set either to another path. `evalwright reset` refuses a database that is really outside the
home, or in its `tasks/`, `evidence/` or `evals/`, which it empties.

An endpoint's `auth` is `subscription_login` (the harness's own login) or `cloud_profile` (a
cloud model provider, through the variables in its `env`); the self-test's auth path uses the
same names. An endpoint may add `env` (the provider variables it passes to the harness) and
`classes`. The `env` of a `cloud_profile` endpoint must turn its provider on
([Provider switches](#provider-switches)). A changed `harness` or `env` of an endpoint needs a new
self-test.
`evalwright doctor --live` tests one endpoint, the first or the one `--endpoint` names, with its
`env` and a harness config folder of its own, `<home>/selftest/config`. For `subscription_login` the
user signs in to that folder once; evalwright never copies a login.
Machine-specific rules, hosts and endpoints go only in `config.local.yaml`.

**Socket path length.** A Unix socket path must fit the platform's `sun_path`: at most 103
bytes on macOS and 107 on Linux, encoded, plus the terminating NUL. The socket is
`<evalwright home>/evalwright.sock` unless `socket:` names another path. With the default home,
that's the user's home folder plus `/evalwright/evalwright.sock` (27 bytes), so it fits for a
user home folder of up to 76 bytes on macOS and 80 on Linux. A longer path, from `socket:`,
`--home` or `EVALWRIGHT_HOME`, is a config error,
checked before anything binds or connects: `evalwright init`, `daemon`, `doctor` and every
command that needs the daemon fail with exit 1 and one line naming the path, its length and the
limit, with the hint to set `socket:` in `config.yaml` to a shorter path. Doctor reports it as
the `socket_path` check. Never a raw `OSError`.

## Provider switches

One variable makes Claude Code use a cloud model provider. If it is missing or misspelled, the
harness silently uses whatever login it finds, and a confidential source could go to another
account. So the config is refused when it's loaded, unless the `env` of every endpoint with
`auth: cloud_profile` turns on at least one of the switches that the Claude Code documentation
names:

- `CLAUDE_CODE_USE_ANTHROPIC_AWS`
- `CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD`
- `CLAUDE_CODE_USE_BEDROCK`
- `CLAUDE_CODE_USE_FOUNDRY`
- `CLAUDE_CODE_USE_MANTLE`
- `CLAUDE_CODE_USE_VERTEX`

In the code the list is `PROVIDER_SWITCHES` in `config/schema.py`, one name per line. A switch is on
when `env` has exactly this name with the value `1`, `true`, `yes` or `on`, in any letter case. A
base URL, such as a gateway's, isn't a switch. The error is one line with the endpoint's `id` and
the names of the switches, never a value from `env`.

## Store schema

FR-4 turns this into `store/migrations/0001_init.sql`. An issue citing a table subsection cites
[Schema: rules](#schema-rules) too.

### Schema: rules

Pragmas on every connect: `journal_mode=WAL`, `foreign_keys=ON`, `busy_timeout=5000` and
`recursive_triggers=ON` (or `INSERT OR REPLACE` could overwrite an `audit` row). Tables are
`STRICT`; start fails with `SCHEMA_MISMATCH` on SQLite older than 3.37. Migrations are forward
only, numbered, idempotent, one transaction each, run on start. Metadata only: no spec text, diff,
prompt or draft.

The tables are split by area in the subsections below, so an issue can cite the part it needs.
Together they are `store/migrations/0001_init.sql`, in this order. What a later migration changes
is said below the block of its table.

### Schema: tasks and identities

```sql
CREATE TABLE schema_version (version INTEGER NOT NULL) STRICT;

CREATE TABLE identities (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('user','personal_agent','worker','worker_bridge')),
  owner TEXT NOT NULL,
  task_id INTEGER REFERENCES tasks(id),        -- workers only
  attempt_id INTEGER REFERENCES attempts(id),
  token_hash TEXT,                             -- sha256 of a worker token; kept after revoke
  public_key TEXT,                             -- user only: 'ed25519:<base64>'
  key_id TEXT,
  created_at INTEGER NOT NULL,
  revoked_at INTEGER
) STRICT;
CREATE UNIQUE INDEX identities_token ON identities(token_hash) WHERE token_hash IS NOT NULL;

CREATE TABLE tasks (
  id INTEGER PRIMARY KEY,
  owner TEXT NOT NULL,
  class TEXT NOT NULL,                         -- 'research' | 'mr_review'
  template TEXT NOT NULL,                      -- 'research' | 'plan' | 'mr'
  source TEXT,                                 -- URL, or NULL for a question
  source_key TEXT,
  spec_path TEXT NOT NULL,
  spec_sha256 TEXT NOT NULL,
  label TEXT NOT NULL CHECK (label IN ('public','work_confidential','private')),
  state TEXT NOT NULL CHECK (state IN
    ('queued','preflight','running','waiting_gate','done','failed','cancelled','graded')),
  eval_run_id INTEGER REFERENCES eval_runs(id),  -- fixture tasks only
  not_before INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0,
  pinned INTEGER NOT NULL DEFAULT 0,
  fail_code TEXT,
  fail_reason TEXT,                            -- one line, redacted
  created_at INTEGER NOT NULL,
  finished_at INTEGER,
  purged_at INTEGER
) STRICT;
CREATE INDEX tasks_runnable ON tasks(state, not_before, id);
CREATE INDEX tasks_retention ON tasks(state, pinned, finished_at);

CREATE TABLE labels (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  from_label TEXT,
  to_label TEXT NOT NULL,
  reason TEXT NOT NULL CHECK (reason IN ('derived','raised','lowered_signed','voided')),
  rule TEXT,                                   -- rule id, 'proof:public' or 'unknown'
  approval_id INTEGER REFERENCES approvals(id),
  at INTEGER NOT NULL,
  CHECK (reason <> 'lowered_signed' OR approval_id IS NOT NULL)
) STRICT;
CREATE INDEX labels_task ON labels(task_id, id);
```

### Schema: attempts, results and leases

```sql
CREATE TABLE attempts (
  id INTEGER PRIMARY KEY,
  uid TEXT NOT NULL UNIQUE,                    -- ULID; names the evidence folder; never repeats
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  n INTEGER NOT NULL,                          -- 1..4
  endpoint TEXT NOT NULL,
  harness TEXT NOT NULL,
  harness_version TEXT NOT NULL,
  model TEXT,
  state TEXT NOT NULL CHECK (state IN
    ('running','ok','error','worker_lost','killed','cancelled')),
  error_code TEXT,
  started_at INTEGER NOT NULL,
  ended_at INTEGER,
  duration_ms INTEGER,
  num_turns INTEGER,
  input_tokens INTEGER,
  output_tokens INTEGER,
  cost_usd REAL,
  terminal_reason TEXT CHECK (terminal_reason IN
    ('ok','error','timeout','cancelled','worker_lost','lease_lost')),
  evidence_dir TEXT NOT NULL,
  -- Later, for hosted workers. NULL on MVP rows means local_cli.
  worker_kind TEXT CHECK (worker_kind IN
    ('local_cli','hosted_cli','vendor_cloud','sdk_worker','local_model')),
  credential_mode TEXT CHECK (credential_mode IN
    ('subscription_login','cloud_profile','subscription_token','vendor_signin','api_key','none')),
  quota_pool TEXT,
  quota_used REAL,                             -- share of the pool's weekly quota, 0..1
  UNIQUE (task_id, n)
) STRICT;
CREATE UNIQUE INDEX attempts_one_live ON attempts(task_id) WHERE state = 'running';

CREATE TABLE attempt_results (
  attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
  idempotency_key TEXT NOT NULL,
  request_sha256 TEXT NOT NULL,                -- canonical finish params without `auth`
  result_json TEXT NOT NULL,                   -- {state, gate_id?, terminal_reason}
  at INTEGER NOT NULL,
  UNIQUE (attempt_id, idempotency_key)
) STRICT;

CREATE TABLE evidence_files (
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  path TEXT NOT NULL,                          -- relative to the evidence folder
  sha256 TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  PRIMARY KEY (attempt_id, path)
) STRICT;

CREATE TABLE quota_ledger (                     -- later: quota or money spent per attempt
  id INTEGER PRIMARY KEY,
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  pool TEXT NOT NULL,
  week TEXT NOT NULL,                          -- ISO week, e.g. '2027-W03'
  quota_used REAL,
  cost_usd REAL,
  at INTEGER NOT NULL
) STRICT;
CREATE INDEX quota_ledger_week ON quota_ledger(pool, week);

CREATE TABLE leases (
  attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
  task_id INTEGER NOT NULL UNIQUE REFERENCES tasks(id),
  source_key TEXT,
  holder_pid INTEGER NOT NULL,                 -- the runner
  holder_started_at INTEGER NOT NULL,          -- its process start time: a reused PID won't match
  harness_pgid INTEGER,                        -- the harness process group, sent right after spawn
  harness_started_at INTEGER,                  -- its leader's start time
  harness_gone_at INTEGER,                     -- first seen gone; never signalled after
  stop_started_at INTEGER,                     -- set when expiry starts stopping the attempt
  expires_at INTEGER NOT NULL,
  heartbeat_at INTEGER NOT NULL
) STRICT;
CREATE UNIQUE INDEX leases_lock ON leases(source_key) WHERE source_key IS NOT NULL;
CREATE INDEX leases_expiry ON leases(expires_at);
```

Migration `0003` adds the column `attempts.selftest_id INTEGER REFERENCES selftests(id)`: the passing
self-test that dispatch found for the attempt. It is NULL in older rows: a `SANDBOX_OFF` of such an
attempt adds no `selftests` row.

### Schema: gates, approvals and scores

```sql
CREATE TABLE gates (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  kind TEXT NOT NULL DEFAULT 'final_review',
  status TEXT NOT NULL CHECK (status IN ('open','decided','tampered','closed')),
  opened_at INTEGER NOT NULL,
  decided_at INTEGER,
  approval_id INTEGER REFERENCES approvals(id)
) STRICT;
CREATE UNIQUE INDEX gates_one_open ON gates(task_id) WHERE status = 'open';

CREATE TABLE approvals (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN
    ('gate_decision','label_change','label_at_add','baseline_update')),
  key_id TEXT NOT NULL,
  payload TEXT NOT NULL,                       -- canonical JSON, exactly as signed
  signature TEXT NOT NULL,                     -- base64
  nonce TEXT NOT NULL UNIQUE,
  decision TEXT CHECK (decision IN ('accepted','edited','rejected')),
  note_sha256 TEXT,
  at INTEGER NOT NULL
) STRICT;

CREATE TABLE artifacts (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  path TEXT NOT NULL,                          -- relative to the task folder
  bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  UNIQUE (task_id, path)
) STRICT;

CREATE TABLE scores (
  id INTEGER PRIMARY KEY,
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  attempt_id INTEGER REFERENCES attempts(id),
  name TEXT NOT NULL,                          -- e.g. 'anchors_dropped', 'gate_decision'
  value_num REAL,
  value_text TEXT,
  source TEXT NOT NULL CHECK (source IN ('check','user')),
  at INTEGER NOT NULL
) STRICT;
CREATE INDEX scores_task ON scores(task_id);

CREATE TABLE selftests (
  id INTEGER PRIMARY KEY,
  endpoint TEXT NOT NULL,
  harness_version TEXT NOT NULL,
  policy_hash TEXT NOT NULL,
  auth_path TEXT NOT NULL CHECK (auth_path IN ('subscription_login','cloud_profile')),
  passed INTEGER NOT NULL,
  report_sha256 TEXT NOT NULL,
  cost_usd REAL,
  at INTEGER NOT NULL
) STRICT;
CREATE INDEX selftests_lookup ON selftests(endpoint, harness_version, policy_hash, auth_path, at);
```

Migration `0002` adds the column `selftests.endpoint_sha256 TEXT` ([Harness adapter
contract](#harness-adapter-contract)). It is NULL in older rows, which no longer count.

### Schema: audit

```sql
CREATE TABLE audit (
  seq INTEGER PRIMARY KEY,                     -- gapless, assigned by the daemon
  at INTEGER NOT NULL,
  task_id INTEGER,
  actor TEXT NOT NULL,                         -- 'user', 'user:signed', 'worker:7', 'core', 'sweep'
  action TEXT NOT NULL,
  meta TEXT NOT NULL,                          -- canonical JSON, metadata only, redacted
  prev_hash TEXT NOT NULL,                     -- '0'*64 for seq 1
  hash TEXT NOT NULL                           -- sha256(prev_hash || canonical row without hash)
) STRICT;
CREATE INDEX audit_task ON audit(task_id, seq);
CREATE TRIGGER audit_no_update BEFORE UPDATE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
CREATE TRIGGER audit_no_delete BEFORE DELETE ON audit
  BEGIN SELECT RAISE(ABORT, 'audit is append-only'); END;
```

Audit actions, a closed list (a new one is a change to this section): `queued`, `requeued`
(a retry), `preflight_started` (the scheduler's pick), `preflight_reset` (back from `preflight`
at daemon start), `label_set`, `label_raised`, `label_lowered`, `label_voided` (a lowering that
failed re-verification), `preflight_ok`, `preflight_failed`, `attempt_started`,
`attempt_ended` (with the terminal reason, including `worker_lost` and `lease_lost`),
`lease_stuck`, `gate_opened`, `gate_decided`, `gate_tampered` (the task reopens),
`gate_closed` (by cancel), `refused`, `deleted`, `pinned`, `unpinned`, `cancelled`, `failed`,
`graded`, `eval_started`, `eval_finished`, `baseline_updated` (a signed `baseline_update`
accepted), `finish_conflict`. The hash chain catches casual edits; the signed rows in
`approvals` are what protect decisions. A `notes` table comes only with FR-17, if it's built.

### Schema: evals and trajectories

```sql
CREATE TABLE eval_runs (
  id INTEGER PRIMARY KEY,
  mode TEXT NOT NULL CHECK (mode IN ('live','replay')),
  reason TEXT,
  suite TEXT NOT NULL,                         -- 'mvp-v1'
  k INTEGER NOT NULL,
  endpoint TEXT NOT NULL,
  worker_kind TEXT NOT NULL DEFAULT 'local_cli',
  harness_version TEXT NOT NULL,
  model TEXT,
  commit_sha TEXT,                             -- a live pass counts only for this SHA
  baseline_sha256 TEXT,
  passed INTEGER,
  report_path TEXT,
  started_at INTEGER NOT NULL,
  ended_at INTEGER
) STRICT;

CREATE TABLE grader_results (
  id INTEGER PRIMARY KEY,
  eval_run_id INTEGER REFERENCES eval_runs(id), -- NULL on a real task
  task_id INTEGER NOT NULL REFERENCES tasks(id),
  attempt_id INTEGER NOT NULL REFERENCES attempts(id),
  fixture TEXT,
  grader TEXT NOT NULL,
  grader_version INTEGER NOT NULL,
  passed INTEGER NOT NULL,
  value_num REAL,
  detail TEXT,                                 -- one line, metadata only, redacted
  at INTEGER NOT NULL,
  UNIQUE (attempt_id, grader)
) STRICT;
CREATE INDEX grader_results_run ON grader_results(eval_run_id, fixture, grader);

CREATE TABLE trajectory_summaries (
  attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
  schema INTEGER NOT NULL,
  source TEXT NOT NULL CHECK (source IN ('claude_stream','codex_jsonl','sdk_trace')),
  complete INTEGER NOT NULL,                   -- 0 means TRAJECTORY_INCOMPLETE
  turns INTEGER, tool_calls INTEGER, tool_errors INTEGER, retries INTEGER,
  refusals INTEGER, repeated_reads INTEGER, loops INTEGER,
  caps_hit TEXT,                               -- 'turns' | 'wall_clock' | NULL
  tests_before_done INTEGER,                   -- 1, 0, or NULL
  subagents INTEGER, unknown_events INTEGER,
  input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, quota_used REAL,
  wall_ms INTEGER
) STRICT;
```
