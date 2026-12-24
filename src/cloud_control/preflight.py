"""Mandatory deterministic preflight for Cloud Control runs.

Before any autonomous run consumes cloud orchestration attempts, verify every
capability the specific job requires — with real, bounded probes, not config
existence. Produces a readiness report of PASS / RECOVERABLE / BLOCKED items
with concrete remedies, attempts authorized automatic recovery first, and
refuses to start the production countdown or cloud orchestration while a
mandatory prerequisite is unavailable.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

from . import breaker, budget, handoff, paths, rendering, resources, telemetry
from .paths import CONFIG_DIR, OPENCODE_BIN, PILOT_ROOT, read_json

PASS = "PASS"
RECOVERABLE = "RECOVERABLE"
BLOCKED = "BLOCKED"

CAPABILITY_CHECKER = paths.HOME / ".agents" / "scripts" / "opencode_capability_check.py"
BWRAP = Path("/usr/bin/bwrap")
GATEWAY_PROBE_TIMEOUT_S = 8.0
SWITCH_DRYRUN_TIMEOUT_S = 45.0

# Local roles a job may need; visual-reviewer only matters for rendering.
CORE_LOCAL_ROLES = ("qwen4-worker",)


def _item(name: str, state: str, detail: str = "", remedy: str | None = None) -> dict:
    return {"name": name, "state": state, "detail": str(detail)[:400], "remedy": remedy}


def _run(argv: list[str], timeout: float = 20.0) -> tuple[int, str, str]:
    return resources._run(argv, timeout=timeout)


def check_launcher() -> dict:
    launcher = PILOT_ROOT / "bin" / "cloud-control"
    if not launcher.is_file():
        return _item("launcher", BLOCKED, "bin/cloud-control missing", "restore the lab launcher from the repository")
    rc, out, err = _run(["/usr/bin/python3", "-c", "import sys; sys.path.insert(0, %r); import cloud_control.cli" % str(PILOT_ROOT / "src")], timeout=20)
    if rc != 0:
        return _item("launcher", BLOCKED, f"controller import failed: {(err or out).strip()[-200:]}", "fix the controller package import")
    return _item("launcher", PASS, "launcher and controller import cleanly")


def check_parent_capability(session_dir: str | None = None) -> dict:
    """Parent-session capability health: the lab config must not brick sessions
    moved into it (2026-12-20 incident), and the session context must be healthy."""
    if not CAPABILITY_CHECKER.is_file():
        return _item(
            "parent_capability",
            BLOCKED,
            "opencode_capability_check.py missing",
            f"restore {CAPABILITY_CHECKER} (session-move hardening, 2026-12-20)",
        )
    targets = [PILOT_ROOT]
    if session_dir:
        sd = Path(session_dir).expanduser().resolve()
        if sd.is_dir() and sd not in targets:
            targets.append(sd)
    problems = []
    for target in targets:
        rc, out, err = _run(
            ["/usr/bin/python3", str(CAPABILITY_CHECKER), str(target), "--json"],
            timeout=30,
        )
        if rc != 0:
            problems.append(f"{target}: {(out or err).strip()[-200:]}")
    if problems:
        return _item(
            "parent_capability",
            BLOCKED,
            "capability loss detected: " + "; ".join(problems),
            "repair project config permissions (no top-level deny-all); agent-scoped rules only",
        )
    return _item("parent_capability", PASS, f"capability check healthy for {len(targets)} target(s)")


def check_workspace(target: Path) -> dict:
    target = Path(target)
    if not target.is_dir():
        return _item("workspace", BLOCKED, f"target missing: {target}", "create or correct --target")
    if target == Path("/") or target == paths.HOME:
        return _item("workspace", BLOCKED, "refusing filesystem root or home as target", "pass a dedicated task workspace")
    try:
        rel = target.relative_to(PILOT_ROOT)
        if rel != Path("."):
            return _item("workspace", BLOCKED, f"target is inside the lab repo ({rel})", "use a separate task workspace; never move sessions into the lab repo")
    except ValueError:
        pass
    if not os.access(target, os.W_OK | os.X_OK):
        return _item("workspace", BLOCKED, f"target not writable: {target}", "fix workspace permissions")
    probe = target / ".cloud-control-preflight-probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as exc:
        return _item("workspace", BLOCKED, f"target write probe failed: {type(exc).__name__}", "fix workspace permissions")
    return _item("workspace", PASS, f"target writable and isolated: {target}")


def check_roles_routes(meta: dict) -> dict:
    roles = resources.load_roles()
    orch_name = str((meta.get("orchestrator") or {}).get("name") or "mimo")
    cloud_roles = roles.get("cloud") or {}
    if orch_name not in cloud_roles:
        return _item("roles_routes", BLOCKED, f"orchestrator role missing: {orch_name}", "check config/roles.json cloud entries")
    local_ids = set()
    rc, out, _ = _run([str(paths.LOCAL_MODEL_BIN), "list"], timeout=20)
    if rc == 0:
        for line in (out or "").splitlines():
            if line.strip():
                local_ids.add(line.split()[0])
    if not local_ids:
        return _item("roles_routes", BLOCKED, "local-model list unavailable", "run `local-model list` manually and fix the registry")
    missing = []
    for role_name, cfg in (roles.get("local") or {}).items():
        if not isinstance(cfg, dict):
            continue
        rid = str(cfg.get("registry_id") or "")
        if rid and rid not in local_ids:
            missing.append(f"{role_name}->{rid}")
    if missing:
        return _item("roles_routes", BLOCKED, "role registry ids missing: " + ", ".join(missing), "onboard the missing models or update config/roles.json")
    return _item("roles_routes", PASS, f"orchestrator {orch_name} and {len(local_ids)} registry ids resolve")


def check_local_inference() -> dict:
    cap = resources.local_model_capacity()
    if not isinstance(cap, dict):
        return _item("local_inference", BLOCKED, "local-model capacity unavailable", "run `local-model capacity --json` and fix the reported problem")
    gateway_ok = bool((cap.get("gateway") or {}).get("reachable"))
    adm_rc, adm_out, _ = _run([str(paths.LOCAL_ADMIT_BIN), "health"], timeout=15)
    adm_ok = adm_rc == 0
    if not gateway_ok or not adm_ok:
        return _item("local_inference", BLOCKED, f"gateway reachable={gateway_ok}, admission healthy={adm_ok}", "check bifrost/admission services (`local-model status`)")
    return _item("local_inference", PASS, f"gateway reachable, admission sidecar {'healthy' if adm_ok else 'unhealthy'}")


def check_admission_gate(meta: dict, recover: bool = True) -> dict:
    """Admission readiness; pilot-owned pauses are auto-resumed (authorized recovery)."""
    rc, out, _ = _run([str(paths.LOCAL_MODEL_BIN), "admission", "status", "--json"], timeout=15)
    if rc != 0:
        return _item("admission_gate", BLOCKED, "admission status unavailable", "run `local-model admission status` manually")
    try:
        import json as _json

        data = _json.loads(out or "{}")
    except ValueError:
        return _item("admission_gate", BLOCKED, "admission status not JSON", "inspect the admission sidecar")
    if not isinstance(data,dict) or data.get("reachable") is not True:
        return _item("admission_gate", BLOCKED, "admission unknown", "check sidecar")
    if data.get("paused") is False:
        if data.get("active_slots") != 0 or data.get("queue") != 0:
            return _item("admission_gate", BLOCKED, "active or queued work", "wait for idle admission")
        return _item("admission_gate", PASS, "admission gate running")
    reason = str(data.get("reason") or "")
    run_id = str(meta.get("run_id") or "")
    pilot_owned = run_id and reason in (f"cloud-control-handoff:{run_id}",
                                        f"cloud-control-restore:{run_id}",
                                        f"hybrid-handoff:{run_id}",
                                        f"hybrid-restore:{run_id}")
    if pilot_owned and recover:
        if handoff.resume_admission():
            telemetry.append_metric(
                Path(meta.get("_run_dir") or "/tmp"),
                {"event": "preflight_recovery", "action": "admission_resume", "reason": reason},
            ) if meta.get("_run_dir") else None
            return _item("admission_gate", PASS, f"pilot-owned pause auto-resumed (reason: {reason})")
        return _item("admission_gate", BLOCKED, f"admission paused ({reason}); pilot resume failed", "resume manually: `local-model admission resume --yes`")
    return _item(
        "admission_gate",
        BLOCKED,
        f"admission gate paused (reason: {reason or 'unknown'})",
        "this pause is not pilot-owned; resume it only if intentional (`local-model admission resume --yes`)",
    )


def check_resource_fit(meta: dict) -> dict:
    cap = resources.local_model_capacity()
    if not isinstance(cap, dict):
        return _item("resource_fit", RECOVERABLE, "capacity snapshot unavailable", "re-run preflight; GPU/RAM fit could not be measured")
    gpu = cap.get("gpu") or {}
    ram = cap.get("ram") or {}
    free_mib = gpu.get("free_mib")
    ram_available = ram.get("available_mib")
    residents = [r.get("id") for r in (cap.get("residents") or []) if isinstance(r, dict)]
    roles = (resources.load_roles().get("local") or {})
    needed = []
    for role_name in CORE_LOCAL_ROLES:
        cfg = roles.get(role_name)
        if isinstance(cfg, dict) and cfg.get("registry_id") not in residents:
            needed.append(int(cfg.get("vram_mib") or 0))
    required_mib = max(needed) if needed else 0
    runs_dir = paths.RUNS_DIR
    try:
        disk = shutil.disk_usage(runs_dir if runs_dir.exists() else paths.HOME)
        disk_free_mb = disk.free // (1024 * 1024)
    except OSError:
        disk_free_mb = None
    caps = meta.get("caps") or {}
    run_disk_mb = float(caps.get("run_disk_mb") or 512)
    problems = []
    if isinstance(free_mib, (int, float)) and required_mib and free_mib + 15360 < required_mib and not residents:
        # Only a real problem when nothing can be loaded into current free space
        # AND no resident exists to reuse; the switcher frees the resident first.
        problems.append(f"GPU free {free_mib} MiB below role need {required_mib} MiB with no resident to unload")
    if isinstance(ram_available, (int, float)) and ram_available < 2048:
        problems.append(f"RAM available {ram_available} MiB critically low")
    if disk_free_mb is not None and disk_free_mb < run_disk_mb + 512:
        problems.append(f"disk free {disk_free_mb} MiB below run cap {run_disk_mb:.0f} MiB + margin")
    if problems:
        return _item("resource_fit", BLOCKED, "; ".join(problems), "free capacity (close heavy apps) or lower the run disk cap; GPU-heavy jobs run serially")
    return _item("resource_fit", PASS, f"GPU free {free_mib} MiB, RAM {ram_available} MiB, disk {disk_free_mb} MiB")


def check_model_switch(meta: dict, roles_needed: list[str]) -> dict:
    """Switch feasibility for the models the job needs (bounded dry-run probes)."""
    authorized = bool(meta.get("allow_model_handoff"))
    residents = resources.resident_ids()
    roles = (resources.load_roles().get("local") or {})
    notes = []
    worst = PASS
    for role_name in roles_needed:
        cfg = roles.get(role_name)
        if not isinstance(cfg, dict):
            return _item("model_switch", BLOCKED, f"local role missing: {role_name}", "check config/roles.json")
        rid = str(cfg.get("registry_id") or "")
        if rid in residents:
            notes.append(f"{role_name}: resident (reuse)")
            continue
        if residents and not authorized and not handoff._pilot_manageable(residents):
            return _item(
                "model_switch",
                BLOCKED,
                f"foreign resident {residents} blocks {role_name} ({rid}) and this run is not handoff-authorized",
                "start with --allow-model-handoff for this authorized job, or load " + rid + " first",
            )
        rc, out, err = _run(
            [str(paths.LOCAL_MODEL_BIN), "switch", rid, "--yes", "--dry-run"],
            timeout=SWITCH_DRYRUN_TIMEOUT_S,
        )
        if rc == 0:
            notes.append(f"{role_name}: switch feasible (dry-run)")
        else:
            state = RECOVERABLE if authorized else BLOCKED
            remedy = (
                "managed handoff will attempt the switch at first dispatch; verify with `local-model status`"
                if authorized
                else "authorize handoff (--allow-model-handoff) or load " + rid + " manually"
            )
            if state == BLOCKED:
                return _item("model_switch", BLOCKED, f"dry-run switch for {role_name} failed: {(err or out).strip()[-160:]}", remedy)
            worst = RECOVERABLE
            notes.append(f"{role_name}: dry-run inconclusive ({(err or out).strip()[-80:]})")
    if worst == RECOVERABLE:
        return _item("model_switch", RECOVERABLE, "; ".join(notes), "managed handoff recovers at dispatch; this preflight cannot fully prove the switch")
    return _item("model_switch", PASS, "; ".join(notes) or "all needed models resident")


def check_services(meta: dict) -> dict:
    problems = []
    if not (OPENCODE_BIN.is_file() and os.access(OPENCODE_BIN, os.X_OK)):
        problems.append("opencode binary missing")
    if not paths.LOCAL_KEY_PATH.is_file():
        problems.append("local gateway key missing")
    if not (PILOT_ROOT / ".opencode" / "plugins" / "cloud-control-guard.ts").is_file():
        problems.append("cloud-control-guard plugin missing")
    if not BWRAP.is_file():
        problems.append("bwrap missing (worker isolation)")
    else:
        rc, _, err = _run(
            [str(BWRAP), "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin", "--ro-bind", "/lib", "/lib",
             "--ro-bind", "/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--", "/bin/true"],
            timeout=20,
        )
        if rc != 0:
            problems.append(f"bwrap smoke failed: {(err or '').strip()[-120:]}")
    if problems:
        return _item("services", BLOCKED, "; ".join(problems), "restore the missing service/binary before running")
    return _item("services", PASS, "opencode, key, guard plugin and bwrap isolation verified")


def check_rendering(meta: dict, prompt: str | None, requires: bool, recover: bool = True) -> dict:
    if not requires:
        return _item("rendering", PASS, "job does not require rendering; managed route not probed")
    caps = meta.get("caps") or {}
    semantics = budget.cap_semantics(caps.get("renders"))
    if semantics == "disabled":
        return _item(
            "rendering",
            BLOCKED,
            "job requires rendering but budget profile disables renders (renders: 0)",
            "use the long_session profile (unmetered local renders) or narrow the job scope; never raise cloud caps for this",
        )
    caps = meta.get("caps") or {}
    if recover and meta.get("allow_model_handoff") is True and caps.get("continuous_loop"):
        # Long-session workers share the GPU with the text model. Verify the
        # managed route WITHOUT starting ComfyUI; render tasks start and stop
        # it through the admission-gated lifecycle on demand.
        pre = rendering.probe(start_if_down=False)
        if pre.get("ok"):
            return _item("rendering", PASS, f"managed render route ready ({pre.get('state')})")
        if pre.get("state") == "down" and pre.get("automatic_stop_supported") is True:
            return _item("rendering", PASS,
                         "managed render route ready (deferred; per-task lifecycle starts/stops engine)")
    result = rendering.probe(start_if_down=recover)
    if recover and result.get("state") == "headroom" and meta.get("_supervised_start"):
        if result.get("automatic_stop_supported") is not True:
            return _item("rendering", BLOCKED, result["remedy"] + "; resident retained: automatic ComfyUI shutdown unverified",
                         "verify full shutdown coverage and restoration before parking the resident")
        parked = handoff.park_for_render(meta)
        if parked.get("ok"):
            result = rendering.probe(start_if_down=True)
        else:
            return _item("rendering", BLOCKED, parked["error"], result["remedy"])
    if result.get("ok"):
        started = result.get("started")
        detail = f"managed render route ready ({result.get('state')})" + ("; engines auto-started during recovery" if started else "")
        return _item("rendering", PASS, detail)
    if result.get("state") == "down" and recover:
        # One authorized recovery already attempted inside probe(start_if_down=True).
        return _item(
            "rendering",
            BLOCKED,
            f"managed render engines not ready after managed start attempt: {result.get('remedy')}",
            "retry preflight; if engines stay down, inspect comfy-maestro-control before the run",
        )
    return _item("rendering", BLOCKED, str(result.get("remedy") or result.get("state")), "fix the managed render route before a rendering job")


def check_outputs(target: Path, prompt: str | None) -> dict:
    notes = []
    if not os.access(target, os.W_OK):
        return _item("outputs", BLOCKED, "authorized output location not writable", "fix target permissions")
    text = str(prompt or "")
    if "Visual AI Outputs" in text:
        dest = paths.HOME / "Desktop" / "Visual AI Outputs"
        if dest.is_dir() and os.access(dest, os.W_OK):
            notes.append("Desktop Visual AI Outputs writable (managed route destination)")
        else:
            notes.append("Desktop Visual AI Outputs missing/unwritable — workers must use the managed route to create it")
    return _item("outputs", PASS, "; ".join(notes) or "target writable")


def check_job_profile(meta: dict, prompt: str | None, requires_rendering: bool, standalone: bool = False) -> dict:
    caps = meta.get("caps") or {}
    if standalone:
        return _item(
            "job_profile",
            RECOVERABLE,
            "no run context: job profile not evaluated",
            "run `cloud-control run` (or pass --run-id) to evaluate the actual job profile and caps",
        )
    problems = []
    attempts = caps.get("cloud_attempts")
    if not isinstance(attempts, (int, float)) or attempts <= 0:
        problems.append("cloud_attempts cap missing or zero")
    hours = caps.get("hours") or caps.get("wall_seconds")
    if not isinstance(hours, (int, float)) or hours <= 0:
        problems.append("execution window missing or zero")
    zero_guard = caps.get("zero_progress_alert_s")
    wall = caps.get("wall_seconds")
    if isinstance(zero_guard, (int, float)) and isinstance(wall, (int, float)) and zero_guard > wall:
        problems.append("zero_progress_alert_s exceeds the execution window")
    if requires_rendering:
        semantics = budget.cap_semantics(caps.get("renders"))
        if semantics == "disabled":
            problems.append("rendering required but renders disabled in profile")
    orch = (meta.get("orchestrator") or {}).get("route")
    if not orch:
        problems.append("orchestrator route unresolved")
    if problems:
        return _item("job_profile", BLOCKED, "; ".join(problems), "align the job scope with the execution profile before starting")
    return _item(
        "job_profile",
        PASS,
        f"window={hours}s cloud_attempts={attempts} renders={budget.cap_semantics(caps.get('renders'))} local_gpu={budget.cap_semantics(caps.get('local_gpu_seconds'))} orchestrator={orch}",
    )


def check_monitoring(meta: dict) -> dict:
    from . import alerts

    channels = alerts.alert_channels_available(meta)
    missing = []
    if not channels["audit_file"]:
        missing.append("audit file")
    notes = []
    if channels["desktop"]:
        notes.append("desktop notifications")
    if channels["origin_chat"]:
        notes.append(f"origin chat ({channels['origin_session']})")
    if not channels["origin_chat"]:
        notes.append("no origin session recorded: alerts stay file/desktop only")
        if meta.get("requires_rendering") and meta.get("run_id"):
            missing.append("origin chat")
    if missing:
        return _item("monitoring", BLOCKED, "alert fan-out unavailable: " + ", ".join(missing), "fix the run directory permissions")
    return _item("monitoring", PASS, "alert channels: " + ", ".join(notes))


def check_limits(meta: dict, standalone: bool = False) -> dict:
    caps = meta.get("caps") or {}
    if standalone:
        return _item(
            "limits",
            RECOVERABLE,
            "no run context: caps not evaluated",
            "run `cloud-control run` (or pass --run-id) to evaluate the actual budget caps and deadline",
        )
    deadline = budget.deadline_from_meta(meta)
    remaining = round(deadline - time.time(), 1) if deadline else None
    if deadline is not None and remaining is not None and remaining <= 0:
        return _item("limits", BLOCKED, "deadline already reached", "start a fresh run window")
    summary = {
        "wall_seconds": caps.get("wall_seconds"),
        "cloud_attempts": caps.get("cloud_attempts"),
        "cloud_usd": caps.get("cloud_usd"),
        "local_gpu_seconds": budget.cap_semantics(caps.get("local_gpu_seconds")),
        "renders": budget.cap_semantics(caps.get("renders")),
        "deadline_remaining_s": remaining,
        "continuous_loop": bool(caps.get("continuous_loop")),
        "max_tasks": caps.get("max_tasks"),
    }
    return _item("limits", PASS, json_dumps_brief(summary))


def json_dumps_brief(obj: dict) -> str:
    import json

    return json.dumps(obj, separators=(",", ":"), sort_keys=True)[:380]


def run_preflight(
    run_dir: Path | None = None,
    run_meta: dict | None = None,
    target: Path | str | None = None,
    prompt: str | None = None,
    requires_rendering: bool | None = None,
    session_dir: str | None = None,
    recover: bool = True,
    supervised_start: bool = False,
) -> dict:
    """Run the full deterministic preflight and return the readiness report."""
    started = time.monotonic()
    meta = dict(run_meta or {})
    meta["_supervised_start"] = supervised_start and run_dir is not None
    if run_dir is not None:
        meta["_run_dir"] = str(run_dir)
        on_disk = read_json(Path(run_dir) / "run.json", {}) or {}
        for key in ("caps", "orchestrator", "run_id", "allow_model_handoff", "notify_session", "render_access"):
            if key in on_disk and key not in meta:
                meta[key] = on_disk[key]
    if target is None:
        target = meta.get("target_path")
    if prompt is None:
        prompt = meta.get("prompt")
    requires = rendering.job_requires_rendering(prompt, meta.get("requires_rendering") if meta.get("requires_rendering") is not None else requires_rendering)
    meta["requires_rendering"] = bool(requires)
    # Standalone mode (CLI preflight without a run): job profile and limits
    # cannot be evaluated, so they report RECOVERABLE instead of BLOCKED.
    # The run itself re-checks both with full context and blocks there.
    standalone = run_meta is None and run_dir is None

    # Authorized recovery before declaring blockers.
    recovered = []
    if recover:
        stale = handoff.recover_stale()
        for entry in stale:
            if entry.get("ok"):
                recovered.append({"action": "stale_handoff_restore", **{k: v for k, v in entry.items() if k != "ok"}})

    roles_needed = list(CORE_LOCAL_ROLES)
    roles = (resources.load_roles().get("local") or {})
    text = str(prompt or "").lower()
    if "deepseek" in text and "deepseek-reviewer" in roles:
        roles_needed.append("deepseek-reviewer")
    if requires and "visual-reviewer" in roles:
        roles_needed.append("visual-reviewer")

    checks = [
        check_launcher(),
        check_parent_capability(session_dir),
        check_workspace(Path(target) if target else Path(".")),
        check_roles_routes(meta),
        check_local_inference(),
        check_admission_gate(meta, recover=recover),
        check_resource_fit(meta),
        check_model_switch(meta, roles_needed),
        check_services(meta),
        check_outputs(Path(target) if target else Path("."), prompt),
        check_job_profile(meta, prompt, requires, standalone=standalone),
        check_monitoring(meta),
        check_limits(meta, standalone=standalone),
    ]
    checks.append(check_rendering(meta,prompt,requires,recover=recover and
                                  all(c["state"] != BLOCKED for c in checks)))
    items = {c["name"]: c for c in checks}
    blocked = [c for c in checks if c["state"] == BLOCKED]
    recoverable = [c for c in checks if c["state"] == RECOVERABLE]
    report = {
        "schema": 1,
        "run_id": meta.get("run_id"),
        "run_ready": not blocked,
        "state": BLOCKED if blocked else (RECOVERABLE if recoverable else PASS),
        "requires_rendering": bool(requires),
        "roles_needed": roles_needed,
        "checks": checks,
        "blocked": [c["name"] for c in blocked],
        "recoverable": [c["name"] for c in recoverable],
        "recovered": recovered,
        "checked_at": paths.now_iso(),
        "duration_s": round(time.monotonic() - started, 2),
        "note": "Preflight is deterministic and consumes zero cloud attempts. RECOVERABLE items are retried at dispatch; BLOCKED items prevent cloud orchestration from starting.",
    }
    if run_dir is not None:
        try:
            from .paths import write_json_private

            write_json_private(Path(run_dir) / "preflight.json", report)
            telemetry.append_metric(run_dir, {"event": "preflight", "state": report["state"], "blocked": report["blocked"], "recoverable": report["recoverable"], "duration_s": report["duration_s"]})
        except OSError:
            pass
    return report


def summarize_report(report: dict) -> str:
    lines = []
    for check in report.get("checks", []):
        mark = {"PASS": "ok", "RECOVERABLE": "!!", "BLOCKED": "XX"}.get(check["state"], "??")
        lines.append(f"[{mark}] {check['name']}: {check['detail']}")
        if check["state"] != PASS and check.get("remedy"):
            lines.append(f"     remedy: {check['remedy']}")
    if report.get("recovered"):
        lines.append("recovered: " + json_dumps_brief(report["recovered"][0]) if len(report["recovered"]) == 1 else f"recovered: {len(report['recovered'])} action(s)")
    return "\n".join(lines)
