# Security policy

evalwright is pre-alpha and has no release yet, so there is no supported version. Reports are
still welcome, about the design as much as the code.

## Reporting a vulnerability

Please report it privately through GitHub's private vulnerability reporting: on this
repository's **Security** tab, choose **Report a vulnerability**. Don't open a public issue, pull
request or discussion about it.

Include what you found, how to reproduce it, and what an attacker could do with it. You'll get
an acknowledgement, and the fix and its disclosure will be agreed with you.

## Scope

In scope: anything that lets a task, a worker or another local user get past the task folder
confinement, sign or forge a gate decision, read another task's data, send a task's content to
an endpoint its label doesn't allow, or leak a secret into a file, log or output.

What a launcher or managed settings add (see [Launchers](#launchers)) is out of scope, but a way
for a task to use them is in scope.

## Launchers

evalwright trusts the program that `claude` on your PATH starts. If that is a launcher around
Claude Code, it can add settings, hooks, MCP servers, variables and telemetry, and write files of
its own. Telemetry can copy prompts, answers and the files of a review to a place that evalwright
doesn't know: its labels don't cover that place, and `evalwright clean` deletes nothing there. A
passed self-test doesn't rule this out. The same goes for settings that your organization manages
on the computer, which always apply.

Before you review confidential code, find out what your launcher adds and where that goes. If you
may do without it, make a folder with a link named `claude` to the real program, and put that
folder first on the PATH of both the daemon and `evalwright doctor --live`. Then repeat the
self-test.
