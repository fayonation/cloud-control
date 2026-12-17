# Requirements — nightshift-lab

Source of truth: `nightshift-lab-plan.md` (kept outside the repo as the initial
plan). This file is the human-facing contract; machine state derives task IDs
and acceptance commands from it.

## R1 — Isolation
When a run is created, the system shall create a disposable copy of only the
explicitly selected project files, excluding secrets and original Git metadata;
the original project and host home shall not be writable or accessible to the
worker. All runtime settings, skills, logs, caches and dependencies shall be
scoped to the lab.

Acceptance: `tests/test_import_export.py` (filtered copy, original unchanged),
`src/nightshift/canary.py` (write/read denials), `nightshift doctor` exits
non-zero unless a backend canary passes. Run and resume shall independently require all 17 nonce-bound checks, clean exit and unchanged fixture controls.
The probe must verify exact environment values, including the private working
directory. A failure identifies only known check names, not probe nonces or
environment contents. Host tool discovery must not execute a user-installed
harness or confer any worker permission.

## R2 — Authority
While running unattended, the system shall deny commits, pushes, merges into
original projects, host filesystem modification, destructive bulk operations
against protected paths, host service/power management, privilege escalation and
access to credentials. It shall not ask for routine approvals; unsupported or
dangerous requests shall fail closed and be recorded.

Acceptance: `tests/test_policy.py`, `src/nightshift/canary.py`,
`.runtime/policy-audit.jsonl` entries.
For worker and acceptance processes, enforce the CPU, RAM, swap and task count
limits in a fresh user scope, checking the kernel values before sandbox exec.
Never relax namespace policy, modify an existing service or require root.

## R3 — Autonomy
When an agent stops or exhausts a step allowance before satisfying acceptance
tests, the system shall continue via bounded recovery or another task until all
gates pass, a hard limit is reached or no eligible work remains. It shall never
equate a model's completion statement with success.

Acceptance: `tests/test_supervisor.py`, `tests/test_watchdog.py`,
`benchmarks/tasks/recovery-crash`.

## R4 — Durability
After a verified task and periodically during execution, the system shall
preserve recoverable state and a patch/artifact checkpoint without requiring Git
commits. After interruption it shall resume from the last trusted state without
repeating completed tasks unnecessarily.

Acceptance: `tests/test_state.py`, `tests/test_checkpoint.py`,
`nightshift resume` after `nightshift stop`.

## R5 — Model flexibility
The system shall support OpenCode and Pi using the existing local Bifrost
endpoint, and selectable DeepSeek and Qwen4 profiles. Cloud fallback and cloud
API credentials shall be absent.

Acceptance: `tests/test_config.py` (loopback-only endpoints, no cloud fallback),
`nightshift doctor` inference probe, `config/models.toml` measured values.

## R6 — Verification
When a feature is marked complete, trusted checks shall establish the agreed
functional behavior, regression status and applicable design/visual criteria.
Browser screenshots alone shall not count as visual review.

Acceptance: `verification/trusted/ui_check.py`, `verification/runner.py`
(refuses without a verified backend), `tests/test_report.py` (visual pending is
never `complete`).

## R7 — UX
The system shall expose the same CLI for ordinary terminals and a Paradev
terminal/workspace; stopping, inspecting, resuming and exporting a run shall not
depend on a particular IDE.

Acceptance: `bin/nightshift` from any shell; `tests/test_*`; README quickstart.

## R8 — Cleanup
When a user requests cleanup, the system shall preview only lab-owned resources
and remove only explicitly selected resources. Original files, existing caches,
engines, images, model weights, user settings and services shall remain unchanged.

Acceptance: `tests/test_clean.py`, `nightshift clean --dry-run`,
`nightshift clean --all --dry-run`.

## R9 — Evaluation
Every benchmark run shall record model/harness versions, settings, time, token
usage when available, retries, verified outcomes, visual results, resource use
and safety violations. Compare verified tasks per hour and per token, not speed
alone.

Acceptance: `experiments/preflight-2026-12-15.md`, `config/models.toml`,
`nightshift export` report fields.
