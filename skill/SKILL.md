---
name: cloud-control
description: Use when the owner says "use Cloud Control", "Cloud Control this", "Cloud Control nightshift mode" / "Night Shift mode" with Cloud Control (long/overnight session), or asks to run, check status, stop, resume or report a Cloud Control run, from any harness or medium (OpenCode, DSH, Pi, Claude, Cursor, Codex, local or cloud). Formerly "Hybrid Agent Lab" / "hybrid lab". Routes the goal through the launcher instead of recreating its workflow.
---

# Cloud Control manager

The lab is the shared workstation orchestration pilot at
`$HOME/ai-workspace/projects/cloud-control`. It runs a scoped cloud
orchestrator (MiMo by default, Hy4 selectable) through a local MCP boundary;
local Qwen4 Basalt NVFP4 / DeepSeek workers do the technical work; the controller
owns the local ledger, bounded report validation, evidence checks, budget limits,
resource safety and a Night Shift-style long-session supervisor.

**Both modes live in this repo:** Cloud Control (`bin/cloud-control`, this skill, short
or `--hours` long-session supervisor) and the full isolated **Night Shift** controller
(`nightshift/`, launcher `bin/nightshift`, shared skill
`~/.agents/skills/nightshift/SKILL.md`). "Cloud Control nightshift mode" means this
skill's long-session supervisor; bare "Night Shift" means the isolated controller.
Either or both are available — don't edit the same target tree concurrently.

**How to activate from any harness/agent:** run the lab launcher in a shell. Do
not recreate its workflow, call its internal scripts directly, edit its config,
or implement the delegated task yourself unless the owner asks for a separate
non-lab task. If this harness has no shell tool, give the owner the exact command
or route the request to a shell-capable agent; do not pretend it was activated.

```sh
LAB="$HOME/ai-workspace/projects/cloud-control"
HB="$LAB/bin/cloud-control"
```

## When the owner says to use the lab for a task

1. **Pick the target workspace automatically.** Use the current project
   directory if the session is in a real project. If the session is in the
   shared `$HOME/ai-workspace/workspaces` root or has no project folder,
   make a dedicated task folder there (for example
   `$HOME/ai-workspace/workspaces/<short-task-slug>`) and use that — never
   pass `/`, the home directory, `$HOME/ai-workspace`, or the shared
   `workspaces` root itself as the target.
2. **Pass the goal, not repository contents.** Put a clear, self-contained
   restatement of the owner's request in `--prompt`. Never include credentials,
   environment dumps, raw private media, secrets or unnecessary private paths.
   Repository content stays local for the workers to inspect.
3. **Launch with the lab launcher immediately** (use a single-quoted heredoc or
   safe shell quoting; never interpolate untrusted prose into shell code).
   Do not spend turns reading the lab README/READINESS/config/current runs,
   checking local models, or asking the owner to confirm the standard budget:
   the launcher and controller handle budget selection, the engine switcher,
   admission, and local model loading automatically.

```sh
"$HB" run \
  --target "<task-workspace>" \
  --orchestrator mimo \
  --prompt "$(cat <<'HYBRID_GOAL'
<clear restatement of the owner's goal here>
HYBRID_GOAL
)"
```

   - Add `--host-access` **only** when the owner explicitly asks to install,
     deploy or change something on the workstation itself (Docker containers,
     systemd services, Tailscale routing, host-level apps). This exposes the
     Docker and Tailscale sockets and mounts the task workspace at its real
     host path so local workers can perform the approved setup. For ordinary
     code edits in a project, omit `--host-access`.
   - Default orchestrator: `mimo`. Use `--orchestrator hy4` only when the owner
     asks for it.
   - For an owner-requested long/overnight/benchmark session — including phrases
     like "Cloud Control nightshift mode" or "long session" — pass `--hours H`
     (0 < H <= 24; default 8; if H is omitted use 8). This selects the owner-requested `long_session`
     profile (approved 2026-12-18) and a persisted deadline; short ordinary
     tasks omit `--hours` and use the approved `first_trial` default. Do not
     ask the owner to re-approve either standard profile; never raise caps,
     enable paid overflow, or invoke GLM yourself. A cap pauses for
     `needs_approval`; report the exact cap.
   - Local workers are Qwen4 Basalt NVFP4 (`qwen4-35b-a3b-nvfp4-basalt-ram`
     default; `visual-reviewer` uses the balanced `qwen4-35b-a3b-nvfp4-basalt`
     for image pixels). Old Strata Qwen4 is fallback only; never hand-switch or
     call engine ports/registry directly. Local model loading/switching
     (including small approved VRAM reclamation through the engine switcher)
     is the controller's job, not the owner's.
   - **Managed model handoff** (default on for `long_session`/`continuous_loop`
     runs, owner-authorized 2026-12-20): if a foreign model is resident, the
     handoff owner `~/.agents/scripts/llm-render-switcher/gpu_window.py` takes a
     leased admission pause (auto-expires), waits (bounded) for drain, idles
     and switches via the engine switcher, then releases its lease; the
     controller verifies with a bounded real inference probe. It never
     force-stops an active chat, never leaves an indefinite pause and never
     substitutes a different model. The previous resident is restored
     (idle-only) when the run ends, is cancelled, times out or crashes; the
     obligation is persisted in `runs/_state/model_handoff.json` and
     `restore-model --recover-stale` cleans up after dead runs. Override with
     `--allow-model-handoff` / `--no-model-handoff`.
   - The cloud orchestrator plans bounded tasks via the sanitized MCP tools
     (`status`, `add_task`, `delegate`, `check`, `close`), uses `dependencies`
     for staged work (e.g. review after implementation), and delegates to local
     Qwen4/DeepSeek.
   - `run`/`resume` are supervised: short runs launch bounded cloud segments
     until all tasks complete; `long_session` runs have `continuous_loop` and
     keep launching segments and replenishing the task queue until the deadline,
     budget/disk cap, STOP, or two no-progress segments. Routine recoverable
     worker/report failures (`report_invalid`, timeout, worker failure,
     acceptance failure, local unavailable) auto-retry with corrective feedback
     in long-session runs (bounded attempts); when exhausted, that task is
     marked `blocked` and the orchestrator plans the next work instead of
     pausing the whole run for the owner. Genuine approval gates (budget caps,
     disk safety, forbidden/secret reports, STOP) still pause with
     `needs_approval`. It writes `heartbeat.json`, sanitized `logs/journal.jsonl`
     and bounded workspace checkpoints, and preserves the deadline across
     `resume` without replaying completed tasks. A `supervisor.lock` prevents
     duplicate supervisors. Use the harness's managed background execution for
     long runs, then inspect with `status` / `logs` rather than holding a
     blocking call forever.
   - The launcher prints an activation acknowledgement with team, run ID,
     orchestrator route, budget profile/hours/deadline, target path and pilot
     path. Keep that run ID.

4. **Report the real result.** The launcher prints the final run status and
   summary path. If the run did not reach `completed`, say so plainly and list
   task states/blockers from `status`/`report`/`logs`. Never claim success from
   a worker's claim alone; completion requires passing controller evidence.
   After exit, `export` produces a review-only diff under the run folder; report
   its added/modified/deleted counts (it never applies changes to the target).
   Do not tell the owner to load models, free VRAM or press buttons themselves;
   if the controller is blocked, report the exact blocker.

## Status, stop, resume, report

```sh
"$HB" status --run-id latest              # deadline, heartbeat, checkpoint, task states
"$HB" status --run-id <run-id> --json
"$HB" list                                # recent runs (local)
"$HB" logs --run-id <run-id> --tail 100   # bounded sanitized ledger/journal/metrics
"$HB" stop --run-id <run-id>              # only on owner request or clear danger; pilot-owned process only
"$HB" approve --run-id <run-id> --task-id <task> --note "owner approved retry"  # only with owner approval
"$HB" resume --run-id <run-id> --prompt "Continue queued/review tasks only."
"$HB" report --run-id <run-id>
"$HB" export --run-id <run-id>            # review-only export/<patch.diff,new-files,manifest.json,report.md>
"$HB" preflight --target <dir> [--prompt "..."] [--run-id <id>] [--json]   # standalone readiness check
"$HB" watchdog --run-id <id> --one-shot   # manual watchdog check
"$HB" restore-model [--recover-stale]     # restore the owner's original resident after a handoff
```

- `resume` uses the local ledger checkpoint, requeues interrupted `running`
  tasks, preserves the original deadline and never replays completed tasks.
- `stop` writes STOP/PAUSE markers and signals only pilot-owned processes; it
  never kills unrelated apps/models. The watchdog likewise kills only the
  recorded pilot cloud process group on a stalled segment.
- No-progress (`no_progress`), disk cap (`disk_limit`), deadline
  (`deadline_reached`) or budget cap (`budget_limit`) blockers stop the run
  safely (with PAUSE when approval is needed). Report the exact state; do not
  raise caps, edit budgets, enable fallbacks or bypass STOP/PAUSE.

## Preflight, watchdog, alerts and rendering policy (2026-12-20 repair)

Added after the failed run `hy-20261220-134718-baa985` (400/400 cloud
attempts, 0 completed tasks, one `resident_occupied` infra blocker retried per
task, renders budget `0`, no owner warning). All of it is deterministic,
consumes zero cloud attempts and is covered by `tests/test_infra_repair.py`.

- **Deterministic preflight** (`preflight.py`, `bin/cloud-control preflight`): checks
  launcher, parent capability, workspace isolation, roles/routes, gateway,
  admission gate, resource fit, model-switch feasibility, services (key,
  guard, bwrap), managed render route, outputs, job/profile compatibility,
  alert channels and budget limits. States are PASS / RECOVERABLE / BLOCKED.
  `run` executes it before the first cloud segment (also on `resume`); BLOCKED
  finalizes the run as `needs_approval` with a critical owner alert and zero
  attempts spent. Authorized recovery (stale handoff restore, managed engine
  start) runs before anything is declared a blocker. Standalone use:
  `"$HB" preflight --target <dir> --prompt "..." [--json]`.
- **Independent watchdog** (`watchdog_daemon.py`): a separate pilot-owned
  process started by the supervisor (disable with `--no-watchdog`). It only
  reads run files and alerts on: stale heartbeat (>180 s), zero productive
  work in the configured window (`zero_progress_alert_s`, default 900 s for
  `long_session`), open/exhausted infra blockers, budget-limit conditions and
  deadline overrun. It exits on terminal status, STOP or max runtime. Manual
  check: `"$HB" watchdog --run-id <id> --one-shot`.
- **Owner alerts** (`alerts.py`): every critical condition fans out to
  `runs/<id>/alerts.jsonl`, the journal, run warnings, a desktop notification
  and — when the activating conversation is recorded (`notify_session` in
  `run.json`, captured from the harness session env at launch) — a bounded
  message to the originating chat. Same (condition, fingerprint) inside the
  cooldown window is deduplicated, so supervisor and watchdog never double-
  notify. The activating agent must keep the run ID and session id it prints.
- **Circuit breakers** (`breaker.py`): infra failures are fingerprinted
  (class/role/model), deduplicated globally, and after the dedup threshold
  open a global blocker: further dispatches return `infra_blocked` without
  burning cloud attempts, task planning pauses, and bounded recovery cycles
  with backoff run automatically. Verified recovery requeues blocked tasks and
  resumes planning; exhaustion escalates to a critical owner alert instead of
  infinite retry.
- **Productive-progress supervision**: the no-progress guard now counts
  productive metrics only (completed tasks, validated reports, evidence refs,
  local GPU seconds, renders) — task churn (created/blocked/failed) no longer
  resets it. A long window with zero productive work pauses the run as
  `zero_productive_work` with an owner alert instead of planning more tasks.
- **Rendering policy** (`rendering.py`, `config/budget.json`): cap semantics
  are explicit — `0` = disabled (any use trips the limit), `N>0` = bounded,
  `null`/`"unmetered"` = measured but never a limit (unknown values fail
  closed to disabled). Cloud caps are always hard bounds. `long_session`
  renders are unmetered (local renders are not rationed like cloud spend);
  `setup_smoke`/`first_trial` keep renders disabled. Rendering jobs get
  read-only access to the managed `comfy-maestro-control` route inside the worker
  sandbox (never a hand-rolled pipeline); validated reports meter video
  outputs. `ai-video` still fails closed without an approved local default.

## Rules and boundaries

- **Never move the current (or any parent/child) session into the lab repo.**
  `opencode.session.move` or an API move into `projects/cloud-control` applies
  the lab's `.opencode` config to that session; a restrictive config can brick it
  (2026-12-20 incident: 52 sessions lost all tools). Operate the lab exclusively
  through `bin/cloud-control` from the session's current directory, using absolute
  `--target` paths or a dedicated task workspace. If a session was moved and lost
  tools: diagnose with `python3 ~/.agents/scripts/opencode_capability_check.py
  <dir>`, then move it back with `opencode api POST /api/session/<id>/move -d
  '{"directory":"<abs-path>"}'` (bare form; auto-auth).
- Do not edit global OpenCode/Pi/DSH config or the lab's `.opencode` files when
  using the lab; the launcher already builds a per-run scoped config.
- Do not touch Night Shift Lab, production Immich/n8n, user projects outside
  the target workspace, or create/publish Git repositories unless separately
  approved. Checkpoints, baseline, export and logs stay under the ignored local
  `runs/<id>/` folder; limits/skip dirs prevent unbounded copies.
- For software install/upgrade requests, require verification of the current
  latest stable upstream release (official GitHub/Docker/npm registry) before
  pinning a version — never trust model memory for version numbers.
- Budget caps are enforced by the controller/guard plugin; never increase them
  yourself. The approved `first_trial` default (short runs) and owner-requested
  `long_session` profile (`--hours`, up to 24 h) are automatic; only report a
  blocker if a cap is reached (`needs_approval`).
- Visual/image review uses actual local pixels; automated temporal video review
  is currently `not_verified` with manual fallback. If the owner asks for video
  quality approval, report that limitation rather than passing it.
- Do not ask the owner to select/load local models or to free GPU memory. If
  VRAM is blocked, the controller retries through the existing engine switcher
  (including small approved `--free-vram` parking) and, for authorized
  continuous-loop runs, the managed handoff (canonical `gpu_window` leased
  pause → drain → switch → probe → restore idle-only). Never force-stop an
  occupied model or substitute a different one; only report a blocker if the
  managed path still fails.
- If the lab folder or launcher is missing, report the missing integration and
  stop; do not invent results.
