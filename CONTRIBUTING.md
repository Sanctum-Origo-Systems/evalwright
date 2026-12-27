# Contributing

Thanks for your interest. evalwright is pre-alpha: the interfaces are still being decided, so
outside pull requests can't be taken yet. Issues with questions or ideas are welcome.

When contributions open up:

- **One change per pull request,** with a test that fails without it. Run `./scripts/verify.sh`
  before you push; CI runs the same script.
- **Tests never call a model** and never need a secret, a network service or Docker. CI replays
  recorded runs.
- **Fictitious data only.** No real people, companies, hosts or messages in code, tests,
  fixtures, issues or commits.
- **Commits** follow `<type>: <description> (#<issue>)`, with the types `fix`, `feat`,
  `refactor`, `docs`, `test` and `chore`.
- Some paths are maintainer-only: `evals/`, `tests/fixtures/`, `scripts/verify.sh`,
  `scripts/eval-live.sh`, `.github/`, `.claude/` and `autoloop.toml`.

By contributing, you agree that your contribution is licensed under the
[Apache License 2.0](LICENSE).

## Releases

Pull requests and pushes to `main` run CI on Ubuntu only, so before a release the maintainer runs it
by hand with macOS added (`gh workflow run ci.yml --ref main`), checks that the run is on the commit
to be released, and tags that commit only if the run is green. A pull request that changes something
that behaves differently on macOS (Keychain, sockets, signals, starting processes, file handling, git
over SSH) gets the `macos-check` label: it merges without waiting, then the maintainer starts the
same run on `main`. If that run fails, merging stops until it's fixed.

A pull request that changes something that behaves differently on macOS, such as the Keychain,
sockets, signals, starting processes, file handling or git over SSH, gets the label `macos-check`.
It merges without waiting, and the maintainer then starts the same run on `main`. If that fails,
nothing else merges until it's fixed.
