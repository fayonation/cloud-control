---
name: hybrid-agent-lab
description: Use when the owner says "use Hybrid Agent Lab", "use the hybrid lab", "Hybrid Agent Lab this", or asks to run, check status, stop, resume or report a Hybrid Agent Lab run, from any harness or medium (OpenCode, DSH, Pi, Claude, Cursor, Codex, local or cloud). Routes the goal through the lab launcher instead of recreating its workflow.
---

# Hybrid Agent Lab manager

The lab is the shared workstation orchestration pilot at
`$HOME/ai-workspace/projects/hybrid-agent-lab`. It runs a scoped cloud
orchestrator (MiMo by default, Hy4 selectable) through a local MCP boundary;
local Qwen4/DeepSeek workers do the technical work; the controller owns the local
ledger, bounded report validation, evidence checks, budget limits and resource
safety.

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
   - The default budget profile (`first_trial`, approved 2026-12-17) is already
     selected by the launcher. Do not ask the owner to approve it again; never
     raise caps, enable paid overflow, or invoke GLM yourself.
   - The cloud orchestrator plans bounded tasks via the sanitized MCP tools
     (`status`, `add_task`, `delegate`, `check`, `close`) and delegates work to
     local Qwen4/DeepSeek. Local model loading/switching (including small
     approved VRAM reclamation through the engine switcher) is the controller's
     job, not the owner's.
   - For long work use the harness's managed background execution rather than
     holding a blocking call forever, then inspect with `status`.
   - The launcher prints an activation acknowledgement with team, run ID,
     orchestrator route, budget, target path and pilot path. Keep that run ID.

4. **Report the real result.** The launcher prints the final run status and
   summary path. If the run did not reach `completed`, say so plainly and list
   task states/blockers from `status`/`report`. Never claim success from a
   worker's claim alone; completion requires passing controller evidence. Do
   not tell the owner to load models, free VRAM or press buttons themselves;
   if the controller is blocked, report the exact blocker.

## Status, stop, resume, report

```sh
"$HB" status --run-id latest
"$HB" status --run-id <run-id> --json
"$HB" stop --run-id <run-id>      # only on owner request or clear danger; pilot-owned process only
"$HB" approve --run-id <run-id> --task-id <task> --note "owner approved retry"  # only with owner approval
"$HB" resume --run-id <run-id> --prompt "Continue queued/review tasks only."
"$HB" report --run-id <run-id>
```

- `resume` uses the local ledger checkpoint; completed tasks are not replayed.
- `stop` writes STOP/PAUSE markers and signals only pilot-owned processes; it
  never kills unrelated apps/models.
- If a run was blocked or needs approval, tell the owner the exact state; do
  not raise caps, edit budgets, enable fallbacks or bypass STOP/PAUSE.

## Rules and boundaries

- Do not edit global OpenCode/Pi/DSH config or the lab's `.opencode` files when
  using the lab; the launcher already builds a per-run scoped config.
- Do not touch Night Shift Lab, user projects outside the target workspace, or
  create/publish Git repositories unless separately approved.
- For software install/upgrade requests, require verification of the current
  latest stable upstream release (official GitHub/Docker/npm registry) before
  pinning a version — never trust model memory for version numbers.
- Budget caps are enforced by the controller/guard plugin; never increase them
  yourself. The approved first-trial default is automatic; only report a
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
