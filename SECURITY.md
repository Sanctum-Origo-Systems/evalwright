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
