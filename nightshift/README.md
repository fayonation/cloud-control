# Night Shift — isolated autonomous controller (integrated mode)

Night Shift is the isolated controller bundled in this repository under
`nightshift/`. It runs a reviewed task list in a filtered workspace copy with
controller-owned state, checkpoints, deadlines, acceptance checks, optional
media approval/review and a conversational `nightshift` skill.

**Modes in this repository**
- **Hybrid Agent Lab** (`../bin/hybrid`, shared skill `hybrid-agent-lab`) — cloud
  orchestrator + local workers, short trials or supervised long sessions with `--hours`.
- **Night Shift** (`./bin/nightshift`, shared skill `nightshift`, this folder) —
  isolated controller with its own workspace copy, offline/Pi/OpenCode harnesses,
  per-task stage gates and media review.
- Both live in the same checkout; run either or both (avoid editing the same target
  tree concurrently).

**Launchers**
```sh
# from the repo root: hybrid-agent-lab/bin/nightshift
# or via shared skill symlink:
"$HOME/.agents/skills/nightshift/nightshift" --help
```

**Controller checks**
```sh
bin/nightshift doctor --runtime   # disposable isolation + scope preflight
bin/nightshift setup --dry-run    # preview lab-owned dirs; no installs
```

**Offline task contract** (deterministic tests):
```json
[{"id":"T1","title":"Check copy","argv":["/usr/bin/true"],"acceptance":["test -f original"]}]
```
Submit with `--harness offline --hours 8`. AI harnesses require verified isolated
transport and flags; the controller fails closed without them and never falls back.

**Commands**: `submit`, `list`, `doctor`, `setup`, `init`, `run`, `status`, `logs`,
`stop`, `resume`, `export`, `record-review`, `approve-media`, `clean`.

**Safety**: original source is never modified; workers run in a filtered copy under
the lab root with scoped limits; no automatic commit, push, deploy, apply or cloud
fallback; cleanup and recovery are explicit. See `docs/README.md` and
`config/lab.toml` for the policy and limits.

**Layout**: `bin/nightshift` entry; `src/nightshift/` controller; `config/` lab,
models, harnesses, orchestrators, profiles; `policy/` protected paths; `skills/`
manager and helper skills; `verification/` trusted checks; `tests/` unit tests.
