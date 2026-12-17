# Architecture and safety model

Hybrid Agent Lab is a small, reversible orchestration pilot for a single workstation.
A cheap cloud orchestrator (MiMo or Hy4 via OpenCode Go) plans bounded tasks through
a sanitized local MCP boundary; local Qwen4/DeepSeek workers do the technical work;
a stdlib Python controller owns the local ledger, report validation, evidence checks,
budget/STOP gates and local model admission.

## Flow

1. `bin/hybrid run --target <workspace> --prompt "<goal>"` creates a private run under
   `runs/<run-id>/` and launches a scoped OpenCode orchestrator session with only
   `hybrid` MCP tools (`status`, `add_task`, `delegate`, `check`, `close`).
2. The cloud orchestrator plans small tasks and calls `delegate`. The controller
   checks capacity and admission, uses the existing engine switcher to load the exact
   local resident-bound model (including a small approved `--free-vram` parking
   fallback), and runs a fresh isolated local worker session.
3. Workers return one bounded JSON report. The local validator rejects malformed,
   oversized, secret-bearing, absolute-path or unknown-evidence reports without
   echoing rejected content to cloud. Evidence and full logs remain local.
4. `check` runs deterministic controller-owned acceptance commands in a restricted
   workspace sandbox; `close` completes a task only after a valid report and passing
   evidence reference exist. Budget caps and STOP/PAUSE markers are enforced locally;
   cloud allowance/attempt usage is recorded but Go USD debit is reported as
   unavailable unless the provider exposes it.

## Security boundaries

- Cloud primary permissions deny all built-in tools; it only sees sanitized ledger
  summaries and validated reports.
- Ordinary local workers run inside Bubblewrap with only the target workspace writable,
  isolated XDG config/data/state/cache, no cloud credentials and only the local
  Bifrost key bound read-only. No web, skills, subagents or external directories.
- Approved `--host-access` mode is for explicit workstation install/deploy tasks only:
  local worker runs as the user with isolated XDG dirs, Docker supplementary group,
  target mounted at its real host path plus Docker/Tailscale sockets. It is not
  filesystem-sandboxed from the host; never use it for ordinary project work.
- Reports default max 2200 chars (bounded exception 6500); target 300–500 tokens.
- Automatic OpenCode compaction/background summaries are disabled; explicit local
  ledger checkpoints and resume are used. Unsupported temporal video QA is reported
  as `not_verified` with manual fallback.
- Cloud-planned task acceptance commands are checked so any workspace path they
  reference must be mentioned in the task goal/acceptance (prevents hidden deliverable
  mismatches). Summaries include report-size/validation statistics, and unavailable Go
  allowance cost is labelled `unavailable`, never $0.

## Layout

- `.opencode/` — scoped agents, command, guard plugin
- `config/` — role routing and budget templates (no secrets)
- `src/hybrid_pilot/` — controller, ledger, validator, resources, visual, MCP
- `scripts/hybrid_mcp.py`, `bin/hybrid` — entry points
- `skill/SKILL.md` — shared cross-harness natural-language trigger
- `tests/` — stdlib unit/negative/recovery tests
- `runs/` — private local run data (git-ignored)
