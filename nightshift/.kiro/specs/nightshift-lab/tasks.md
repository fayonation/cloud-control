# Tasks — nightshift-lab

Status as of 2026-12-15. Acceptance commands are runnable from the repo root.

See `NIGHT-REEL-UNBLOCK.md` for current acceptance steps. T01/T11 evidence is in `docs/DONE.md`.
- [x] **T03 — Local inference and adapters (R5):** Pi isolated transport, hardened relay, admitted Bifrost path, fresh checks on submit/run/resume (`tests/live_pi.py`, `tests/live_ai.py`, `tests/test_relay*.py`). OpenCode remains disabled until flags verified.
- [~] **T04 — Safety policies and cap experiment (R2,R3):** `policy.py`,
  `src/nightshift/canary.py`. Acceptance: `tests.test_policy`; canary suite must pass on
  the host. **Partial:** evaluate remaining cap behavior; nested DSH still denies namespace creation.
- [x] **T05 — Controller (R2,R3,R4):** source fingerprints before export/completion, disk budget enforcement, link/special-file rejection and interruption evidence (`tests/test_t05.py`, `tests/live_runtime.py`).
- [~] **T06 — Skills and efficiency (R3,R9):** `skills/*/SKILL.md`.
  Acceptance: no global installs; RTK not evaluated. **Partial.**
- [x] **T07 — Browser and visual gate (R6):** controller media allowlist/output approval/reference hashes, durable per-take ledger, FFprobe+decode verification, offline gallery, confined Playwright+Brave check and local vision positive control (`tests/test_t07.py`, `tests/live_media.py`, `tests/live_vision.py`). Real generative service routes require per-run approval and live probe.
- [ ] **T08 — Live conversational pilot (R7):** verify a real isolated submission and cross-agent review in OpenCode and DSH, beyond discovery and simulated process tests.
- [ ] **T09 — Benchmarks (R9):** `benchmarks/tasks/*`, measured preflight.
  Acceptance: measured comparison, no invented token metrics. **Blocked:** needs
  an admitted isolated AI harness before comparing models.
- [ ] **T10 — Overnight pilot and cleanup (R1–R9):** **Blocked:** AI transport and applicable media/visual gates; see `NIGHT-REEL-UNBLOCK.md`.
