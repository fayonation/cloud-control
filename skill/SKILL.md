---
name: hybrid-agent-lab
description: Use when the owner says "use Hybrid Agent Lab", "use the hybrid lab", "Hybrid Agent Lab this", "Hybrid Agent Lab nightshift mode" / "Night Shift mode" together with the hybrid lab (long/overnight session), or asks to run, check status, stop, resume or report a Hybrid Agent Lab run, from any harness or medium (OpenCode, DSH, Pi, Claude, Cursor, Codex, local or cloud). Routes the goal through the lab launcher instead of recreating its workflow.
---

# Hybrid Agent Lab manager

The lab is the shared workstation orchestration pilot at
`$HOME/ai-workspace/projects/hybrid-agent-lab`. It runs a scoped cloud
orchestrator (MiMo by default, Hy4 selectable) through a local MCP boundary;
local Qwen4 Basalt NVFP4 / DeepSeek workers do the technical work; the controller
owns the local ledger, bounded report validation, evidence checks, budget limits,
resource safety and a Night Shift-style long-session supervisor.

**Both modes live in this repo:** Hybrid Agent Lab (`bin/hybrid`, this skill, short
or `--hours` long-session supervisor) and the full isolated **Night Shift** controller
(`nightshift/`, launcher `bin/nightshift`, shared skill
`~/.agents/skills/nightshift/SKILL.md`). "Hybrid Agent Lab nightshift mode" means this
skill's long-session supervisor; bare "Night Shift" means the isolated controller.
Either or both are available — don't edit the same target tree concurrently.

**How to activate from any harness/agent:** run the lab launcher in a shell. Do
not recreate its workflow, call its internal scripts directly, edit its config,
or implement the delegated task yourself unless the owner asks for a separate
non-lab task. If this harness has no shell tool, give the owner the exact command
or route the request to a shell-capable agent; do not pretend it was activated.

```sh
LAB="$HOME/ai-workspace/projects/hybrid-agent-lab"
HB="$LAB/bin/hybrid"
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
     like "Hybrid Agent Lab nightshift mode" or "long session" — pass `--hours H`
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
   - The cloud orchestrator plans bounded tasks via the sanitized MCP tools
     (`status`, `add_task`, `delegate`, `check`, `close`), uses `dependencies`
     for staged work (e.g. review after implementation), and delegates to local
     Qwen4/DeepSeek.
   - `run`/`resume` are supervised: the controller launches bounded cloud
     segments until all tasks complete, only blocked/approval work remains, the
     deadline/disk/budget cap is hit, STOP is requested, or two no-progress
     segments occur. It writes `heartbeat.json`, sanitized `logs/journal.jsonl`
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

## Rules and boundaries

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
  (including small approved `--free-vram` parking); only report a blocker if
  that still fails.
- If the lab folder or launcher is missing, report the missing integration and
  stop; do not invent results.
