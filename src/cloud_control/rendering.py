"""Managed local rendering access for Cloud Control runs.

Rendering in this lab means the managed local Studio route only: engines
(ComfyUI/Maestro) are launched and observed exclusively through
`comfy-maestro-control`, never through direct engine ports or ad-hoc processes.

This module provides:
- `job_requires_rendering`: derive whether a job needs rendering (explicit
  flag or bounded keyword detection on the goal/prompt).
- `probe`: functional check of the managed render route (binary + module +
  lifecycle controller state) — configuration existence alone never passes.
- `sandbox_route_args`: read-only bwrap binds giving an authorized worker the
  managed lifecycle controller without exposing write access.
- `meter_report`: count video outputs from a validated worker report so
  `renders_used` is genuinely metered.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from . import paths
from .paths import ensure_private_dir, now_iso

VISUAL_AI_CONTROL = paths.HOME / ".local" / "bin" / "comfy-maestro-control"
VISUAL_AI_MODULE = paths.HOME / ".local" / "bin" / "comfy_maestro_control.py"
PROBE_TIMEOUT_S = 20.0
VIDEO_SUFFIXES = {".mp4", ".webm", ".mkv", ".mov", ".avi"}

RENDER_KEYWORDS = (
    "render", "renders", "rendering", "video", "videos", "commercial",
    "commercials", "film", "films", "clip", "clips", "mp4", "animation",
    "animated", "footage", "montage",
)


def job_requires_rendering(prompt: str | None, explicit: bool | None = None) -> bool:
    """True when the job explicitly requires rendering or its goal mentions it."""
    if explicit is not None:
        return bool(explicit)
    text = str(prompt or "").lower()
    return any(keyword in text for keyword in RENDER_KEYWORDS)


def managed_route_present() -> dict:
    return {
        "binary": VISUAL_AI_CONTROL.is_file(),
        "module": VISUAL_AI_MODULE.is_file(),
    }


def probe(start_if_down: bool = False, timeout_s: float = PROBE_TIMEOUT_S) -> dict:
    """Functional probe of the managed render route.

    Returns {ok, state, engines, remedy, started?}. `state` is one of
    ready | down | route_missing | probe_failed. Never starts engines by
    default; `start_if_down` is the authorized bounded recovery used by
    preflight when the job requires rendering.
    """
    present = managed_route_present()
    if not (present["binary"] and present["module"]):
        return {
            "ok": False,
            "state": "route_missing",
            "engines": {},
            "remedy": "managed render route missing: install comfy-maestro-control (+ comfy_maestro_control.py) in ~/.local/bin",
        }
    try:
        cp = subprocess.run(
            [str(VISUAL_AI_CONTROL), "--json", "status"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "state": "probe_failed", "engines": {}, "remedy": f"comfy-maestro-control status probe failed: {type(exc).__name__}"}
    if cp.returncode != 0:
        return {"ok": False, "state": "probe_failed", "engines": {}, "remedy": "comfy-maestro-control status exited non-zero; inspect the lifecycle controller"}
    try:
        data = json.loads(cp.stdout or "{}")
    except ValueError:
        return {"ok": False, "state": "probe_failed", "engines": {}, "remedy": "comfy-maestro-control status did not return JSON"}
    engines = data.get("engines") if isinstance(data, dict) else None
    if not isinstance(engines,dict) or not isinstance(engines.get("comfy"),dict):
        return {"ok":False,"state":"probe_failed","remedy":"Missing ComfyUI status"}
    brief = {}
    any_ready = False
    for name, eng in engines.items():
        if not isinstance(eng, dict):
            continue
        if (eng.get("unknown") is not False or eng.get("busy") is not False
                or eng.get("sessions") or (name != "comfy" and eng.get("running") is not False)):
            return {"ok":False,"state":"occupied","remedy":f"{name} busy, claimed or unknown"}
        if name == "comfy":
            any_ready = all(eng.get(k) is True for k in ("running","ready","managed"))
        brief[name] = {
            "running": bool(eng.get("running")),
            "ready": bool(eng.get("ready")),
            "busy": bool(eng.get("busy")),
            "managed": bool(eng.get("managed")),
            "lifecycle": eng.get("lifecycle"),
            "automatic_stop_supported": eng.get("automatic_stop_supported") is True,
        }
    if engines["comfy"].get("automatic_stop_supported") is not True:
        return {"ok": False, "state": "shutdown_unverified", "engines": brief,
                "remedy": "Automatic ComfyUI shutdown unverified; retain resident and do not start or submit"}
    if any_ready:
        return {"ok": True, "state": "ready", "engines": brief, "remedy": None}
    if not start_if_down or engines["comfy"].get("running") is not False:
        return {
            "ok": False,
            "state": "down",
            "engines": brief,
            "automatic_stop_supported": engines["comfy"].get("automatic_stop_supported") is True,
            "remedy": "ComfyUI is not managed, ready and idle; verify comfy-maestro-control status",
        }
    # Authorized bounded recovery: ask the conservative lifecycle controller.
    try:
        cp = subprocess.run(
            [str(VISUAL_AI_CONTROL), "start", "comfy", "--json"],
            capture_output=True,
            text=True,
            timeout=max(timeout_s, 60.0),
        )
        started = cp.returncode == 0
        if not started:
            try:
                error = json.loads(cp.stdout).get("error", "")
            except (ValueError, AttributeError):
                error = ""
            if isinstance(error, str) and error.startswith("ComfyUI deferred:") and "MiB startup headroom" in error:
                return {"ok": False, "state": "headroom", "remedy": error.split(". Wait")[0],
                        "automatic_stop_supported": engines["comfy"].get("automatic_stop_supported") is True}
    except (OSError, subprocess.TimeoutExpired):
        started = False
    # Re-probe once after the managed start attempt.
    if not started:
        return {"ok":False,"state":"start_failed","started":False,
                "remedy":"Managed ComfyUI start failed; reconcile controller status before retry"}
    return dict(probe(start_if_down=False,timeout_s=timeout_s),started=True)


def sandbox_route_args() -> tuple[list[str], str | None]:
    """bwrap args granting a worker the managed render route (read-only).

    Returns (extra_args, path_entry). The worker may invoke the lifecycle
    controller and the owner's media entry points, but cannot write to them;
    engines remain reachable only through the managed controller on loopback.
    """
    if not (VISUAL_AI_CONTROL.is_file() and VISUAL_AI_MODULE.is_file()):
        return [], None
    bind_dir = str(VISUAL_AI_CONTROL.parent)
    return [
        "--ro-bind", str(VISUAL_AI_CONTROL), str(VISUAL_AI_CONTROL),
        "--ro-bind", str(VISUAL_AI_MODULE), str(VISUAL_AI_MODULE),
    ], bind_dir


def meter_report(report: dict) -> dict:
    """Count video outputs in a validated worker report (renders metering).

    Only workspace-relative `changed_paths` entries with video suffixes count;
    duplicates collapse. Returns {count, outputs}.
    """
    outputs = set()
    for entry in report.get("changed_paths") or []:
        if not isinstance(entry, str):
            continue
        try:
            rel = Path(entry)
        except (TypeError, ValueError):
            continue
        if rel.is_absolute() or ".." in rel.parts:
            continue
        if rel.suffix.lower() in VIDEO_SUFFIXES:
            outputs.add(rel.as_posix())
    return {"count": len(outputs), "outputs": sorted(outputs)}


def record_render_metrics(run_dir: Path, role: str, metered: dict, task_id: str | None = None) -> None:
    from .telemetry import append_metric

    append_metric(
        run_dir,
        {
            "event": "render_metered",
            "role": role,
            "task_id": task_id,
            "renders": metered.get("count", 0),
            "outputs": metered.get("outputs", []),
            "ts": now_iso(),
        },
    )
