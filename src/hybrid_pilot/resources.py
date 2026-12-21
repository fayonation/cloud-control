from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from . import paths
from .budget import has_marker, make_markers
from .paths import CONFIG_DIR, RUNS_DIR, ensure_private_dir, now_iso, read_json, write_json_private
from .telemetry import append_metric

OWNED_STATE = RUNS_DIR / "_state" / "owned_resident.json"
PILOT_MODEL_IDS = {
    "qwen4-35b-a3b-nvfp4-basalt-ram",
    "qwen4-35b-a3b-nvfp4-basalt",
    "deepseek-v4.1-flash-1214-xolotl-fast",
}


def load_roles() -> dict:
    return read_json(CONFIG_DIR / "roles.json", {})


def _run(argv: list[str], timeout: float = 30.0, env: dict | None = None) -> tuple[int, str, str]:
    try:
        cp = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env if env is not None else os.environ.copy(),
        )
        return cp.returncode, cp.stdout, cp.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError as exc:
        return 127, "", str(exc)


def local_model_capacity() -> dict | None:
    rc, out, err = _run([str(paths.LOCAL_MODEL_BIN), "capacity", "--json"], timeout=15)
    if rc != 0:
        return None
    try:
        data = json.loads(out)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def admission_capacity() -> dict | None:
    rc, out, _ = _run([str(paths.LOCAL_ADMIT_BIN), "capacity"], timeout=15)
    if rc != 0:
        return None
    try:
        data = json.loads(out)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def admission_status() -> dict | None:
    rc, out, _ = _run([str(paths.LOCAL_ADMIT_BIN), "status"], timeout=15)
    if rc != 0:
        return None
    try:
        data = json.loads(out)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def resident_state() -> dict:
    data = read_json(paths.LOCAL_MODEL_STATE, {})
    if not isinstance(data, dict):
        return {"primary": None, "residents": []}
    residents = data.get("residents") if isinstance(data.get("residents"), list) else []
    return {"primary": data.get("primary"), "residents": residents}


def resident_ids() -> list[str]:
    st = resident_state()
    out = []
    for row in st.get("residents") or []:
        if isinstance(row, dict) and row.get("id"):
            out.append(str(row["id"]))
    if not out and isinstance(st.get("primary"), str) and st["primary"]:
        out.append(st["primary"])
    return out


def read_owned() -> dict | None:
    data = read_json(OWNED_STATE, None)
    return data if isinstance(data, dict) else None


def write_owned(data: dict | None) -> None:
    ensure_private_dir(OWNED_STATE.parent)
    if data is None:
        try:
            OWNED_STATE.unlink()
        except OSError:
            pass
    else:
        write_json_private(OWNED_STATE, data)


def _capacity_brief(cap: dict | None) -> dict:
    if not isinstance(cap, dict):
        return {"available": False}
    gpu = cap.get("gpu") or {}
    ram = cap.get("ram") or {}
    adm = cap.get("admission") or {}
    residents = [r.get("id") for r in (cap.get("residents") or []) if isinstance(r, dict)]
    return {
        "available": True,
        "gpu_free_mib": gpu.get("free_mib"),
        "gpu_used_mib": gpu.get("used_mib"),
        "ram_available_mib": ram.get("available_mib"),
        "residents": residents,
        "admission_gate": adm.get("gate"),
        "active_slots": adm.get("active_slots"),
        "queued": adm.get("queued"),
        "gateway_reachable": (cap.get("gateway") or {}).get("reachable"),
    }


def switch_model(required: str, timeout: float = 300.0, run_dir: Path | None = None) -> dict:
    """Switch to `required` through the existing engine switcher only.

    Includes the approved small-VRAM `--free-vram` path (park approved apps,
    release idle ComfyUI/Maestro weights, restart them after the load). Never
    force-stops an occupied model for a large/unknown shortfall.
    Returns {ok, error?, used_free_vram}.
    """
    rc, out, err = _run(
        [str(paths.LOCAL_MODEL_BIN), "switch", required, "--yes"],
        timeout=timeout,
    )
    used_free_vram = False
    if rc != 0 and rc != 124:
        # If the switch failed only because a small amount of VRAM is held
        # by an approved parkable/stoppable holder, use the existing engine
        # switcher's --free-vram path. Never use it for large/unknown shortfalls.
        check_rc, check_out, _ = _run(
            [str(paths.LOCAL_MODEL_BIN), "freevram", "check", required, "--json"],
            timeout=15,
        )
        covers = False
        shortfall = None
        coverable = []
        if check_rc == 0:
            try:
                chk = json.loads(check_out)
                covers = bool(chk.get("covers"))
                shortfall = chk.get("shortfall")
                coverable = chk.get("coverable") or []
            except Exception:
                covers = False
                shortfall = None
                coverable = []
            if covers and isinstance(shortfall, (int, float)) and 0 <= shortfall <= 512:
                rc, out, err = _run(
                    [str(paths.LOCAL_MODEL_BIN), "switch", required, "--yes", "--free-vram"],
                    timeout=timeout,
                )
                used_free_vram = rc == 0
                if used_free_vram and run_dir is not None:
                    append_metric(
                        run_dir,
                        {
                            "event": "model_switch_free_vram",
                            "to": required,
                            "shortfall_mib": shortfall,
                            "coverable": [c.get("name") for c in coverable if isinstance(c, dict)],
                        },
                    )
    if rc == 0:
        return {"ok": True, "used_free_vram": used_free_vram}
    return {"ok": False, "error": "switch_timeout" if rc == 124 else "switch_failed"}


def ensure_role_ready(run_dir: Path, run_id: str, role: str, timeout: float = 300.0, run_meta: dict | None = None) -> dict:
    """Ensure the exact local role model is resident using the existing switcher.

    Foreign residents are handled by the managed handoff (handoff.py) when the
    run authorizes it (or the resident is pilot-manageable); otherwise the
    legacy fail-closed `resident_occupied` behavior applies. Never unloads a
    foreign resident by force. Returns a dict with ok/error/switched/probe.
    """
    if has_marker(run_dir, "STOP"):
        return {"ok": False, "error": "run_stopped"}
    if has_marker(run_dir, "PAUSE"):
        return {"ok": False, "error": "run_paused"}
    roles = load_roles().get("local") or {}
    cfg = roles.get(role)
    if not isinstance(cfg, dict):
        return {"ok": False, "error": "invalid_local_role"}
    required = str(cfg.get("registry_id") or "")
    if not required:
        return {"ok": False, "error": "role_registry_id_missing"}

    cap_before = local_model_capacity()
    if not isinstance(cap_before, dict):
        append_metric(run_dir, {"event": "resource_error", "role": role, "reason": "capacity_unavailable"})
        return {"ok": False, "error": "local_model_unavailable"}
    adm = admission_status()
    if isinstance(adm, dict):
        if adm.get("paused"):
            return {"ok": False, "error": "admission_paused"}
        if int(adm.get("active_slots") or 0) > 0 or int(adm.get("queue") or 0) > 0:
            append_metric(
                run_dir,
                {
                    "event": "resource_blocked",
                    "role": role,
                    "reason": "admission_busy",
                    "active_slots": adm.get("active_slots"),
                    "queue": adm.get("queue"),
                },
            )
            return {"ok": False, "error": "admission_busy"}

    brief_before = _capacity_brief(cap_before)

    # Managed handoff / legacy path, delegated to handoff.py so the switch
    # machinery, probe, persisted state and restore live in one place.
    from . import handoff  # local import: handoff imports resources

    if run_meta is None:
        run_meta = read_json(run_dir / "run.json", {}) or {}
    res = handoff.prepare(run_dir, run_meta, role, timeout_s=timeout)
    cap_after = local_model_capacity() or {}
    brief_after = _capacity_brief(cap_after)
    if res.get("ok"):
        res.setdefault("before", brief_before)
        res.setdefault("after", brief_after)
        if not res.get("switched"):
            append_metric(
                run_dir,
                {
                    "event": "resource_ready",
                    "role": role,
                    "model_id": required,
                    "route": cfg.get("route"),
                    "reused": True,
                    "before": brief_before,
                    "after": brief_after,
                },
            )
        return res
    error = str(res.get("error") or "")
    if error == "resident_occupied":
        append_metric(
            run_dir,
            {"event": "resource_blocked", "role": role, "reason": "resident_occupied", "residents": res.get("residents") or []},
        )
    return res


def acquire_lease(request_id: str, model_id: str, deadline_s: int = 300) -> dict:
    rc, out, err = _run(
        [
            str(paths.LOCAL_ADMIT_BIN),
            "admit",
            "--request-id",
            request_id,
            "--model",
            model_id,
            "--priority",
            "fast",
            "--deadline",
            str(deadline_s),
        ],
        timeout=20,
    )
    if rc != 0:
        return {"decision": "rejected", "error": "admit_failed"}
    try:
        data = json.loads(out)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    return {"decision": "rejected", "error": "admit_malformed"}


def lease_id_from(data: dict) -> str | None:
    for key in ("lease_id", "leaseId", "id"):
        val = data.get(key)
        if isinstance(val, str) and val:
            return val
    for key in ("lease", "admission"):
        sub = data.get(key)
        if isinstance(sub, dict):
            for k in ("id", "lease_id", "leaseId"):
                val = sub.get(k)
                if isinstance(val, str) and val:
                    return val
    return None


def release_lease(lease_id: str | None, request_id: str, outcome: str = "completed") -> None:
    if lease_id:
        _run([str(paths.LOCAL_ADMIT_BIN), "release", "--lease-id", lease_id, "--outcome", outcome], timeout=15)
    else:
        _run([str(paths.LOCAL_ADMIT_BIN), "cancel", "--request-id", request_id], timeout=15)


def cleanup_owned_model() -> dict:
    owned = read_owned()
    if not owned or not owned.get("id"):
        return {"ok": True, "skipped": "no_owned_model"}
    model_id = str(owned["id"])
    ids = resident_ids()
    if model_id not in ids:
        write_owned(None)
        return {"ok": True, "skipped": "owned_model_not_resident", "model_id": model_id}
    adm = admission_status()
    if isinstance(adm, dict) and (
        int(adm.get("active_slots") or 0) > 0 or int(adm.get("queue") or 0) > 0
    ):
        return {"ok": False, "error": "admission_busy", "model_id": model_id}
    rc, out, err = _run([str(paths.LOCAL_MODEL_BIN), "stop", model_id, "--yes"], timeout=120)
    if rc != 0:
        return {"ok": False, "error": "stop_failed", "model_id": model_id, "rc": rc}
    write_owned(None)
    return {"ok": True, "stopped": model_id}
