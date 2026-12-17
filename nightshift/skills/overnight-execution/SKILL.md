---
name: overnight-execution
description: One task at a time inside the nightshift sandbox; evidence over claims.
---
# Overnight execution

- Work on exactly one task. Do not start a second task to fill time.
- Never commit, push, tag, merge, rebase, reset or clean Git.
- Never install on the host, change services, power settings or policy files.
- Never write outside the disposable workspace; never read credentials or host sockets.
- Evidence means: the command, its exit code and the artifact path. A model's
  "DONE" string is not success; the trusted verifier decides.
- If blocked, write a short handoff and stop. Do not loop to use up time.