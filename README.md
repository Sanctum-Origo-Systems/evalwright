# evalwright

A local agent runtime with built-in evals.

> **Status: pre-alpha, in design.** There is no code yet. The interfaces are being settled
> first; nothing here is ready to install.

## What it is

You queue a task from the terminal. evalwright runs it with an existing agent harness, such as
Claude Code in headless mode, on your own machine, confined to the task's own folder. The draft
then waits at a gate that only you can decide: approving it is a signed action. evalwright never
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

## Planned platforms

Ubuntu 24.04 and macOS 14 or later, installed with `uv tool install`, in user space, without
admin rights.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md). To report a vulnerability, follow
[SECURITY.md](SECURITY.md); please don't open a public issue for it.

## License

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE).
