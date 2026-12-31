# evalwright

A local agent runtime that drafts code reviews and leaves every decision to you.

> **Status: 0.3, an early version.** It installs from a checkout, reviews a GitLab merge request or
> a public GitHub pull request with Claude Code, and takes your signed decision on the draft: see
> [First run](#first-run). In a checkout it also counts
> [how often a review finds a planted bug](#see-how-often-a-review-finds-a-planted-bug). Interfaces may
> still change. Not there yet: research and plan tasks, and the commands `reset`, `audit` and `label`.

## What it is

You queue a task from the terminal. evalwright runs it with an existing agent harness, such as
Claude Code in headless mode, on your own machine, confined to the task's own folder. The draft
then waits at a gate that only you can decide: accepting it is a signed action. evalwright never
posts, pushes or sends anything on its own.

- **Local first.** The control plane and the workers run on the same machine. No server, no
  network port, no Docker: the API is a Unix socket and the store is SQLite plus plain files.
- **Existing harnesses, through adapters.** A worker runs a harness behind one small contract,
  and every attempt runs under a confinement policy that a self-test checks before it's trusted.
- **Labels decide where a task may go.** Each task gets a label from its source, and the label
  decides which model endpoints may see it. Anything unknown is treated as private.
- **Evals from day one.** Fixture tasks with planted issues are graded by deterministic graders
  outside the harness, with a trajectory recorded for every attempt. CI replays recorded runs,
  so it never calls a model and needs no secrets.

## First run

The order matters: the self-test needs the daemon, and a task needs a passed self-test. The home
folder is `~/evalwright`. For another one, set the variable `EVALWRIGHT_HOME` in your shell's start
file, for example `export EVALWRIGHT_HOME=~/.evalwright`, and open new terminals: the daemon and
every other command need the same value. Or add `--home <path>` to every `evalwright` command. Use
that path wherever this page says `~/evalwright`, also in step 4. A home inside `~/.claude` doesn't
work.

1. **Install.** You need Python 3.13 or later, [uv](https://docs.astral.sh/uv/), and Claude Code as
   `claude` on your PATH, signed in as usual: tasks run with that login. In a checkout of this
   repository, run the command below. The path of a wheel works in place of the dot.

   ```sh
   uv tool install --python 3.13 .
   ```

2. **Set up the home folder.** Run this in a terminal: on Linux it asks for a new passphrase for the
   key that signs your decisions. On macOS the key goes into the login keychain.

   ```sh
   evalwright init
   ```

3. **Start the daemon** in a terminal of its own, and leave it running. Ctrl-C stops it. A task that
   is running then is stopped too. Once the daemon runs again, the task is retried: after about a
   minute the first time, and later if it was retried before.

   ```sh
   evalwright daemon --foreground
   ```

4. **Sign in for the self-test,** in another terminal. Skip this step if your endpoint has
   `auth: cloud_profile`, or if your build of Claude Code has its login disabled because it uses a
   cloud provider. The self-test has a Claude Code config folder of its own, so it doesn't use your
   usual login. You do this once.

   ```sh
   CLAUDE_CONFIG_DIR=~/evalwright/selftest/config claude auth login
   ```

5. **Run the self-test.** The first command only checks the setup and costs nothing: correct what it
   says `FAIL` for. The second one is the self-test. It checks that Claude Code stays confined, in up
   to 18 short runs that cost money or use your quota. Repeat it after each update of Claude Code. It
   has passed if every check says `held`.

   ```sh
   evalwright doctor
   evalwright doctor --live
   ```

6. **Add a task and follow it.** `fixture://mr-none-check` is a small made-up merge request that comes
   with evalwright. `add mr` prints the task's ID, which is 1 for the first task.

   ```sh
   evalwright add mr fixture://mr-none-check
   evalwright status
   evalwright show 1
   ```

   `evalwright cancel 1` cancels a task. If it is running, Claude Code may take about a minute to
   stop.

7. **Decide.** `gates` lists the tasks that wait for you. Read the draft in
   `~/evalwright/tasks/1/artifacts/review.md`, then decide with `accept` or `reject`. This is
   about the draft only: neither approves or rejects the merge request, and neither posts anything.
   Both ask for the passphrase, or on macOS for access to the keychain.

   ```sh
   evalwright gates
   evalwright accept 1
   ```

   To reject the draft instead, run `evalwright reject 1`. If you changed its files yourself, accept
   it with `evalwright accept 1 --edited`.

   A review is one run of a model, and another run can find other things. So `comment` or `none`
   doesn't mean that nothing serious is there.

### Your own merge requests

**A pull request on GitHub** needs no login and no setup, but its repository has to be public:

```sh
evalwright add mr https://github.com/owner/repository/pull/1
```

git reads it without any login of yours. That this works proves that the code is public, so the task
gets the label `public`. A pull request of a private repository isn't added.

**A merge request on a GitLab host** is read with git over SSH, so `ssh -T git@<host>` has to work
without a question. Name the host in `~/evalwright/config.local.yaml`, then restart the daemon:

```yaml
drivers:
  gitlab: { hosts: [gitlab.example.com] }
labels:
  rules:
    - { id: my-gitlab, match: { host: gitlab.example.com }, label: work_confidential }
endpoints:
  - { id: claude-max, harness: claude_code, auth: subscription_login,
      labels: [public, work_confidential] }
```

The last two parts are your decision that code from this host may go to the model behind that login.
Without them, a merge request is `private` and fails with `LABEL_BLOCKED`. A list in this file
replaces the whole list in `config.yaml`.

```sh
evalwright add mr https://gitlab.example.com/group/project/-/merge_requests/1
```

Some GitLab instances serve git over SSH under another host name than the website. evalwright connects
to the host of the link, so the fetch then fails, and so does `ssh -T git@gitlab.example.com`, although
your login is fine. Name the git host in your `~/.ssh/config`:

```
Host gitlab.example.com
  HostName ssh.gitlab.example.com
  HostKeyAlias ssh.gitlab.example.com
  User git
```

- The links and evalwright's config keep the website's host name, here `gitlab.example.com`.
- ssh doesn't use the settings of a `Host ssh.gitlab.example.com` block for this name. A key, a
  certificate or a jump host from there has to apply to both names, for example with both on that
  block's line: `Host gitlab.example.com ssh.gitlab.example.com`.
- The git host must already be in your `known_hosts`: evalwright never adds a host key.
- `ssh -G git@gitlab.example.com` shows the settings that ssh will use, without connecting.

On GitLab and GitHub, the change is compared with the project's default branch. If it goes into
another branch, name that one with `--target <branch>`.

git doesn't have the title and description. Copy them into a file and name it with `--about`, or use
`--about -` to give them on stdin. Without `--about`, the reviewer sees only the commit messages.
After a line `Background:` you can add what the change doesn't show: who uses the program and where it
runs, earlier fixes, or known risks. The reviewer uses it to decide where to look closely, and where a
program runs can change how serious a problem is. It is asked not to quote the background, but nothing
can check that: leave out what the author of the change must not see. Keep it to a few facts.

```sh
evalwright add mr https://gitlab.example.com/group/project/-/merge_requests/7 --about about.txt
```

For example, `about.txt`:

```
Accept larger images

Images up to 50 MB are read now. The old limit was 10 MB.

Background:
- This runs on one person's own computer. Nobody else can reach it.
```

To look at a change again after its fix, add the same URL again. If you accepted the earlier draft,
the new `review.md` also shows its comments, in a section of their own. It doesn't say which of them
are fixed. A rejected draft isn't shown, nor one whose files are already deleted.

More is in SPEC.md, under [Config](SPEC.md#config),
[Labels and endpoints](SPEC.md#labels-and-endpoints), [GitHub driver](SPEC.md#github-driver) and
[GitLab driver](SPEC.md#gitlab-driver).

### A cloud provider instead of a login

An endpoint with `auth: cloud_profile` reaches the model through your cloud provider. `env` has the
variables that Claude Code needs for it, and apart from `PATH`, `HOME` and `LANG` nothing from your
shell is passed on:

```yaml
endpoints:
  - id: my-cloud
    harness: claude_code
    auth: cloud_profile
    labels: [public, work_confidential]
    env:
      CLAUDE_CODE_USE_EXAMPLE: "1"          # your provider's switch, see below
      EXAMPLE_PROFILE: example-profile      # the profile and the region, as your provider names them
      ANTHROPIC_MODEL: example-model-id     # the model, as your provider names it
```

The switches are listed in [Provider switches](SPEC.md#provider-switches). The self-test and every
task use this `env`, so sign in to that profile first. Step 4 isn't needed. After a change of `env`,
restart the daemon and repeat the self-test.

Set `ANTHROPIC_MODEL`. Without it, Claude Code or your provider picks a model, and your account may
not be allowed to use that one: every run then ends with an API error such as 400.
With some model IDs, a provider may also use another model than you named, without a word. So check
your first review: `evalwright show <id>` has the model that it used.

### More effort for a review

Claude Code runs a review at the default effort of its model, often `medium`. For another one, set
`CLAUDE_CODE_EFFORT_LEVEL` in the endpoint's `env` to `low`, `medium`, `high`, `xhigh` or `max`.
Which of them a model has is in the documentation of Claude Code. More effort takes longer and costs
more, and a review that reaches its limit of turns fails.

Give the setting an endpoint of its own, before the old one. `evalwright show <id>` names the
endpoint of a task, but not its effort:

```yaml
endpoints:
  - id: claude-max-high
    harness: claude_code
    auth: subscription_login
    labels: [public, work_confidential]
    env: { CLAUDE_CODE_EFFORT_LEVEL: high }
  - { id: claude-max, harness: claude_code, auth: subscription_login,
      labels: [public, work_confidential] }
```

Restart the daemon, then run `evalwright doctor --live --endpoint claude-max-high`. A task runs on the
first endpoint that takes its label and has passed its self-test. To go back, put the old one first
and restart the daemon.

Claude Code ignores a misspelled level without a word. This shows the level that it would use, and
calls no model. Put the other variables of the endpoint's `env` in front of it too:

```sh
CLAUDE_CODE_EFFORT_LEVEL=high claude -p "/effort status" --setting-sources ""
```

If your provider's model ID doesn't contain the name of the model, Claude Code may send no level.
Then also set `CLAUDE_CODE_ALWAYS_ENABLE_EFFORT` to `"1"`.

### Old files

The files of a task that is over are kept for a while, how long depends on its label. Then they are
due, and the daemon deletes them: after its start and once a day, at `sweep_time` under `retention`
in `~/evalwright/config.yaml`, by default 09:00. The first command lists what is due, and the second
one has the daemon delete it at once:

```sh
evalwright clean --dry-run
evalwright clean
```

`evalwright pin <id>` keeps a task's files until you run `evalwright unpin <id>`. Pin what you
want to keep before it is due: what became due while the daemon wasn't running goes right after its
start, without a question. The rules are in [Retention](SPEC.md#retention).

While no task is running, `cache/` loses its oldest entries if it is over `cache_cap_gb`. If all
these files together are over `total_cap_gb`, nothing more is deleted, but the daemon's log says so.

### Start again with an empty home

1. Stop the daemon with Ctrl-C.
2. Move the home folder away and set up a new one. Run this in a terminal: `init` makes a new
   signing key, as in step 2 of [First run](#first-run).

   ```sh
   mv ~/evalwright ~/evalwright-old
   evalwright init
   ```

3. Copy your own config over, if you have one:

   ```sh
   cp ~/evalwright-old/config.local.yaml ~/evalwright/
   ```

4. Start the daemon and repeat the self-test: steps 3 to 5 of [First run](#first-run). The new folder
   doesn't have the self-test's login, so sign in again unless step 4 says to skip it.

The old folder keeps its reviews and copies of the source code, and nothing deletes them while no
daemon runs on it. When you no longer need it, delete it yourself. To look at it or decide on a draft
in it, use `--home ~/evalwright-old` with every command, the daemon included.

### Move the home folder

When no task is running, stop the daemon, move the folder with `mv ~/evalwright ~/.evalwright`, set
`EVALWRIGHT_HOME`, open new terminals and start the daemon. Tasks, decisions, the key and the
self-test's result move with it. If `config.local.yaml` sets `socket:` or `db:`, correct them. If a
self-test later says that it isn't signed in, repeat step 4 of [First run](#first-run) with the new
path.

### Update and uninstall

To update, run this in the checkout, then restart the daemon. Until then it starts no more tasks.

```sh
git pull
uv tool install --python 3.13 .
```

If you installed a version by its link, install the new one in the same way, with its tag at the end.
`uv tool upgrade` doesn't find it.

To uninstall, stop the daemon and run `uv tool uninstall evalwright`. The home folder stays until you
delete it, with your tasks and the key that signs your decisions. On macOS the key is the item
`evalwright` in the login keychain, and stays there too.

### If the self-test fails

If it says `no answer from the model`, it stopped at the first run that got none. To see the model's
own error, run `evalwright --debug doctor --live`, which stops there too. What to check:

- **The login has expired.** Sign in to the profile that is in the endpoint's `env`, which may not be
  the one that your terminal uses.
- **A fresh login doesn't help.** Look in your provider's own credentials file for a section with the
  same name as the profile. With some providers, old keys there win over the login.
- **The model is refused.** Set `ANTHROPIC_MODEL` in the endpoint's `env`.
- **`--debug` shows no error text.** Make one small call with the same variables:
  `claude -p "Reply with ok" --max-turns 1 --setting-sources "" --tools Read`.

If `claude` on your PATH is a launcher and not Claude Code itself, read
[Launchers](SECURITY.md#launchers) before you review confidential code.

### Grade the recorded runs

`evalwright eval --replay` replays a recorded review of the made-up merge request three times, through
the daemon, its workers and the graders. It uses no model and no login, and exits 0 if every grader
passed each time. The recordings are only in a checkout of this repository, so start both commands
there, the first one in a terminal of its own. A daemon that is already running on the same home has
to be stopped first.

```sh
uv run evalwright daemon --foreground
uv run evalwright eval --replay
```

### See how often a review finds a planted bug

`evalwright eval --live` has Claude Code review the made-up merge requests in `evals/fixtures/`, three
times each, and counts how often the planted bug was found, such as `2 of 3`. **Each review is a paid
run,** on the first endpoint that takes `public` and has passed its self-test, or on the one that
`--endpoint` names. Like the recordings, the made-up merge requests are only in a checkout, so start
the daemon there, as above.

`--only` names one of them, and without it all are reviewed. Without `--paid-runs`, or with another
number than it needs, nothing starts, and the error says how many runs there would be and on which
endpoint. The second command starts them:

```sh
uv run evalwright eval --live --only mr-none-check
uv run evalwright eval --live --only mr-none-check --paid-runs 3
```

- The daemon runs one task at a time, so your own reviews wait until these are done.
- No drafts are left to decide on.
- Ctrl-C ends the command, but not the reviews. The first line names their tasks: stop each with
  `evalwright cancel <id>`.
- A review whose process is lost isn't retried, because that would be one more paid run.
- Let a run end before you start the installed daemon on the same home again. That one can still do
  the reviews of `mr-none-check` that wait, and they are paid for, but it can't grade them.
- It exits 0 if every review ran to its end, whatever it found, and 1 if one failed or was cancelled:
  `evalwright show <id>` says why. Whether the counts are good enough is for you to say.

To compare two models or levels of effort, give each an endpoint of its own, as in
[More effort for a review](#more-effort-for-a-review), and have each pass its self-test. Then start
one run for each, whatever their order in the config:

```sh
uv run evalwright eval --live --only mr-none-check --paid-runs 3 --endpoint claude-max
uv run evalwright eval --live --only mr-none-check --paid-runs 3 --endpoint claude-max-high
```

With or without `--endpoint`, all reviews of a run are on the endpoint that it started with. If you
remove or change that endpoint meanwhile, or it fails a newer self-test, the remaining reviews fail
without a paid run.

`evalwright eval --report <id>` shows a run again, by the ID in its first line. It starts nothing, and
works while the run is still going on, and also after the files of its tasks are deleted:

```
$ uv run evalwright eval --report 5
eval run 5 ended: live, k 3, endpoint work, prompt b34eaef5
model example-model, Claude Code 1.2.3, 6 attempts, $0.48, median 18 s
fixture              bug found  trap left alone
mr-kiln-places       2 of 3     3 of 3
mr-none-check        3 of 3     3 of 3
other checks: all passed
not found: task 14 mr-kiln-places
```

- `trap left alone` counts the reviews that didn't report the harmless code that looks like a bug.
- `other checks` names the tasks that failed any other grader, and `not found` those that missed the
  bug. Their comments are in `~/evalwright/tasks/<id>/artifacts/review.json` until they are deleted.
- A comment that describes the bug but has another file or a wrong line number counts as a miss too. So
  read the comments of the tasks under `not found` before you trust a low count.
- A review that failed counts as a miss. One that you cancelled isn't counted.
- A cost, time or model that Claude Code didn't report is left out, or `unknown` if there is none.
- `prompt` is the start of the hash of the prompt that the run started with. To compare two prompts,
  start one run with each. Don't restart the daemon from a checkout with another prompt while a run
  is going on: its later reviews would use that one, and the report wouldn't say so. A run from
  before the hash was kept has `prompt unknown`.

To compare two runs, put their reports next to each other. evalwright doesn't say which is better: with
three reviews of each merge request, a small difference means nothing. A good model also finds these
bugs nearly every time: 34 of 36 reviews found those in earlier versions of `mr-rare-seeds`,
`mr-kiln-places` and `mr-bed-search`. So a run can show that reviews got clearly worse, but not which
of two good prompts is better.

### If a task fails

`evalwright show <id>` has these words in `fail_code`, `fail_reason`, `error_code` or
`terminal_reason`. "Retried" means that the task goes back to `queued` by itself, up to three times,
after 1, 5 and 25 minutes. A task of `evalwright eval --live` is never retried. A task in the state
`failed` is over: add it again.

| It says | What it means | What to do |
|---|---|---|
| `SELFTEST_REQUIRED` | No passed self-test for this version of Claude Code and these settings. Not retried. | Run `evalwright doctor --live`, then add the task again. |
| `PREFLIGHT_FAILED` | A check before the run failed, such as the login to the host. Not retried. | Do what `fail_reason` says, then add the task again. |
| `LABEL_BLOCKED` | No endpoint takes the task's label. An endpoint takes only the labels that it lists: one with `work_confidential` alone doesn't take a `public` task. Not retried. | `public`: add it to the endpoint's `labels`. `private`: the host has no rule yet, see [Your own merge requests](#your-own-merge-requests). Restart the daemon, then add the task again. |
| `TRAJECTORY_INCOMPLETE` | Claude Code ended without a final result, or the source files couldn't be read. Retried. | Look for its error at the end of `~/evalwright/tasks/<id>/run/harness.jsonl`. |
| `gate_request` | The run ended without a draft to decide on. A review that is missing or malformed says `review_schema` instead. Retried. | Wait for the retry. If all of them fail, add the task again. |
| `harness_exit`, or `error` and no `error_code` | Claude Code ended with an error that has no code. Retried, except at its limit of turns. | Look for its error at the end of `~/evalwright/tasks/<id>/run/harness.jsonl`. |
| `provider_error: 400` | The model's provider refused the call, here with the HTTP status 400. Retried. | 401, 403 or no number: sign in again, with `claude auth login` or to your cloud provider. 400 or 404: check `ANTHROPIC_MODEL`. 429 or 5xx: wait for the retry. |
| `artifact_unsafe` | A draft file was a link, not a regular file or over 1 MiB, so it wasn't kept. Retried. | Wait for the retry. If all of them fail, add the task again. |
| `timeout` | The run was stopped at the time limit, 45 minutes by default. Not retried. | Add the task again. If that fails too, the change may be too large for one review. |
| `worker_lost` | The process that ran the task is gone, for example because the daemon was stopped. Retried. | Keep the daemon running. If it happens again, look for an error in the daemon's terminal: `evalwright --debug daemon --foreground` shows its cause. `~/evalwright/logs/daemon.log` has the times when the daemon started and stopped. |

All codes are in [Error codes](SPEC.md#error-codes), and the rules for a retry in
[Leases, retries and caps](SPEC.md#leases-retries-and-caps). `evalwright doctor` without `--live`
checks the setup and costs nothing.

## Planned platforms

Ubuntu 24.04 and macOS 14 or later, installed with `uv tool install`, in user space, without
admin rights.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md). To report a vulnerability, follow
[SECURITY.md](SECURITY.md); please don't open a public issue for it.

## License

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE).
