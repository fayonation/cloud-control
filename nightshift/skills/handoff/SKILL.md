---
name: handoff
description: Compact status for the next agent or the human reviewer.
---
# Handoff

Write one short block:

- Task ID and status (`passed`, `failed`, `blocked`).
- What changed, with file paths.
- Acceptance evidence: command, exit code, artifact path.
- Failed approaches, one line each.
- Remaining acceptance tests and the exact command to run them.
- Safety denials and stalls observed.

Never include credentials, never claim success without evidence, never suggest
committing or pushing.