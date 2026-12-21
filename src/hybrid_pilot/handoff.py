"""Managed local model handoff for authorized Hybrid Lab / Nightshift jobs.

Owner authorization (2026-12-20 incident mission): managed automatic model
handoff is allowed for Studio and Hybrid Lab Nightshift jobs. This module
implements it through the EXISTING trusted machinery only — the engine
switcher (`local-model switch/start/stop`), the admission sidecar
(`local-admit-client`, `local-model admission pause/resume`) and the Bifrost
gateway. It is not a second model manager.

Guarantees:
- Discovers the actual resident model before deciding anything.
- Reuses the resident when it is suitable and authorized (no switch).
- When switching: pauses admission, verifies every active and queued request
  has drained, then uses the switcher. Never force-stops an occupied model,
  never interrupts an active chat or unrelated workload.
- Verifies readiness with a real bounded inference probe (lease + tiny
  completion) before declaring success.
- Persists enough state (runs/_state/model_handoff.json, fcntl-locked) for
  crash recovery and restoration of the original resident after completion,
  cancellation, timeout or failure.
- Prevents conflicting supervisors and duplicate switches (lock + run check).
- Never substitutes models or providers silently.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import subprocess
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from . import paths, resources, telemetry
from .paths import LOCAL_KEY_PATH, ensure_private_dir, now_iso, read_json, write_json_private

BIFROST_URL = "http://127.0.0.1:18078/v1/chat/completions"

DRAIN_TIMEOUT_S = 120.0
DRAIN_POLL_S = 5.0
SWITCH_TIMEOUT_S = 300.0
PROBE_TIMEOUT_S = 90.0
PROBE_MAX_TOKENS = 8
RESTORE_TIMEOUT_S = 300.0


class HandoffBusy(RuntimeError):
    pass


def _state_dir() -> Path:
    # Resolved at call time so test environments (and runs relocation) never
    # touch the real runs/_state by accident.
    return paths.RUNS_DIR / "_state"


def _state_file() -> Path:
    return _state_dir() / "model_handoff.json"


def _lock_file() -> Path:
    return _state_dir() / "model_handoff.lock"


def _ensure_state_dir() -> Path:
    return ensure_private_dir(_state_dir())


def read_record() -> dict | None:
    data = read_json(_state_file(), None)
    return data if isinstance(data, dict) else None


def write_record(record: dict) -> None:
    _ensure_state_dir()
    write_json_private(_state_file(), record)


def clear_record() -> None:
    try:
        _state_file().unlink()
    except OSError:
        pass


@contextmanager
def locked(timeout_s: float = 0.0):
    """Exclusive handoff lock. Non-blocking by default (raises HandoffBusy)."""
    _ensure_state_dir()
    fd = os.open(_lock_file(), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise HandoffBusy("handoff_busy") from None
                time.sleep(0.5)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def run_is_active(run_id: str) -> bool:
    """True while the owning run's status says it may still switch models."""
    if not run_id:
        return False
    meta = read_json(paths.RUNS_DIR / str(run_id) / "run.json", None)
    if not isinstance(meta, dict):
        return False
    return str(meta.get("status") or "") in ("created", "running")


def admission_busy() -> bool:
    adm = resources.admission_status()
    return not _idle(adm)


def _idle(adm):
    return (isinstance(adm,dict) and adm.get("ok",True) is True
            and all(type(adm.get(k)) is int and adm[k]==0 for k in ("active_slots","queue")))


def _residents_match(ids):
    cap=resources.local_model_capacity()
    rows=cap.get("residents") if isinstance(cap,dict) else None
    return (isinstance(rows,list) and len(rows)==len(ids)<=1 and
            all(isinstance(r,dict) and r.get("id")==i and r.get("health") is True
                and r.get("state")=="active" for i,r in zip(ids,rows)))


def _transition(ids, target, reason, timeout):
    """No generic switch: stop only the named verified idle resident, then start."""
    adm=resources.admission_status()
    if not _idle(adm) or adm.get("paused") is not False or not _residents_match(ids):
        return {"ok":False,"error":"handoff_state_changed"}
    if ids:
        if not pause_admission(reason):
            return {"ok":False,"error":"pause_failed"}
        try:
            gate=resources.admission_status()
            if (not _idle(gate) or gate.get("paused") is not True
                    or gate.get("reason")!=reason or not _residents_match(ids)):
                return {"ok":False,"error":"drain_unverified"}
            rc,_,_=resources._run([str(paths.LOCAL_MODEL_BIN),"stop",ids[0],"--idle-only","--yes"],timeout=timeout)
            if rc or not _residents_match([]):
                return {"ok":False,"error":"idle_stop_failed"}
        finally:
            gate=resources.admission_status() or {}
            if gate.get("paused") is True and gate.get("reason")==reason:
                if not resume_admission():
                    raise HandoffBusy("resume_failed")
    gate=resources.admission_status()
    if not _idle(gate) or gate.get("paused") is not False or not _residents_match([]):
        return {"ok":False,"error":"start_state_changed"}
    if target is None:
        return {"ok": True}
    rc,_,_=resources._run([str(paths.LOCAL_MODEL_BIN),"switch",target,"--free-vram","--yes"],timeout=timeout)
    if rc or not _residents_match([target]):
        return {"ok":False,"error":"start_unverified"}
    return {"ok":True}


def drain_wait(timeout_s: float = DRAIN_TIMEOUT_S) -> bool:
    """Bounded wait until admission reports no active slots and no queue."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if not admission_busy():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(DRAIN_POLL_S)


def pause_admission(reason: str) -> bool:
    rc, _, _ = resources._run(
        [str(paths.LOCAL_MODEL_BIN), "admission", "pause", "--reason", reason, "--yes"],
        timeout=30,
    )
    return rc == 0


def resume_admission() -> bool:
    rc, _, _ = resources._run(
        [str(paths.LOCAL_MODEL_BIN), "admission", "resume", "--yes"],
        timeout=30,
    )
    return rc == 0


def resume_if_pilot_owned(run_id="") -> dict:
    """Resume admission only when the pause reason shows a pilot run caused it."""
    adm = resources.admission_status()
    if not isinstance(adm, dict):
        return {"ok": False, "error": "admission_status_unavailable"}
    if not adm.get("paused"):
        return {"ok": True, "skipped": "not_paused"}
    reason = str(adm.get("reason") or "")
    if not run_id or reason not in (f"hybrid-handoff:{run_id}",f"hybrid-restore:{run_id}"):
        return {"ok": False, "error": "pause_not_pilot_owned", "reason": reason}
    ok = resume_admission()
    return {"ok": ok, "error": None if ok else "resume_failed", "reason": reason}


def release_render_engine() -> dict:
    """Stop an idle managed ComfyUI before a local text model needs VRAM."""
    tool = paths.HOME / ".local/bin/visual-ai-control"
    if not tool.is_file():
        return {"ok": True, "skipped": "no_control"}
    rc, out, _ = resources._run([str(tool), "status", "--json"], timeout=40)
    if rc != 0:
        return {"ok": False, "error": "render_status_unavailable"}
    try:
        comfy = (json.loads(out).get("engines") or {}).get("comfy") or {}
    except (ValueError, AttributeError):
        return {"ok": False, "error": "render_status_malformed"}
    if not comfy.get("running"):
        return {"ok": True, "skipped": "render_down"}
    # The managed stop itself verifies ownership, authenticated quiesce and
    # whole-process coverage. Safe refusal happens there; no pre-reject on
    # transient status metadata (busy/jobs/session observation race).
    rc, out, _ = resources._run([str(tool), "stop", "comfy", "--json"], timeout=120)
    if rc != 0:
        return {"ok": False, "error": "render_release_refused"}
    rc, out, _ = resources._run([str(tool), "status", "--json"], timeout=40)
    try:
        comfy = (json.loads(out).get("engines") or {}).get("comfy") or {} if rc == 0 else {}
    except (ValueError, AttributeError):
        comfy = {}
    if rc != 0 or comfy.get("running") or comfy.get("unknown"):
        return {"ok": False, "error": "render_release_unverified"}
    return {"ok": True, "released": "comfy"}


def probe_model(run_dir: Path, run_id: str, role: str, timeout_s: float = PROBE_TIMEOUT_S) -> dict:
    """Real bounded inference probe through admission + the Bifrost gateway."""
    roles = resources.load_roles().get("local") or {}
    cfg = roles.get(role)
    if not isinstance(cfg, dict):
        return {"ok": False, "error": "invalid_local_role"}
    model_alias = str(cfg.get("model") or "")
    registry_id = str(cfg.get("registry_id") or "")
    if not model_alias or not registry_id:
        return {"ok": False, "error": "role_model_unconfigured"}
    key_path = LOCAL_KEY_PATH
    if not key_path.is_file():
        return {"ok": False, "error": "local_key_missing"}
    try:
        key = key_path.read_text(encoding="utf-8").strip()
    except OSError:
        return {"ok": False, "error": "local_key_unreadable"}
    # Admission is exercised inline by the local-admit proxy on every /v1
    # request. An out-of-band lease here would occupy the single slot and make
    # the probe's own request queue behind it (self-deadlock; observed
    # 2026-12-20 on the resident-reuse path), so the probe never pre-leases.
    started = time.monotonic()
    outcome = "failed"
    try:
        body = json.dumps(
            {
                "model": model_alias,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": PROBE_MAX_TOKENS,
                "stream": False,
            }
        ).encode()
        req = urllib.request.Request(
            BIFROST_URL,
            data=body,
            headers={"Content-Type": "application/json", "x-bf-vk": key},
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp_obj = json.loads(resp.read().decode("utf-8"))
        choices = resp_obj.get("choices") or []
        if not choices:
            return {"ok": False, "error": "probe_empty_response"}
        outcome = "completed"
        return {
            "ok": True,
            "probe": "inference",
            "elapsed_s": round(time.monotonic() - started, 2),
            "model": model_alias,
        }
    except Exception as exc:
        return {"ok": False, "error": "model_probe_failed", "detail": type(exc).__name__}
    finally:
        pass


def _pilot_manageable(resident_ids: list[str]) -> bool:
    """Residents the pilot may switch without per-run authorization.

    Equivalent to the legacy owned-resident rule: models inside the pilot's
    approved set, or the model recorded as owned by any pilot run.
    """
    owned = resources.read_owned() or {}
    owned_id = owned.get("id") if isinstance(owned, dict) else None
    for rid in resident_ids:
        if rid not in resources.PILOT_MODEL_IDS and rid != owned_id:
            return False
    return bool(resident_ids)


def prepare(run_dir: Path, run_meta: dict, role: str, timeout_s: float = SWITCH_TIMEOUT_S) -> dict:
    """Make the role's exact model resident via managed handoff.

    Returns {ok, error?, switched, residents_before, residents_after, probe,
    duration_s, remedy?}. Never force-stops; never substitutes models.
    """
    run_id = str(run_meta.get("run_id") or "")
    roles = resources.load_roles().get("local") or {}
    cfg = roles.get(role)
    if not isinstance(cfg, dict):
        return {"ok": False, "error": "invalid_local_role"}
    required = str(cfg.get("registry_id") or "")
    if not required:
        return {"ok": False, "error": "role_registry_id_missing"}
    authorized = bool(run_meta.get("allow_model_handoff"))

    ids_before = resources.resident_ids()
    if len(ids_before)>1:
        return {"ok":False,"error":"shared_residents"}
    if required in ids_before:
        # Reuse the suitable resident, verified with a bounded real probe.
        probe = probe_model(run_dir, run_id, role)
        if not probe.get("ok"):
            telemetry.append_metric(run_dir, {"event": "model_probe_failed", "role": role, "model": required, "error": probe.get("error")})
            return {"ok": False, "error": probe.get("error") or "model_probe_failed", "residents_before": ids_before, "probe": probe}
        telemetry.append_metric(run_dir, {"event": "resource_ready", "role": role, "model_id": required, "reused": True, "probe": probe.get("probe")})
        return {
            "ok": True,
            "role": role,
            "registry_id": required,
            "route": cfg.get("route"),
            "switched": False,
            "reused": True,
            "probe": probe,
            "residents_before": ids_before,
            "residents_after": ids_before,
            "duration_s": 0.0,
        }

    if ids_before and not authorized and not _pilot_manageable(ids_before):
        # Legacy fail-closed behavior for runs without handoff authorization:
        # a foreign resident is never displaced. An empty machine is always
        # switchable (nothing to protect, no restore obligation).
        return {"ok": False, "error": "resident_occupied", "residents": ids_before,
                "remedy": "authorize managed handoff (--allow-model-handoff) for this authorized job, or load " + required + " manually"}

    started = time.monotonic()
    try:
        with locked():
            _reconcile_stale_record(run_id)
            if run_meta.get("requires_rendering"):
                released = release_render_engine()
                if not released.get("ok"):
                    return {"ok": False, "error": released.get("error") or "render_release_failed",
                            "remedy": "release the idle render engine before switching models; no force stop"}
            paused = bool(ids_before)
            if ids_before:
                if not drain_wait(DRAIN_TIMEOUT_S):
                    return {
                        "ok": False,
                        "error": "resident_busy_no_force",
                        "residents": ids_before,
                        "remedy": "wait for the active request/chat to drain; forced stop is never used for an occupied model",
                    }
            prior=read_record() or {}
            previous=prior.get("previous_resident",ids_before[0] if ids_before else None)
            write_record(dict(schema=1,run_id=run_id,role=role,previous_resident=previous,
                              switched_to=required,departing=ids_before[0] if ids_before else None,
                              started_at=now_iso(),state="transition"))
            switch = _transition(ids_before,required,f"hybrid-handoff:{run_id}",timeout_s)
            if not switch.get("ok"):
                telemetry.append_metric(
                    run_dir,
                    {"event": "model_switch_failed", "role": role, "to": required, "duration_s": round(time.monotonic() - started, 2), "error": switch.get("error")},
                )
                return {"ok": False, "error": switch.get("error") or "switch_failed", "residents_before": ids_before,
                        "remedy": "inspect `local-model status` and `local-model capacity`; the switcher reported failure"}
            ids_after = resources.resident_ids()
            if ids_after != [required]:
                return {"ok": False, "error": "resident_mismatch", "residents": ids_after, "residents_before": ids_before}
            probe = probe_model(run_dir, run_id, role)
            if not probe.get("ok"):
                telemetry.append_metric(run_dir, {"event": "model_probe_failed", "role": role, "model": required, "error": probe.get("error"), "detail": probe.get("detail")})
                return {"ok": False, "error": probe.get("error") or "model_probe_failed", "detail": probe.get("detail"), "residents_before": ids_before, "residents_after": ids_after}
            write_record({
                "schema": 1,
                "run_id": run_id,
                "role": role,
                "previous_resident": previous,
                "switched_to": required,
                "started_at": now_iso(),
                "state": "active",
                "used_free_vram": bool(switch.get("used_free_vram")),
            })
            # Keep the legacy owned-resident state in sync so
            # `cleanup-model` and older runs keep working.
            resources.write_owned({"id": required, "run_id": run_id, "loaded_at": now_iso()})
            telemetry.append_metric(
                run_dir,
                {
                    "event": "model_switch",
                    "role": role,
                    "from": previous,
                    "to": required,
                    "managed_handoff": True,
                    "duration_s": round(time.monotonic() - started, 2),
                    "probe": probe.get("probe"),
                    "admission_paused": paused,
                },
            )
            return {
                "ok": True,
                "role": role,
                "registry_id": required,
                "route": cfg.get("route"),
                "switched": True,
                "previous_resident": previous,
                "probe": probe,
                "residents_before": ids_before,
                "residents_after": ids_after,
                "duration_s": round(time.monotonic() - started, 2),
            }
    except HandoffBusy:
        return {"ok": False, "error": "handoff_busy",
                "remedy": "another run holds the model handoff lock; wait for it or stop the duplicate supervisor"}


def park_for_render(meta):
    """Keep the original restore obligation across a model-free render phase."""
    run_id = meta.get("run_id")
    if not run_id or meta.get("allow_model_handoff") is not True or not meta.get("requires_rendering"):
        return {"ok": False, "error": "render_handoff_unauthorized"}
    try:
        with locked():
            prior = read_record() or {}
            ids = resources.resident_ids()
            if len(ids) != 1:
                return {"ok": False, "error": "render_handoff_conflict"}
            if prior:
                if prior.get("run_id") != run_id:
                    return {"ok": False, "error": "render_handoff_conflict"}
                # Same-run residual record: allow only the recorded resident or
                # the original resident after an incomplete switch.
                if (prior.get("switched_to") != ids[0]
                        and prior.get("previous_resident") != ids[0]):
                    return {"ok": False, "error": "render_handoff_conflict"}
            write_record(dict(schema=1, run_id=run_id, role="render",
                              previous_resident=prior.get("previous_resident", ids[0]),
                              switched_to="render-parked", departing=ids[0],
                              started_at=now_iso(), state="transition"))
            return _transition(ids, None, f"hybrid-handoff:{run_id}", SWITCH_TIMEOUT_S)
    except HandoffBusy as exc:
        return {"ok": False, "error": str(exc)}


def _reconcile_stale_record(current_run_id: str) -> None:
    """Adopt or void a handoff record left by a dead run (crash recovery)."""
    rec = read_record()
    if not isinstance(rec, dict):
        return
    rec_run = str(rec.get("run_id") or "")
    if rec_run == current_run_id:
        return
    if run_is_active(rec_run):
        # Another live run owns the handoff; do not touch its record.
        raise HandoffBusy("handoff_busy")
    ids = resources.resident_ids()
    switched_to = str(rec.get("switched_to") or "")
    if not ids and rec.get("previous_resident"):
        raise HandoffBusy("pending_restore")
    if switched_to and switched_to in ids:
        # Adopt: keep the original restore target so the owner's resident
        # comes back even though this run continues the handoff chain.
        rec["state"] = "adopted"
        write_record(rec)
    else:
        # Someone else changed the resident; the stale obligation is void.
        rec["state"] = "void"
        rec["voided_at"] = now_iso()
        write_record(rec)
        clear_record()


def restore(record: dict | None = None, run_meta: dict | None = None, timeout_s: float = RESTORE_TIMEOUT_S) -> dict:
    """Restore the pre-handoff resident. Idle-only, best-effort, never forced."""
    rec = record if isinstance(record, dict) else read_record()
    if not isinstance(rec, dict) or not rec.get("switched_to"):
        return {"ok": True, "skipped": "no_handoff"}
    rec_run = str(rec.get("run_id") or "")
    run_meta = run_meta if isinstance(run_meta, dict) else {}
    if rec_run and run_meta.get("run_id") != rec_run and run_is_active(rec_run):
        return {"ok": False, "error": "handoff_active_run", "run_id": rec_run}
    try:
        with locked():
            if run_meta.get("requires_rendering"):
                released = release_render_engine()
                if not released.get("ok"):
                    return {"ok": False, "error": released.get("error") or "render_release_failed"}
            current = read_record()
            if current is None:
                return {"ok": True, "skipped": "obligation_cleared"}
            if current != rec:
                return {"ok": False, "error": "restore_obligation_changed"}
            rec = current
            switched_to = str(rec.get("switched_to") or "")
            previous = rec.get("previous_resident")
            ids = resources.resident_ids()
            if ids == [previous] or (not ids and not previous):
                clear_record()
                return {"ok": True, "skipped": "already_restored"}
            if ids and ids != [switched_to] and ids != [rec.get("departing")]:
                return {"ok":False,"error":"restore_resident_changed"}
            if not previous:
                # We started from an empty machine: leave the model running
                # (matches the owner's default-resident behavior) and close out.
                clear_record()
                if rec_run:
                    telemetry.append_metric(paths.RUNS_DIR / rec_run, {"event": "model_restore", "result": "left_running", "model": switched_to})
                return {"ok": True, "restored": "left_running", "model": switched_to}
            if admission_busy():
                return {"ok": False, "error": "admission_busy",
                        "remedy": "the resident serves active work; restoration retries when idle (never forced)"}
            switch = _transition(ids,str(previous),f"hybrid-restore:{rec_run}",timeout_s)
            if not switch.get("ok"):
                return {"ok": False, "error": "restore_switch_failed", "previous": previous,
                        "remedy": "keep the current resident and retry `hybrid restore-model` when idle"}
            clear_record()
            if rec_run:
                telemetry.append_metric(
                    paths.RUNS_DIR / rec_run,
                    {"event": "model_restore", "result": "restored", "from": switched_to, "to": previous},
                )
            return {"ok": True, "restored": previous, "from": switched_to}
    except HandoffBusy:
        return {"ok": False, "error": "handoff_busy"}


def recover_stale() -> list[dict]:
    """Restore obligations left by runs that are no longer active."""
    results = []
    rec = read_record()
    if isinstance(rec, dict) and rec.get("run_id") and not run_is_active(str(rec["run_id"])):
        results.append({"run_id": rec.get("run_id"), **restore(record=rec)})
    return results
