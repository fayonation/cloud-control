# Design — nightshift-lab

## Architecture

```text
Terminal / Paradev terminal
        |
  bin/nightshift (argparse CLI, stdlib only)
        |
  trusted controller: policy, state, journal, checkpoints, watchdog, verifier
        |
  fresh fixture gate -> bubblewrap -> offline argv -> sandboxed acceptance
```

The controller is outside the model-controlled sandbox. Worker reports are
untrusted; the controller validates paths, sizes, symlinks and special files.

## Deviations from the plan (recorded in docs/decisions.md)

- Config files are TOML, not YAML: Python 3.14 `tomllib` is stdlib, so no
  PyYAML dependency. Same keys, same merge semantics.
- Bubblewrap only. AI relay transport is planned, not mounted. See D11 for probe contract, rollback and recovery. No fallback to direct launch.
- Hats and Ralph TUI are not installed; adapters exist but refuse to run until
  their flags are verified. No custom orchestration engine was written.
- OpenCode 2.4.2 and Pi 1.10.0 are installed; their non-interactive flags are
  templates marked `flags_verified = false`. The supervisor refuses to run them
  until a human verifies the flags in a sandbox.
- Qwen4 is registered but not served through Bifrost; the `qwen` profile is
  unavailable until the owner loads it through existing infrastructure.
- Measured rates replace plan assumptions: DeepSeek Fast 34.4 tok/s (plan 38),
  Qwen4 198.1 tok/s (plan 150).

## Safety boundary

Mount policy and namespaces are the boundary. `policy/policy.toml` is a
secondary layer plus audit source; a string denylist is never a security control.
The worker gets no host home, no `.git`, no Docker/Podman socket, no host D-Bus,
no desktop session, no real credentials and no network namespace.

Run the disposable namespace test before requesting resource confinement. A
transient user scope limits a child of the controller, not a detached service.
The child must prove membership and kernel limits, discard its controller
environment, then exec the same Bubblewrap command. Check before every worker
and verifier. Never request a scope after a failed namespace test. Distinguish
host discovery, isolation, resource proof and AI readiness in diagnostics.
Rollback: keep AI blocked, revert the capability additions together, and stop
rather than run without the required limits.

## Relay

Unix socket, two methods, two paths, one model id, bounded body and
`max_tokens`. Bifrost admin/config routes are unreachable. If the relay cannot be
made safe, the run fails closed.

## Checkpoints and export

Controller-owned content manifests and snapshots; the worker cannot edit them.
Export is a unified diff plus new files and a deletion summary; nothing is
applied, committed, pushed or deployed automatically.

## Failure recovery

Monotonic persisted deadline, one active agent, no-progress watchdog
(repeated normalized signatures, unchanged source/evidence, reasoning without
action, inactivity), bounded attempts and alternatives, escalation only when
configured. Stop on all passed, deadline, safety breach, unrecoverable failure or
no eligible tasks. Never loop just because time remains.

## CLI

`doctor setup init run status logs stop resume export clean` — same binary from a
shell and a Paradev terminal. Exit codes: 0 ok, 2 blocked, 3 unverified, 64 usage.
