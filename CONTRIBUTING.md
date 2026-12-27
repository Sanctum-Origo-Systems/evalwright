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
