# evalwright: conventions for every builder

## What this repo is
A local agent runtime that drafts code reviews. Early (0.x). SPEC.md holds the contracts. Issues cite
it with `Spec: SPEC.md#<section>` lines instead of pasting spec text. A contract change is its own
pull request, never a side effect of a feature: if a task seems to need one, stop and say so.

## Layout (from Phase 1)
- `src/evalwright/` holds all Python. Tests mirror it under `tests/`.
- `evals/` holds the fixture tasks, graders and baseline. `tests/fixtures/` holds recorded runs.

## Tests: hard rules
- Every behavior change ships a test that fails without the change.
- Tests never call a model and never need a secret, the network or Docker. Use recorded runs
  (replay) and fakes.
- Never add skip, xfail or importorskip to get a check to pass.
- Inject time and randomness (clock and rng parameters). No time.sleep in tests.
- A test that binds a Unix socket uses the `short_tmp` fixture, never `tmp_path`: macOS caps
  socket paths at 104 bytes and its `tmp_path` is longer.
- Made-up keys, tokens and UUIDs are built in code, like `str(uuid.UUID(int=1))` or `"ab" * 32`,
  never written as a random-looking literal: CI scans every commit for secrets, and a later
  commit can't take a finding back.
- Recorded runs are sanitized before they're committed: no home paths, usernames, session IDs
  or tool and MCP server lists.

## Run before every commit
./scripts/verify.sh

## Code rules
- Runtime dependencies: the standard library, `cryptography` and `PyYAML` only, unless SPEC.md
  adds one.
- No credentials in any file. No network listener: the API is a Unix socket.
- Fictitious data only: no real people, companies, employers, hosts or messages.
- Work-specific hosts, paths and examples never go in the repo. They live in untracked local
  config.

## Protected: don't edit
SPEC.md, evals/, tests/fixtures/, scripts/verify.sh, scripts/eval-live.sh, .github/, .claude/,
autoloop.toml.
If a task needs one changed, stop and say so in the PR description.

## Commits
`<type>: <description> (#<issue>)`. Types: fix, feat, refactor, docs, test, chore.
No attribution lines. Reference function and file names, not line numbers.
