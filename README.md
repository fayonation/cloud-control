# Cloud Control — workstation orchestration pilot

A minimal, reversible pilot: a cheap cloud OpenCode orchestrator (MiMo or Hy4) manages
sanitized tasks through a local MCP boundary while local Qwen4 (Basalt NVFP4 default) /
DeepSeek do the work. It runs short trials or supervised long sessions (hour deadline,
automatic continuation, watchdog, checkpoints and review-only export).
Pilot folder (local checkout used in examples): `~/ai-workspace/projects/cloud-control`.

No global OpenCode config, systemd service, package install, model download or model
weights are required. Run data, raw logs, credentials and local readiness evidence stay
under ignored paths (`runs/`, `READINESS.md`) and are not published.

## Natural-language entry from any harness

A shared skill is installed at `skill/SKILL.md` (install as `~/.agents/skills/cloud-control/SKILL.md` and link into harness skill folders) (linked into
OpenCode, Pi, Claude, Cursor and Codex skill homes; DSH reads `~/.agents/skills`
directly) and a one-line trigger is in `~/.agents/AGENTS.md`. Tell any agent in any
harness — local or cloud — "use Cloud Control for <task>" on its current workspace.
The agent should load the skill and run the launcher below; it does not need lab files
in the target and must not implement the workflow by hand. If a harness has no shell
tool, it should give you the exact launcher command instead of pretending activation.

The cloud orchestrator can now plan bounded tasks itself through the sanitized MCP
`add_task` tool, so `--task-file` is optional for a natural-language goal.

## Quick start

Run from any separate target workspace directory (the launcher does not require files in
the target):

```bash
# one-step activation preview (no files, no cloud call, no model load)
$HOME/ai-workspace/projects/cloud-control/bin/cloud-control run \
  --target /path/to/approved-workspace \
  --prompt "Use the cloud_control tools to complete the queued tasks." \
  --dry-run

# natural-language run: the orchestrator plans bounded tasks via MCP add_task
$HOME/ai-workspace/projects/cloud-control/bin/cloud-control run \
  --target /path/to/approved-workspace \
  --orchestrator mimo \
  --prompt "Create answer.txt containing 42 in the workspace." \
  --wall-seconds 1800

# long session (default 8 h in long_session, max 24 h): supervisor keeps
# launching bounded cloud segments until done, blocked, stalled or deadline
$HOME/ai-workspace/projects/cloud-control/bin/cloud-control run \
  --target /path/to/approved-workspace \
  --hours 8 \
  --prompt "Complete the project; plan staged tasks with dependencies."

# optional operator-prefilled task list (trusted JSON) is still supported
$HOME/ai-workspace/projects/cloud-control/bin/cloud-control run \
  --target /path/to/approved-workspace \
  --task-file /path/to/tasks.json \
  --prompt "Complete all queued tasks using the cloud_control tools: status, delegate, check, close."
```

`--orchestrator hy4` selects the same contract with `opencode-go/hy4-flash`.
The default budget profile for `run` is `first_trial` (approved 2026-12-17) unless
`--hours` is passed; `--hours H` (0 < H <= 24) selects the owner-requested `long_session`
profile (approved 2026-12-18: 8 h default wall, 4x first_trial cloud/local caps, max 24
tasks, 2048 MB run disk cap) and sets wall_seconds to H*3600. `--budget-profile
setup_smoke` remains available and caps can be tightened with `--cloud-usd`,
`--cloud-attempts`, `--wall-seconds`, `--local-gpu-seconds`; a shorter profile cannot be
extended past its max hours.

`run` and `resume` are supervised long-session controllers: they launch bounded cloud
orchestrator segments, requeue interrupted running tasks, pass only a sanitized ledger
checkpoint to the next segment and never replay completed tasks. A deadline is persisted
in `run.json` + `deadline.json` and is kept (not extended) on resume. A non-blocking
`supervisor.lock` prevents duplicate supervisors; `heartbeat.json` and
`logs/journal.jsonl` record progress. Progress is measured by productive metrics only
(completed tasks, validated reports, evidence refs, local GPU seconds, renders) — task
churn no longer resets the no-progress guard, and a configured window with zero
productive work (`zero_progress_alert_s`, 900 s default for `long_session`) pauses the
run as `zero_productive_work` with an owner alert. A separate pilot-owned watchdog
process (`watchdog_daemon.py`, disable with `--no-watchdog`) reads run files only and
alerts on stale heartbeats, zero-productive windows, open infra blockers, budget limits
and deadline overrun; the in-supervisor no-progress watchdog still stops only the
pilot-owned cloud process after `watchdog_inactivity_s` (900 s default) and two
consecutive no-progress segments end the run as `needs_approval`. Workspace baseline +
bounded checkpoints (newest `checkpoint_keep`, default 3) live under the run directory.

Since the 2026-12-20 infrastructure repair (`tests/test_infra_repair.py`):

- **Preflight** (`bin/cloud-control preflight`, and automatically before the first cloud
  segment): deterministic PASS/RECOVERABLE/BLOCKED readiness check over launcher,
  capability, workspace, roles/routes, gateway, admission, resource fit, model-switch
  feasibility, services, managed render route, outputs, job/profile compatibility,
  alert channels and limits. BLOCKED finalizes `needs_approval` with zero cloud
  attempts; authorized recovery runs before blockers are declared.
- **Managed model handoff** (default on for `continuous_loop` runs; owner-authorized):
  pause admission → bounded drain → engine-switcher switch → bounded real inference
  probe → resume admission; never force-stops an active chat, never substitutes
  models; the previous resident is restored idle-only at run end (obligation persisted
  in `runs/_state/model_handoff.json`; `bin/cloud-control restore-model --recover-stale`
  cleans up dead runs). `--allow-model-handoff` / `--no-model-handoff` override.
- **Circuit breakers**: infra failures are fingerprinted and deduplicated; after the
  threshold a global blocker stops per-task retries (no cloud attempts burned), pauses
  planning, and runs bounded backoff recovery; verified recovery requeues tasks,
  exhaustion escalates to a critical owner alert.
- **Owner alerts** (`alerts.py`): critical conditions fan out to `alerts.jsonl`, the
  journal, run warnings, desktop notification and — when recorded — the originating
  conversation, with (condition, fingerprint) dedup + cooldown so supervisor and
  watchdog never double-notify.
- **Rendering policy**: explicit cap semantics (`0`=disabled, `N`=bounded,
  `null`/`unmetered`=measured but not a limit; unknown fails closed). Cloud caps stay
  hard bounds. `long_session` local renders are unmetered; rendering jobs get the
  read-only managed `comfy-maestro-control` route in the worker sandbox and validated
  reports meter video outputs.

The launcher prints an activation acknowledgement with team, run ID, orchestrator route,
budget profile/hours/deadline, target path and pilot path before starting.

## Inspect, stop, resume, report

```bash
bin/cloud-control status --run-id latest            # human summary incl deadline/heartbeat/checkpoint (--json for machine output)
bin/cloud-control status --run-id <id> --json
bin/cloud-control list                              # recent runs with states, deadline, heartbeat, stop marker
bin/cloud-control logs --run-id <id> --tail 100     # bounded sanitized ledger/journal/metrics tail
bin/cloud-control stop --run-id <id>                # writes STOP/control STOP, signals only pilot-owned process
bin/cloud-control approve --run-id <id> --task-id <task> --note "owner approved retry"  # record decision + requeue needs_approval
bin/cloud-control resume --run-id <id> --prompt "Continue queued/review tasks only."
bin/cloud-control report --run-id <id>              # writes/prints runs/<id>/summary.md
bin/cloud-control export --run-id <id>              # review-only diff/new-files/manifest under runs/<id>/export
bin/cloud-control doctor                            # read-only config/tool/registry checks
bin/cloud-control visual-smoke                      # synthetic local image + deterministic video QA
bin/cloud-control cleanup-model                     # stop only a model loaded by this pilot, if idle
bin/cloud-control preflight --target <dir> [--prompt "..."] [--run-id <id>] [--json]  # standalone readiness check
bin/cloud-control watchdog --run-id <id> --one-shot # manual independent-watchdog check
bin/cloud-control restore-model [--recover-stale]   # restore the owner's original resident after a handoff
```

`approve` records an explicit owner/operator decision for a `needs_approval` task
(e.g. after a retry-limit or timeout), clears its blocker and requeues it; `resume`
preserves the local ledger checkpoint and requeues interrupted `running` tasks;
completed tasks cannot be delegated/closed again. STOP/PAUSE markers block model requests
via the pilot guard plugin and block controller side effects before any worker starts.

For workstation-level install/deploy tasks (Docker/systemd/Tailscale), pass
`--host-access`: local workers get the approved Docker/Tailscale sockets and the target
workspace mounted at its real host path. Ordinary project work omits it and stays
workspace-only. The controller auto-switches/loads the correct local model through the
existing engine switcher and uses its small approved `--free-vram` parking fallback when
needed. The default first-trial budget is approved; do not ask the owner for standard
budget confirmation.

## Task file format

`--task-file` is a trusted operator-owned JSON list. Example synthetic task:

```json
[
  {
    "id": "T-001",
    "goal": "Create answer.txt whose only content is 42 followed by a newline.",
    "acceptance": "answer.txt exists and contains the line 42",
    "commands": ["test -f answer.txt && grep -qx 42 answer.txt"],
    "role": "qwen4-worker"
  }
]
```

Review tasks use `"role": "deepseek-reviewer", "kind": "review"` and no shell command.
The cloud orchestrator never receives task file paths, raw files, diffs, logs, prompts or
artifact contents; it only gets sanitized ledger summaries and validated bounded reports.
For natural-language planning it may call `add_task` with bounded goal/acceptance and
deterministic workspace commands (relative paths only; shell commands run inside the
same restricted Bubblewrap workspace, never with host home/credentials).

## Two modes in this repository

- **Cloud Control (`bin/cloud-control`)** — cloud orchestrator (MiMo/Hy4) + local Qwen4
  Basalt NVFP4 / DeepSeek workers. Runs short trials or supervised long sessions with
  `--hours` (owner-requested `long_session` profile, auto-continuation, deadline,
  watchdog, checkpoints, logs/list/export).
- **Night Shift (`bin/nightshift`, full controller in `nightshift/`)** — the complete
  isolated Night Shift controller: filtered source copy, offline/Pi/OpenCode harnesses,
  per-task stage gates, media approval/review/gallery and its own config/policy/tests.
  Its shared skill is `~/.agents/skills/nightshift/SKILL.md` (reads the integrated
  `nightshift/skills/nightshift`).
- Both live in this single repo/checkout. The former standalone
  `projects/nightshift-lab` checkout is archived under
  `~/.agents/savepoints/20261218-nightshift-lab-standalone-pre-integration`; the old
  path is a symlink alias to `nightshift/` for existing references. You can use either
  mode or both; avoid editing the same target working tree concurrently unless split
  or sequential. "Cloud Control nightshift mode" means the Cloud Control long-session
  (`--hours`) supervisor; "Night Shift" / the `nightshift` skill means the isolated
  controller in `nightshift/`.

## Roles and routing

- `cloud-mimo`: MiMo V2.6 Flash, `opencode-go/mimo-v2.6-flash` (primary)
- `cloud-hy4`: Hy4 Flash, `opencode-go/hy4-flash` (selectable primary)
- `glm-escalation`: GLM-5.3 Flash, `opencode-go/glm-5.3-flash` (defined, requires separate approval; not live-called)
- `qwen4-worker`: local Qwen4 Basalt NVFP4 default (35B A3B), resident-bound `bifrost-local/bifrost--qwen4-35b-a3b-nvfp4-basalt-ram` (~339/800/483 tok/s chat/code/JSON; old Strata UD-Q4_K_XL is fallback only)
- `deepseek-reviewer`: local DeepSeek 1214 Fast, resident-bound `bifrost-local/bifrost--deepseek-v4.1-flash-1214-xolotl-fast`
- `visual-reviewer`: local Qwen4 Basalt balanced variant, resident-bound `bifrost-local/bifrost--qwen4-35b-a3b-nvfp4-basalt` (vision-shape control passes; lower cgroup peak), pixel review via Bifrost with positive control

Local role IDs fail closed with `model_not_loaded`/`resident_mismatch` if the wrong
resident is loaded. Before a local task the controller checks capacity/admission, refuses
to unload a foreign resident, switches only via existing `local-model` when safe, records
switch time and resource state, acquires a bounded admission gate lease, and releases it
before spawning the worker so the gateway's own stream admission is not deadlocked. It
stops only a pilot-loaded model with `cleanup-model` when admission is idle.

## Security and safety boundaries

- Cloud orchestrator permissions deny every native tool; only `cloud_control_status`,
  `cloud_control_delegate`, `cloud_control_check`, `cloud_control_close` MCP actions are allowed.
- A per-run XDG config is used; global `~/.config/opencode/opencode.json` is not edited.
- Ordinary local worker OpenCode runs inside Bubblewrap (`bwrap`) with only the target
  workspace writable at `/workspace`, private isolated data/state/cache dirs, no cloud
  config or subscription auth, and only the local Bifrost key bound read-only. No skills,
  web, subagents, or external directories are allowed. Limitation: the sandbox shares host
  loopback/network access; shell could reach network if a model used it, though it has no
  cloud credentials and web tools are denied. Worker tasks are one bounded run each.
- Approved `--host-access` mode (only for explicit workstation install/deploy tasks)
  runs the local worker directly as user `fay` with isolated XDG config/data and no cloud
  credentials, in the `docker` supplementary group via `sg docker`, with the target at its
  real host path plus Docker/Tailscale sockets. This mode is not filesystem-sandboxed from
  the host and should not be enabled for ordinary project work.
- Reports are validated locally with stdlib Python only: strict schema, required fields,
  2200-char default / 6500-char bounded exception, relative workspace paths only, secret
  and absolute-path rejection, evidence refs must exist in the local artifact index.
  Rejected content is never echoed to cloud.
- No automatic OpenCode compaction/background summary; explicit ledger checkpoints are
  used instead. Local Qwen4 automatic compaction is not verified/advertised.
- Generic shared skills are denied for all pilot agents (`skill` permission denied).
- No cloud fallback on local failure; only the configured agent model is used.

## Rollback

1. Stop any active run: `bin/cloud-control stop --run-id latest`.
2. Release/stop only pilot-owned resources: `bin/cloud-control cleanup-model` (checks admission
   idle and that the resident was loaded by this pilot). Do not stop unrelated models,
   ComfyUI/Maestro, Night Shift Lab, or edit global config.
3. Remove pilot-owned folder only with owner approval:
   `$HOME/ai-workspace/projects/cloud-control`.
4. Remove disposable synthetic fixtures under `/tmp/opencode/cloud-control-*` (scratch only).
   New `runs/<id>/baseline`, `checkpoints/`, `export/`, `deadline.json`, `heartbeat.json`,
   `supervisor.lock`, and `logs/journal.jsonl` are local run data under the ignored
   `runs/` folder and are removed only with owner approval.
5. No global OpenCode config backups exist because no global file was edited. Ordinary
   OpenCode sessions/config remain as they were; pilot cloud sessions were created with
   `--archived` under a neutral `/tmp/opencode/cloud-control-cwd` location and reuse
   existing auth data without copying credentials. Pilot ledger/logs stay under the pilot
   folder until owner-approved removal.

See `docs/ARCHITECTURE.md` for the design and security model. Local verification evidence is kept in the ignored `runs/` folder (not published).

## License

MIT — see [LICENSE](LICENSE).
