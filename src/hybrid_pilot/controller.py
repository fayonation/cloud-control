from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from . import budget, opencode_runtime, paths, report, resources, telemetry
from .ledger import (
    LedgerStore,
    add_event,
    new_ledger,
    record_artifact,
    sanitized_checkpoint,
    sanitize_task_for_cloud,
    seed_tasks,
    sha256_text,
)
from .paths import (
    CONFIG_DIR,
    LOCAL_KEY_PATH,
    OPENCODE_BIN,
    PILOT_ROOT,
    RUNS_DIR,
    ensure_private_dir,
    now_iso,
    read_json,
    resolve_run_dir,
    write_json_private,
    write_text_private,
)


def load_roles() -> dict:
    return read_json(CONFIG_DIR / "roles.json", {})


@contextmanager
def _run_lock(run_dir: Path):
    path = run_dir / "run.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def update_run(run_dir: Path, mutator) -> dict:
    with _run_lock(run_dir):
        meta = read_json(run_dir / "run.json")
        if not isinstance(meta, dict):
            raise ValueError("run.json missing")
        mutator(meta)
        meta["updated_at"] = now_iso()
        write_json_private(run_dir / "run.json", meta)
        return meta


def load_run(run_dir: Path | str) -> dict:
    rd = resolve_run_dir(str(run_dir)) if not Path(run_dir).is_dir() else Path(run_dir)
    meta = read_json(rd / "run.json")
    if not isinstance(meta, dict):
        raise FileNotFoundError("run.json missing")
    return meta


def _orchestrator_cfg(orchestrator: str) -> dict:
    roles = load_roles().get("cloud") or {}
    if orchestrator not in ("mimo", "hy4"):
        raise ValueError("orchestrator must be mimo or hy4")
    if orchestrator == "hy4" and "hy4" not in roles:
        raise ValueError("hy4 role missing")
    cfg = roles[orchestrator]
    return {
        "name": orchestrator,
        "agent": cfg["agent"],
        "provider": cfg["provider"],
        "route": cfg["route"],
        "role": cfg.get("role"),
    }


def create_run(
    target: Path | str,
    prompt: str,
    orchestrator: str = "mimo",
    caps: dict | None = None,
    task_specs: list[dict] | None = None,
    run_id: str | None = None,
    host_access: bool = False,
) -> tuple[Path, dict]:
    target_path = Path(target).expanduser().resolve()
    if not target_path.is_dir():
        raise FileNotFoundError(f"target workspace not found: {target_path}")
    if target_path == Path("/"):
        raise ValueError("refusing to use filesystem root as target")
    orch = _orchestrator_cfg(orchestrator)
    if caps is None:
        caps = budget.load_profile("setup_smoke")
    caps = dict(caps)
    rid = run_id or paths.new_run_id()
    run_dir = paths.RUNS_DIR / rid
    ensure_private_dir(run_dir)
    ensure_private_dir(run_dir / "budget")
    ensure_private_dir(run_dir / "control")
    ensure_private_dir(run_dir / "control" / "budget")
    ensure_private_dir(run_dir / "tasks")
    ensure_private_dir(run_dir / "logs")
    ts = now_iso()
    meta = {
        "schema": 1,
        "run_id": rid,
        "created_at": ts,
        "started_at": None,
        "finished_at": None,
        "updated_at": ts,
        "status": "created",
        "target_path": str(target_path),
        "prompt": prompt,
        "orchestrator": orch,
        "caps": caps,
        "host_access": bool(host_access),
        "local_gpu_seconds_used": 0.0,
        "renders_used": 0,
        "model_switches": 0,
        "warnings": [],
        "usage": {"cloud": {}, "local": {}, "other": {}},
        "cloud_proc": None,
        "resume_count": 0,
    }
    ledger = new_ledger(rid)
    if task_specs:
        seed_tasks(ledger, task_specs, target_path)
    store = LedgerStore(run_dir)
    write_json_private(store.path, ledger)
    write_json_private(run_dir / "run.json", meta)
    budget.write_cloud_cap(run_dir, int(caps.get("cloud_attempts", 0)))
    # Ensure the plugin's counter exists with private permissions.
    write_text_private(run_dir / "budget" / "cloud_attempts.jsonl", "", 0o600)
    write_text_private(run_dir / "control" / "budget" / "cloud_attempts.jsonl", "", 0o600)
    budget.snapshot_rate_template(run_dir, meta)
    telemetry.append_metric(
        run_dir,
        {
            "event": "run_created",
            "run_id": rid,
            "status": "created",
            "orchestrator": orch.get("route"),
            "caps": caps,
        },
    )
    return run_dir, meta


def _cloud_env(run_dir: Path, run_id: str, target: Path) -> dict:
    base_path = f"{paths.HOME}/.opencode/bin:{paths.HOME}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    return {
        "HOME": str(paths.HOME),
        "PATH": base_path,
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": str(run_dir / "xdg"),
        "XDG_DATA_HOME": str(paths.OPENCODE_DATA_HOME),
        "XDG_STATE_HOME": str(run_dir / "xdg-state"),
        "XDG_CACHE_HOME": str(run_dir / "xdg-cache"),
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000"),
        "HYBRID_RUN_ID": run_id,
        "HYBRID_RUN_DIR": str(run_dir),
        "HYBRID_TARGET": str(target),
        "HYBRID_PILOT_ROOT": str(PILOT_ROOT),
        "HYBRID_SESSION_ROLE": "cloud",
    }


def launch_cloud(run_dir: Path, prompt: str, orchestrator: str | None = None) -> dict:
    meta = read_json(run_dir / "run.json")
    if not isinstance(meta, dict):
        raise ValueError("run.json missing")
    if orchestrator and orchestrator != meta["orchestrator"]["name"]:
        orch = _orchestrator_cfg(orchestrator)
        meta = update_run(run_dir, lambda m: m.__setitem__("orchestrator", orch))
    rid = meta["run_id"]
    target = Path(meta["target_path"])
    cloud_cwd = paths.SCRATCH_ROOT / "hybrid-cloud-cwd"
    ensure_private_dir(cloud_cwd)
    ensure_private_dir(run_dir / "xdg")
    ensure_private_dir(run_dir / "xdg-state")
    ensure_private_dir(run_dir / "xdg-cache")
    opencode_runtime.build_xdg_config(
        run_dir / "xdg",
        run_dir,
        rid,
        target,
        session_role="cloud",
        orchestrator=meta["orchestrator"]["name"],
        sandbox=False,
    )
    logs_dir = ensure_private_dir(run_dir / "logs")
    n = int(meta.get("resume_count") or 0) + 1
    raw_path = logs_dir / f"cloud-{n}.raw.jsonl"
    err_path = logs_dir / f"cloud-{n}.stderr"
    env = _cloud_env(run_dir, rid, target)
    cmd = [
        str(OPENCODE_BIN),
        "--standalone",
        "run",
        "--agent",
        meta["orchestrator"]["agent"],
        "--format",
        "json",
        "--archived",
        "--title",
        f"hybrid-{rid}",
        prompt,
    ]
    out_fd = os.open(raw_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    err_fd = os.open(err_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(out_fd, "wb") as out_fh, os.fdopen(err_fd, "wb") as err_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cloud_cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            start_new_session=True,
            close_fds=True,
        )
    attempt_before = budget.cloud_attempts(run_dir)

    def mutate(m):
        ts = now_iso()
        if not m.get("started_at"):
            m["started_at"] = ts
        m["status"] = "running"
        m["cloud_proc"] = {
            "pid": proc.pid,
            "started_at": ts,
            "log": raw_path.name,
            "stderr": err_path.name,
            "run_number": n,
            "attempts_before": attempt_before,
        }
        # Remember the log sequence number so a resume never overwrites an
        # earlier cloud transcript (cloud-1, cloud-2, ...).
        m["resume_count"] = max(int(m.get("resume_count") or 0), n)

    update_run(run_dir, mutate)
    telemetry.append_metric(
        run_dir,
        {
            "event": "cloud_run_start",
            "run_number": n,
            "role": "orchestrator",
            "model": meta["orchestrator"]["route"],
            "agent": meta["orchestrator"]["agent"],
        },
    )
    return {"pid": proc.pid, "raw_path": raw_path, "err_path": err_path, "attempt_before": attempt_before}


def wait_cloud(run_dir: Path, timeout: float | None = None) -> dict:
    meta = read_json(run_dir / "run.json")
    if not isinstance(meta, dict):
        raise ValueError("run.json missing")
    cp = meta.get("cloud_proc") or {}
    pid = cp.get("pid")
    if not isinstance(pid, int):
        return {"ok": False, "error": "no_cloud_process"}
    started = time.monotonic()
    proc = None
    # Recover process handle if wait_cloud called in same process is not possible;
    # caller passes wait inline via wait_cloud_child for live proc, else poll PID.
    deadline = None
    caps = meta.get("caps") or {}
    wall = caps.get("wall_seconds")
    if timeout is not None:
        deadline = started + float(timeout)
    elif isinstance(wall, (int, float)):
        # remaining wall from run start
        try:
            from datetime import datetime
            st = datetime.fromisoformat(str(meta.get("started_at")).replace("Z", "+00:00")).timestamp()
            remaining = float(wall) - (time.time() - st)
        except Exception:
            remaining = float(wall)
        deadline = started + max(0.1, remaining)
    stopped_by_marker = False
    timed_out = False
    exit_code = None
    while True:
        if budget.has_marker(run_dir, "STOP"):
            stopped_by_marker = True
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError:
                pass
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
        if not alive:
            break
        if deadline and time.monotonic() >= deadline:
            timed_out = True
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError:
                pass
            time.sleep(0.5)
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
            break
        time.sleep(0.5)
    # reap if child of current process (Popen object stored separately by caller)
    return {"pid": pid, "timed_out": timed_out, "stopped_by_marker": stopped_by_marker}


def finish_cloud(run_dir: Path, wait_result: dict | None = None, exit_code: int | None = None) -> dict:
    meta = read_json(run_dir / "run.json")
    cp = meta.get("cloud_proc") or {}
    raw_path = run_dir / "logs" / str(cp.get("log") or "")
    err_path = run_dir / "logs" / str(cp.get("stderr") or "")
    raw_text = raw_path.read_text(encoding="utf-8", errors="replace") if raw_path.is_file() else ""
    parsed = opencode_runtime.parse_opencode_output(raw_text)
    attempts_now = budget.cloud_attempts(run_dir)
    attempts_before = int(cp.get("attempts_before") or 0)
    requests = max(0, attempts_now - attempts_before)
    duration = 0.0
    if isinstance(cp.get("started_at"), str):
        try:
            from datetime import datetime
            duration = max(0.0, time.time() - datetime.fromisoformat(cp["started_at"].replace("Z", "+00:00")).timestamp())
        except Exception:
            duration = 0.0
    wait_result = wait_result or {}
    ledger = LedgerStore(run_dir).read()
    tasks = list((ledger.get("tasks") or {}).values())
    states = [t.get("state") for t in tasks]
    if budget.has_marker(run_dir, "STOP") or wait_result.get("stopped_by_marker"):
        status = "stopped"
    elif wait_result.get("timed_out"):
        status = "needs_approval"
    elif budget.has_marker(run_dir, "PAUSE"):
        status = "needs_approval"
    elif tasks and all(s == "completed" for s in states):
        status = "completed"
    elif any(s == "needs_approval" for s in states):
        status = "needs_approval"
    elif any(s == "blocked" for s in states):
        status = "blocked"
    elif any(s == "completed" for s in states):
        status = "partial"
    elif any(s == "review" for s in states):
        status = "needs_approval"
    else:
        status = "failed"

    if status in ("stopped", "needs_approval") and (wait_result.get("timed_out") or wait_result.get("stopped_by_marker") or budget.has_marker(run_dir, "STOP")):
        store = LedgerStore(run_dir)
        with store.locked() as ledger:
            for t in (ledger.get("tasks") or {}).values():
                if t.get("state") == "running":
                    t["state"] = "queued"
                    t["blocker"] = "interrupted"
                    t["updated_at"] = now_iso()
                    add_event(ledger, "task_interrupted", task_id=t["id"], requeued=True)
    ledger = LedgerStore(run_dir).read()
    tasks = list((ledger.get("tasks") or {}).values())
    states = [t.get("state") for t in tasks]
    usage_record = {
        "logical_tasks": sum(1 for t in tasks if t.get("state") == "completed"),
        "requests": requests,
        "retry_attempts": 0,
        "input_tokens": parsed["usage"]["input_tokens"],
        "cached_input_tokens": parsed["usage"]["cached_input_tokens"],
        "output_tokens": parsed["usage"]["output_tokens"],
        "reasoning_tokens": parsed["usage"]["reasoning_tokens"],
        "total_tokens": parsed["usage"]["total_tokens"],
        "cost_usd": parsed["usage"]["cost_usd"],
        "usage_status": parsed["usage"]["usage_status"],
        "duration_s": round(duration, 2),
        "session_ids": parsed["session_ids"][:5],
    }
    telemetry.append_metric(
        run_dir,
        {
            "event": "cloud_run_end",
            "role": "orchestrator",
            "model": meta["orchestrator"]["route"],
            "requests": requests,
            "logical_tasks": 1,
            "duration_s": round(duration, 2),
            "usage": parsed["usage"],
            "status": status,
        },
    )

    def mutate(m):
        existing = ((m.get("usage") or {}).get("cloud") or {}).get("orchestrator") or {}
        merged = telemetry.merge_usage(existing, usage_record)
        usage = m.setdefault("usage", {"cloud": {}, "local": {}, "other": {}})
        usage.setdefault("cloud", {})["orchestrator"] = merged
        m["status"] = status
        m["finished_at"] = now_iso()
        if not m.get("started_at"):
            m["started_at"] = m.get("created_at")

    final_meta = update_run(run_dir, mutate)
    budget_result = budget.assess(run_dir, final_meta, ledger, write_pause=False)
    summary = telemetry.build_summary(run_dir, final_meta, ledger, budget_result)
    if raw_text:
        # Keep raw log local and private; record only its hash in metrics.
        telemetry.append_metric(
            run_dir,
            {"event": "cloud_log_saved", "sha256": hashlib.sha256(raw_text.encode()).hexdigest(), "bytes": len(raw_text)},
        )
    return {"status": status, "summary": summary}


def _kill_recorded_worker(run_dir: Path) -> None:
    try:
        wpid = int((run_dir / "control" / "worker_pid").read_text().strip())
    except (OSError, ValueError):
        return
    for fn in (os.killpg, os.kill):
        try:
            fn(wpid, signal.SIGTERM)
            return
        except OSError:
            continue


def wait_launched(run_dir: Path, info: dict) -> dict:
    meta = read_json(run_dir / "run.json")
    pid = info["pid"]
    caps = meta.get("caps") or {}
    wall = caps.get("wall_seconds")
    started_at = meta.get("started_at")
    try:
        from datetime import datetime
        st = datetime.fromisoformat(str(started_at).replace("Z", "+00:00")).timestamp()
        remaining = max(0.1, float(wall) - (time.time() - st)) if isinstance(wall, (int, float)) else None
    except Exception:
        remaining = float(wall) if isinstance(wall, (int, float)) else None
    deadline = time.monotonic() + remaining if remaining is not None else None
    stopped = False
    timed_out = False
    exit_code = None
    while True:
        if budget.has_marker(run_dir, "STOP"):
            stopped = True
        # waitpid WNOHANG
        try:
            wpid, wstatus = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            wpid, wstatus = pid, 0
            try:
                os.kill(pid, 0)
                time.sleep(0.2)
                continue
            except OSError:
                break
        if wpid == pid:
            if os.WIFEXITED(wstatus):
                exit_code = os.WEXITSTATUS(wstatus)
            elif os.WIFSIGNALED(wstatus):
                exit_code = -os.WTERMSIG(wstatus)
            break
        if stopped or (deadline is not None and time.monotonic() >= deadline):
            if deadline is not None and not stopped and time.monotonic() >= deadline:
                timed_out = True
            _kill_recorded_worker(run_dir)
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError:
                pass
            # give it a short grace then kill
            t0 = time.monotonic()
            while time.monotonic() - t0 < 3:
                try:
                    wpid2, wstatus2 = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    wpid2 = pid
                    break
                if wpid2 == pid:
                    if os.WIFEXITED(wstatus2):
                        exit_code = os.WEXITSTATUS(wstatus2)
                    elif os.WIFSIGNALED(wstatus2):
                        exit_code = -os.WTERMSIG(wstatus2)
                    break
                time.sleep(0.2)
            else:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    os.waitpid(pid, 0)
                except OSError:
                    pass
            break
        time.sleep(0.3)
    return finish_cloud(run_dir, {"stopped_by_marker": stopped, "timed_out": timed_out}, exit_code)


def launch_cloud_and_wait(run_dir: Path, prompt: str, orchestrator: str | None = None) -> dict:
    info = launch_cloud(run_dir, prompt, orchestrator=orchestrator)
    return wait_launched(run_dir, info)


def _gate(run_dir: Path, check_budget: bool = True) -> dict | None:
    if budget.has_marker(run_dir, "STOP"):
        return {"ok": False, "error": "run_stopped"}
    if budget.has_marker(run_dir, "PAUSE"):
        return {"ok": False, "error": "run_paused"}
    if check_budget:
        meta = read_json(run_dir / "run.json") or {}
        ledger = LedgerStore(run_dir).read()
        b = budget.assess(run_dir, meta, ledger, write_pause=False)
        if b["limit_reached"]:
            budget.make_markers(run_dir, "PAUSE")
            telemetry.append_metric(run_dir, {"event": "budget_limit", "reasons": b["limit_reasons"]})
            def mutate(m):
                warnings = m.setdefault("warnings", [])
                entry = f"budget_limit:{','.join(b['limit_reasons'])}"
                if entry not in warnings:
                    warnings.append(entry)
                m["status"] = "needs_approval"
            update_run(run_dir, mutate)
            return {"ok": False, "error": "budget_limit", "limit_reasons": b["limit_reasons"]}
        if b["warn_reached"]:
            for reason in b["warn_reasons"]:
                entry = f"budget_warning_70:{reason}"
                def mutate(m, entry=entry, reason=reason):
                    warnings = m.setdefault("warnings", [])
                    if entry not in warnings:
                        warnings.append(entry)
                        telemetry.append_metric(m.get("_run_dir", run_dir), {"event": "budget_warning", "reason": reason})
                # telemetry append outside run lock to reduce nesting
                meta = read_json(run_dir / "run.json") or {}
                if entry not in (meta.get("warnings") or []):
                    update_run(run_dir, mutate)
    return None


def _record_failure(ledger: dict, task: dict, failure_class: str, stage: str) -> str:
    counts = task.setdefault("failure_counts", {})
    counts[failure_class] = int(counts.get(failure_class) or 0) + 1
    task["retry_count"] = int(task.get("retry_count") or 0) + 1
    task["last_failure_class"] = failure_class
    task["blocker"] = failure_class
    if counts[failure_class] >= 2:
        task["state"] = "needs_approval"
        task["decision_required"] = f"worker retry limit reached for {failure_class}; owner decision required"
    else:
        task["state"] = "failed"
    task["updated_at"] = now_iso()
    add_event(
        ledger,
        "task_failure",
        task_id=task["id"],
        failure_class=failure_class,
        stage=stage,
        retry_count_same_class=counts[failure_class],
        state=task["state"],
    )
    return task["state"]


def _worker_prompt(run_id: str, task: dict, host_access: bool = False) -> str:
    host_note = (
        " Host-access mode is approved for this run: the Docker control socket and Tailscale "
        "control socket are available and the workspace is mounted at its real host path. "
        "You may use docker/compose and tailscale commands for this task; keep new files in "
        "the workspace, never touch unrelated host data, and do not publish anything publicly."
        if host_access
        else ""
    )
    return (
        f"Hybrid Agent Lab task {task['id']} (run {run_id}).\n\n"
        f"For your final JSON report, task_id MUST be exactly {json.dumps(task['id'])} — nothing else.\n\n"
        f"Goal: {task['goal']}\n\n"
        f"Acceptance criteria: {task['acceptance']}\n\n"
        "Work only in the current workspace using relative paths. Keep the change small. "
        "Do not access outside the workspace, the web, cloud services, or subagents." + host_note + " "
        "Be concise: do not repeat setup or verification loops; stop as soon as the acceptance criteria are met. "
        "When finished, return ONLY the single JSON report object specified in your agent instructions, "
        "starting with { and with no markdown fences or prose before/after it. "
        "No absolute paths, no secrets. Use status \"review\" for a completed attempt; controller will run the acceptance check."
    )


def _sandbox_args(
    task_dir: Path,
    xdg_root: Path,
    target: Path,
    run_id: str,
    role: str,
    agent: str,
    task_id: str,
    control_dir: Path,
    host_access: bool = False,
) -> tuple[list[str], dict]:
    data_dir = ensure_private_dir(task_dir / "worker-data")
    state_dir = ensure_private_dir(task_dir / "worker-state")
    cache_dir = ensure_private_dir(task_dir / "worker-cache")
    key_path = LOCAL_KEY_PATH
    if key_path.is_file() and os.access(key_path, os.R_OK):
        key_bind = ["--dir", "/run", "--dir", "/run/hybrid", "--ro-bind", str(key_path), "/run/hybrid/local.key"]
    else:
        key_bind = []
    env = {
        "HOME": "/tmp/home",
        "PATH": f"{paths.HOME}/.opencode/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "TMPDIR": "/tmp",
        "XDG_RUNTIME_DIR": "/tmp",
        "XDG_CONFIG_HOME": "/config",
        "XDG_DATA_HOME": "/data",
        "XDG_STATE_HOME": "/state",
        "XDG_CACHE_HOME": "/cache",
        "HYBRID_RUN_ID": run_id,
        "HYBRID_RUN_DIR": "/control",
        "HYBRID_PILOT_ROOT": "/pilot",
        "HYBRID_SESSION_ROLE": role,
    }
    host_mounts: list[str] = []
    if host_access:
        # Host-level approved mode: mount the target at its real host path so
        # Docker Compose bind paths resolve on the host daemon, and expose only
        # the Docker and Tailscale control sockets.
        parts = target.parts
        built = "/"
        for part in parts[1:-1]:
            built = str(Path(built) / part)
            host_mounts += ["--dir", built]
        host_mounts += ["--bind", str(target), str(target)]
        docker_sock = Path("/var/run/docker.sock")
        if docker_sock.exists():
            host_mounts += ["--dir", "/var", "--dir", "/var/run", "--bind", str(docker_sock), str(docker_sock)]
        for ts_dir in (Path("/var/run/tailscale"), Path("/run/tailscale")):
            if ts_dir.exists():
                host_mounts += ["--dir", str(ts_dir.parent), "--bind", str(ts_dir), str(ts_dir)]
        chdir_path = str(target)
    else:
        host_mounts += ["--bind", str(target), "/workspace"]
        chdir_path = "/workspace"
    home = paths.HOME
    home_dirs: list[str] = []
    for part_path in [home.parent, home, home / ".opencode"]:
        if str(part_path) not in ("/", "/tmp"):
            home_dirs += ["--dir", str(part_path)]
    cmd = [
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/lib64", "/lib64",
        "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/etc", "/etc",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--dir", "/tmp/home",
        *home_dirs,
        "--ro-bind", str(home / ".opencode" / "bin"), str(home / ".opencode" / "bin"),
        *key_bind,
        "--ro-bind", str(xdg_root), "/config",
        "--ro-bind", str(control_dir), "/control",
        "--bind", str(data_dir), "/data",
        "--bind", str(state_dir), "/state",
        "--bind", str(cache_dir), "/cache",
        *host_mounts,
        "--chdir", chdir_path,
        "--clearenv",
    ]
    for k, v in env.items():
        cmd += ["--setenv", k, v]
    cmd += [
        str(paths.OPENCODE_BIN),
        "--standalone",
        "run",
        "--agent",
        agent,
        "--format",
        "json",
        "--archived",
        "--title",
        f"hybrid-worker-{run_id}-{task_id}",
    ]
    return cmd, env


def run_worker(run_dir: Path, run_meta: dict, task: dict) -> dict:
    role_cfg = (load_roles().get("local") or {}).get(task["role"]) or {}
    agent = role_cfg.get("agent") or task["role"]
    rid = run_meta["run_id"]
    target = Path(run_meta["target_path"])
    attempt = int(task.get("attempts") or 1)
    task_dir = ensure_private_dir(run_dir / "tasks" / task["id"])
    xdg_root = task_dir / f"worker-xdg-{attempt}"
    host_access = bool(run_meta.get("host_access"))
    session_role = "reviewer" if task["role"] == "deepseek-reviewer" else "worker"
    opencode_runtime.build_xdg_config(
        xdg_root,
        run_dir,
        rid,
        target,
        session_role=session_role,
        orchestrator=run_meta["orchestrator"]["name"],
        sandbox=not host_access,
    )
    prompt = _worker_prompt(rid, task, bool(run_meta.get("host_access")))
    bwrap_ok = Path("/usr/bin/bwrap").is_file()
    started = time.monotonic()
    raw_out = b""
    raw_err = b""
    timed_out = False
    exit_code = None
    sandbox = "host-approved" if host_access else ("bwrap" if bwrap_ok else "none")
    # Host-level approved mode needs the host Docker group/Tailscale socket;
    # bubblewrap's user namespace unmaps the docker group, so this mode runs
    # the local worker directly as user fay with isolated XDG data/config and
    # no cloud credentials. Ordinary project work remains bwrap-sandboxed.
    if bwrap_ok and not host_access:
        cmd, env = _sandbox_args(
            task_dir,
            xdg_root,
            target,
            rid,
            session_role,
            agent,
            task["id"],
            run_dir / "control",
            host_access=bool(run_meta.get("host_access")),
        )
        cmd += [prompt]
        p = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
        )
    else:
        cfg_dir = xdg_root / "opencode"
        data_dir = ensure_private_dir(task_dir / "worker-data")
        state_dir = ensure_private_dir(task_dir / "worker-state")
        cache_dir = ensure_private_dir(task_dir / "worker-cache")
        worker_home = ensure_private_dir(task_dir / "worker-home")
        env = {
            "HOME": str(worker_home) if host_access else str(paths.HOME),
            "PATH": f"{paths.HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin:{paths.HOME}/.opencode/bin",
            "LANG": "C.UTF-8",
            "TMPDIR": str(paths.SCRATCH_ROOT),
            "XDG_CONFIG_HOME": str(xdg_root),
            "XDG_DATA_HOME": str(data_dir),
            "XDG_STATE_HOME": str(state_dir),
            "XDG_CACHE_HOME": str(cache_dir),
            "HYBRID_RUN_ID": rid,
            "HYBRID_RUN_DIR": str(run_dir),
            "HYBRID_PILOT_ROOT": str(PILOT_ROOT),
            "HYBRID_SESSION_ROLE": session_role,
            "HYBRID_HOST_ACCESS": "1" if host_access else "0",
        }
        cmd = [
            str(OPENCODE_BIN), "--standalone", "run", "--agent", agent,
            "--format", "json", "--archived", "--title", f"hybrid-worker-{rid}-{task['id']}",
            prompt,
        ]
        if host_access:
            import shlex
            cmd = ["/usr/bin/sg", "docker", "-c", shlex.join(cmd)]
        p = subprocess.Popen(
            cmd,
            cwd=str(target),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
        )
    write_text_private(run_dir / "control" / "worker_pid", str(p.pid) + "\n", 0o600)
    default_timeout = 1200 if host_access else 300
    timeout = float(task.get("timeout_s") or default_timeout)
    try:
        raw_out, raw_err = p.communicate(timeout=timeout)
        exit_code = p.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            raw_out, raw_err = p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                raw_out, raw_err = p.communicate(timeout=5)
            except Exception:
                pass
        exit_code = p.returncode
    finally:
        try:
            (run_dir / "control" / "worker_pid").unlink()
        except OSError:
            pass
    duration = round(time.monotonic() - started, 2)
    stdout_text = (raw_out or b"").decode("utf-8", errors="replace")
    stderr_text = (raw_err or b"").decode("utf-8", errors="replace")
    raw_log = task_dir / f"attempt-{attempt}-worker.raw.jsonl"
    err_log = task_dir / f"attempt-{attempt}-worker.stderr"
    write_text_private(raw_log, stdout_text, 0o600)
    write_text_private(err_log, stderr_text[:20000], 0o600)
    parsed = opencode_runtime.parse_opencode_output(stdout_text)
    if not parsed.get("text") and parsed.get("session_ids"):
        data_home = task_dir / "worker-data"
        parsed["text"] = opencode_runtime.read_opencode_db_text(data_home, parsed["session_ids"])
    return {
        "ok": (not timed_out) and exit_code == 0 and bool(parsed["text"]),
        "timed_out": timed_out,
        "exit_code": exit_code,
        "sandbox": sandbox,
        "duration_s": duration,
        "text": parsed["text"],
        "usage": parsed["usage"],
        "session_ids": parsed["session_ids"],
        "raw_log": str(raw_log.relative_to(run_dir)),
    }


def delegate_task(run_dir: Path, task_id: str) -> dict:
    gate = _gate(run_dir)
    if gate:
        return gate
    meta = read_json(run_dir / "run.json")
    if not isinstance(meta, dict):
        return {"ok": False, "error": "run_missing"}
    store = LedgerStore(run_dir)
    with store.locked() as ledger:
        task = (ledger.get("tasks") or {}).get(task_id)
        if not isinstance(task, dict):
            return {"ok": False, "error": "unknown_task"}
        state = task.get("state")
        if state == "completed":
            return {"ok": False, "error": "already_completed"}
        if state == "running":
            return {"ok": False, "error": "task_running"}
        if state in ("needs_approval", "cancelled"):
            return {"ok": False, "error": "approval_required" if state == "needs_approval" else "cancelled"}
        if state == "review":
            return {"ok": False, "error": "task_in_review", "report_ref": task.get("report_ref")}
        if state == "blocked":
            return {"ok": False, "error": "task_blocked", "blocker": task.get("blocker")}
        deps = task.get("dependencies") or []
        unfinished = [d for d in deps if (ledger["tasks"].get(d) or {}).get("state") != "completed"]
        if unfinished:
            return {"ok": False, "error": "dependency_blocked", "pending": len(unfinished)}
        last_class = task.get("last_failure_class")
        if last_class and int((task.get("failure_counts") or {}).get(last_class, 0)) >= 2:
            task["state"] = "needs_approval"
            add_event(ledger, "retry_limit", task_id=task_id, failure_class=last_class)
            return {"ok": False, "error": "escalation_required", "failure_class": last_class}
        if int(task.get("attempts") or 0) >= 4:
            task["state"] = "needs_approval"
            return {"ok": False, "error": "too_many_attempts"}
        task["attempts"] = int(task.get("attempts") or 0) + 1
        task["state"] = "running"
        task["updated_at"] = now_iso()
        task["blocker"] = None
        add_event(ledger, "task_started", task_id=task_id, attempt=task["attempts"], role=task["role"])
        task_snapshot = dict(task)
    telemetry.append_metric(
        run_dir,
        {
            "event": "worker_start",
            "task_id": task_id,
            "role": task_snapshot["role"],
            "attempt": task_snapshot.get("attempts"),
            "model": ((load_roles().get("local") or {}).get(task_snapshot["role"]) or {}).get("route"),
        },
    )
    res = resources.ensure_role_ready(run_dir, meta["run_id"], task_snapshot["role"])
    if not res.get("ok"):
        with store.locked() as ledger:
            task = ledger["tasks"][task_id]
            st = _record_failure(ledger, task, "local_unavailable", "resource")
        telemetry.append_metric(
            run_dir,
            {"event": "worker_end", "task_id": task_id, "role": task_snapshot["role"], "outcome": "local_unavailable", "error": res.get("error")},
        )
        return {"ok": False, "error": "local_unavailable", "reason": res.get("error"), "state": st}
    request_id = f"{meta['run_id']}-{task_id}-{task_snapshot['attempts']}"
    lease = resources.acquire_lease(request_id, res["registry_id"], deadline_s=300)
    decision = lease.get("decision") if isinstance(lease, dict) else None
    admitted = decision == "admitted" or (isinstance(lease, dict) and bool(lease.get("admitted"))) or (
        isinstance(lease, dict) and decision is None and resources.lease_id_from(lease) is not None
    )
    if not admitted:
        if decision == "queued":
            with store.locked() as ledger:
                task = ledger["tasks"][task_id]
                task["state"] = "queued"
                add_event(ledger, "admission_queued", task_id=task_id)
            return {"ok": False, "error": "admission_queued", "retry_after_ms": lease.get("retry_after_ms") if isinstance(lease, dict) else None}
        with store.locked() as ledger:
            task = ledger["tasks"][task_id]
            st = _record_failure(ledger, task, "local_unavailable", "admission")
        return {"ok": False, "error": "admission_rejected", "state": st}
    lease_id = resources.lease_id_from(lease) if isinstance(lease, dict) else None
    # The gateway auto-admits each actual model stream. Holding a separate
    # decode lease across the worker subprocess would deadlock slow models
    # whose admission slot limit is one. Use the explicit lease as the bounded
    # pre-spawn gate and release it immediately before starting the worker.
    if lease_id:
        resources.release_lease(lease_id, request_id, "completed")
        telemetry.append_metric(
            run_dir,
            {"event": "admission_gate", "task_id": task_id, "role": task_snapshot["role"], "decision": "admitted", "lease_released_before_worker": True},
        )
        lease_id = None
    outcome = "failed"
    parsed_res = None
    try:
        parsed_res = run_worker(run_dir, meta, task_snapshot)
        outcome = "completed" if parsed_res.get("ok") else "failed"
    except Exception:
        parsed_res = {"ok": False, "timed_out": False, "exit_code": None, "sandbox": "error", "duration_s": 0.0, "text": "", "usage": {}, "session_ids": []}
    finally:
        if lease_id:
            resources.release_lease(lease_id, request_id, outcome)

    duration = float(parsed_res.get("duration_s") or 0.0)
    usage = parsed_res.get("usage") or {}

    def mutate_usage(m):
        m["local_gpu_seconds_used"] = round(float(m.get("local_gpu_seconds_used") or 0.0) + duration, 2)
        usage_root = m.setdefault("usage", {"cloud": {}, "local": {}, "other": {}})
        local_usage = usage_root.setdefault("local", {})
        role = task_snapshot["role"]
        prev = local_usage.get(role) or {}
        incoming = {
            "input_tokens": usage.get("input_tokens", 0),
            "cached_input_tokens": usage.get("cached_input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
            "reasoning_tokens": usage.get("reasoning_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
            "requests": 1,
            "duration_s": duration,
            "usage_status": usage.get("usage_status", "unavailable"),
        }
        if usage.get("cost_usd") is not None:
            incoming["cost_usd"] = usage.get("cost_usd")
        local_usage[role] = telemetry.merge_usage(prev, incoming)

    update_run(run_dir, mutate_usage)
    telemetry.append_metric(
        run_dir,
        {
            "event": "worker_end",
            "task_id": task_id,
            "role": task_snapshot["role"],
            "attempt": task_snapshot.get("attempts"),
            "sandbox": parsed_res.get("sandbox"),
            "duration_s": duration,
            "exit_code": parsed_res.get("exit_code"),
            "timed_out": parsed_res.get("timed_out"),
            "requests": 1,
            "usage": usage,
            "session_count": len(parsed_res.get("session_ids") or []),
        },
    )
    if not parsed_res.get("ok"):
        failure_class = "worker_timeout" if parsed_res.get("timed_out") else "worker_failed"
        with store.locked() as ledger:
            task = ledger["tasks"][task_id]
            st = _record_failure(ledger, task, failure_class, "worker")
        return {"ok": False, "error": failure_class, "state": st}

    validation = report.validate_report(parsed_res.get("text", ""), task_snapshot, store.read(), Path(meta["target_path"]))
    if not validation.get("ok"):
        errors = validation.get("errors") or ["report_invalid"]
        first = errors[0]
        if first == "report_oversize":
            failure_class = "report_oversize"
        elif first.startswith("forbidden_") or "secret_like" in first or "absolute" in first:
            failure_class = "forbidden_report"
        else:
            failure_class = "report_invalid"
        with store.locked() as ledger:
            task = ledger["tasks"][task_id]
            st = _record_failure(ledger, task, failure_class, "report_validation")
            add_event(ledger, "report_rejected", task_id=task_id, codes=errors[:4])
        telemetry.append_metric(
            run_dir,
            {
                "event": "report_rejected",
                "task_id": task_id,
                "codes": errors[:4],
                "failure_class": failure_class,
                "raw_chars": len(parsed_res.get("text", "")),
            },
        )
        return {"ok": False, "error": "report_rejected", "reason": first, "state": st}

    clean_report = validation["report"]
    with store.locked() as ledger:
        task = ledger["tasks"][task_id]
        task_dir = ensure_private_dir(run_dir / "tasks" / task_id)
        report_path = task_dir / "report.json"
        write_json_private(report_path, clean_report)
        rel = str(report_path.relative_to(run_dir))
        ref = record_artifact(ledger, run_dir, rel, "report", {"task_id": task_id})
        task["report_ref"] = ref
        if clean_report["status"] == "blocked":
            task["state"] = "blocked"
            task["blocker"] = (clean_report["blockers"] or [clean_report["decision_required"] or "blocked"])[0]
        elif clean_report["status"] == "failed":
            task["state"] = "failed"
            task["blocker"] = (clean_report["blockers"] or [clean_report["decision_required"] or "failed"])[0]
        else:
            task["state"] = "review"
            task["blocker"] = None
        task["decision_required"] = clean_report.get("decision_required")
        task["last_check_pass"] = False
        task["updated_at"] = now_iso()
        add_event(ledger, "report_validated", task_id=task_id, report_ref=ref, state=task["state"])
        state = task["state"]
    report_json_text = json.dumps(clean_report, separators=(",", ":"))
    telemetry.append_metric(
        run_dir,
        {
            "event": "report_validated",
            "task_id": task_id,
            "report_ref": ref,
            "state": state,
            "report_chars": len(report_json_text),
            "approx_tokens": round(len(report_json_text) / 4),
        },
    )
    return {
        "ok": True,
        "task_id": task_id,
        "state": state,
        "report_ref": ref,
        "report": clean_report,
    }


def _validate_cloud_command(cmd: str) -> str | None:
    if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > 500 or "\x00" in cmd or "\n" in cmd or "\r" in cmd:
        return "invalid_command"
    bad = report._forbidden_code(cmd)
    if bad:
        if bad == "absolute_private_path":
            return "forbidden_absolute_path"
        if bad == "secret_like_content":
            return "forbidden_secret"
        return "forbidden_command"
    import re as _re
    if _re.search(r"(?i)\b(?:sudo|su|mkfs|wipefs|shred|dd)\b", cmd):
        return "dangerous_command"
    if _re.search(r"\brm\s+-[A-Za-z]*r[A-Za-z]*\s+/(?:\s|$)", cmd):
        return "dangerous_command"
    if _re.search(r"\b(?:git\s+push|git\s+reset\s+--hard)\b", cmd):
        return "dangerous_command"
    if _re.search(r"(?<![\w:])/(?:home|root|etc|var|mnt|opt|proc|sys|run)(?:/|\b)", cmd):
        return "forbidden_absolute_path"
    if ".." in cmd:
        return "forbidden_parent_path"
    return None


def add_task_from_cloud(run_dir: Path, args: dict) -> dict:
    gate = _gate(run_dir)
    if gate:
        return gate
    if not isinstance(args, dict):
        return {"ok": False, "error": "invalid_arguments"}
    goal = args.get("goal")
    acceptance = args.get("acceptance")
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 1200:
        return {"ok": False, "error": "invalid_goal"}
    if not isinstance(acceptance, str) or not acceptance.strip() or len(acceptance) > 1200:
        return {"ok": False, "error": "invalid_acceptance"}
    for name, value in (("goal", goal), ("acceptance", acceptance)):
        bad = report._forbidden_code(value.strip())
        if bad:
            return {"ok": False, "error": f"forbidden_{name}:{bad}"}
    role = args.get("role", "qwen4-worker")
    if role not in ("qwen4-worker", "deepseek-reviewer"):
        return {"ok": False, "error": "invalid_role"}
    kind = args.get("kind") or ("review" if role == "deepseek-reviewer" else "work")
    if role == "deepseek-reviewer" and kind != "review":
        return {"ok": False, "error": "review_role_requires_review_kind"}
    if role == "qwen4-worker" and kind != "work":
        return {"ok": False, "error": "worker_role_requires_work_kind"}
    commands = args.get("commands", [])
    if commands is None:
        commands = []
    if not isinstance(commands, list) or len(commands) > 5:
        return {"ok": False, "error": "invalid_commands"}
    clean_commands: list[str] = []
    for cmd in commands:
        bad = _validate_cloud_command(cmd)
        if bad:
            return {"ok": False, "error": bad}
        clean_commands.append(cmd.strip())
    goal_accept_text = (goal + "\n" + acceptance).lower()
    path_re = re.compile(
        r"(?<![\w./~-])((?:\.{0,2}/)?(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|sh|md|txt|json|ya?ml|toml|png|jpe?g|webp|mp4|wav|zip|env|cfg|ini|js|ts|tsx|jsx|html|css|csv))\b"
    )
    for cmd in clean_commands:
        for match in path_re.finditer(cmd):
            token = match.group(1)
            normalized = token[2:] if token.startswith("./") else token
            if normalized.lower() not in goal_accept_text:
                return {"ok": False, "error": "acceptance_command_path_not_in_goal", "path": normalized}
    dependencies = args.get("dependencies", [])
    if dependencies is None:
        dependencies = []
    if not isinstance(dependencies, list) or len(dependencies) > 5 or any(not isinstance(d, str) for d in dependencies):
        return {"ok": False, "error": "invalid_dependencies"}
    store = LedgerStore(run_dir)
    with store.locked() as ledger:
        tasks = ledger.setdefault("tasks", {})
        if len(tasks) >= 8:
            return {"ok": False, "error": "too_many_tasks"}
        missing_dep = [d for d in dependencies if d not in tasks]
        if missing_dep:
            return {"ok": False, "error": "unknown_dependency"}
        n = 1
        while f"T-{n:03d}" in tasks:
            n += 1
        task_id = f"T-{n:03d}"
        ts = now_iso()
        tasks[task_id] = {
            "id": task_id,
            "goal": goal.strip(),
            "acceptance": acceptance.strip(),
            "commands": clean_commands,
            "kind": kind,
            "role": role,
            "owner": role,
            "state": "queued",
            "dependencies": list(dependencies),
            "attempts": 0,
            "retry_count": 0,
            "failure_counts": {},
            "last_failure_class": None,
            "created_at": ts,
            "updated_at": ts,
            "report_ref": None,
            "evidence_refs": [],
            "decisions": [],
            "report_exception": False,
            "last_check_pass": False,
            "blocker": None,
            "decision_required": None,
        }
        add_event(ledger, "task_created", task_id=task_id, role=role, state="queued", source="cloud_planned")
        out = sanitize_task_for_cloud(tasks[task_id])
    telemetry.append_metric(run_dir, {"event": "task_added", "task_id": task_id, "role": role, "kind": kind, "command_count": len(clean_commands)})
    return {"ok": True, **out}


def _acceptance_bwrap_cmd(target: Path, cmd: str, host_access: bool = False) -> list[str]:
    host_mounts: list[str] = []
    if host_access:
        built = "/"
        for part in target.parts[1:-1]:
            built = str(Path(built) / part)
            host_mounts += ["--dir", built]
        host_mounts += ["--bind", str(target), str(target)]
        docker_sock = Path("/var/run/docker.sock")
        if docker_sock.exists():
            host_mounts += ["--dir", "/var", "--dir", "/var/run", "--bind", str(docker_sock), str(docker_sock)]
        for ts_dir in (Path("/var/run/tailscale"), Path("/run/tailscale")):
            if ts_dir.exists():
                host_mounts += ["--dir", str(ts_dir.parent), "--bind", str(ts_dir), str(ts_dir)]
        chdir_path = str(target)
    else:
        host_mounts += ["--bind", str(target), "/workspace"]
        chdir_path = "/workspace"
    return [
        "/usr/bin/bwrap",
        "--die-with-parent",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind", "/lib", "/lib",
        "--ro-bind", "/lib64", "/lib64",
        "--ro-bind", "/bin", "/bin",
        "--ro-bind", "/etc", "/etc",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        *host_mounts,
        "--chdir", chdir_path,
        "--clearenv",
        "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--setenv", "TMPDIR", "/tmp",
        "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
        "--", "/bin/bash", "-c", cmd,
    ]


def _run_acceptance_commands(target: Path, commands: list[str], host_access: bool = False) -> list[dict]:
    results = []
    use_bwrap = Path("/usr/bin/bwrap").is_file()
    env = {
        "PATH": f"{paths.HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(paths.SCRATCH_ROOT),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for cmd in commands[:5]:
        try:
            if use_bwrap and not host_access:
                cp = subprocess.run(
                    _acceptance_bwrap_cmd(target, cmd, host_access=host_access),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            elif host_access:
                cp = subprocess.run(
                    ["/usr/bin/sg", "docker", "-c", cmd],
                    cwd=str(target),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            else:
                cp = subprocess.run(
                    ["/bin/bash", "-c", cmd],
                    cwd=str(target),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            results.append({
                "command_sha256": sha256_text(cmd),
                "exit_code": cp.returncode,
                "stdout_tail": (cp.stdout or "")[-2000:],
                "stderr_tail": (cp.stderr or "")[-2000:],
                "sandbox": "bwrap" if use_bwrap else "none",
            })
        except subprocess.TimeoutExpired:
            results.append({"command_sha256": sha256_text(cmd), "exit_code": 124, "stdout_tail": "", "stderr_tail": "timeout", "sandbox": "bwrap" if use_bwrap else "none"})
        except OSError as exc:
            results.append({"command_sha256": sha256_text(cmd), "exit_code": 127, "stdout_tail": "", "stderr_tail": str(exc)[:200], "sandbox": "bwrap" if use_bwrap else "none"})
    return results


def check_task(run_dir: Path, task_id: str) -> dict:
    gate = _gate(run_dir)
    if gate:
        return gate
    meta = read_json(run_dir / "run.json")
    target = Path(meta["target_path"])
    store = LedgerStore(run_dir)
    with store.locked() as ledger:
        task = (ledger.get("tasks") or {}).get(task_id)
        if not isinstance(task, dict):
            return {"ok": False, "error": "unknown_task"}
        if task.get("state") != "review":
            return {"ok": False, "error": "task_not_in_review", "state": task.get("state")}
        if not task.get("report_ref"):
            return {"ok": False, "error": "missing_report"}
        if task.get("last_check_pass"):
            refs = list(task.get("evidence_refs") or [])
            for ref in reversed(refs):
                art = (ledger.get("artifacts") or {}).get(ref)
                if isinstance(art, dict) and art.get("result") == "pass":
                    return {"ok": True, "task_id": task_id, "check": "pass", "evidence_ref": ref, "state": task["state"], "cached": True}
        kind = task.get("kind")
        task_snapshot = dict(task)
        commands = list(task.get("commands") or [])
    if kind == "review":
        evidence = {
            "kind": "review_validation",
            "task_id": task_id,
            "report_ref": task_snapshot["report_ref"],
            "pass": True,
            "checked_at": now_iso(),
        }
        cmd_results = []
        passed = True
    else:
        if not commands:
            return {"ok": False, "error": "not_verified", "reason": "no_acceptance_commands"}
        cmd_results = _run_acceptance_commands(target, commands, host_access=bool(meta.get("host_access")))
        passed = all(r.get("exit_code") == 0 for r in cmd_results)
        evidence = {
            "kind": "acceptance_check",
            "task_id": task_id,
            "pass": passed,
            "checks": cmd_results,
            "checked_at": now_iso(),
        }
    with store.locked() as ledger:
        task = ledger["tasks"][task_id]
        ev_dir = ensure_private_dir(run_dir / "tasks" / task_id / "evidence")
        # allocate ref before writing file path by temporary name
        from .ledger import next_ref
        ref = next_ref(ledger, "E")
        ev_path = ev_dir / f"{ref}.json"
        write_json_private(ev_path, evidence)
        rel = str(ev_path.relative_to(run_dir))
        recorded = record_artifact(ledger, run_dir, rel, "evidence", {"task_id": task_id, "result": "pass" if passed else "fail"})
        # record_artifact returns same ref if prefix E and none existing; trust it matches
        ref = recorded
        task.setdefault("evidence_refs", []).append(ref)
        task["updated_at"] = now_iso()
        if passed:
            task["last_check_pass"] = True
            task["blocker"] = None
            add_event(ledger, "check_pass", task_id=task_id, evidence_ref=ref)
            state = task["state"]
        else:
            task["last_check_pass"] = False
            state = _record_failure(ledger, task, "acceptance_failed", "acceptance_check")
            add_event(ledger, "check_fail", task_id=task_id, evidence_ref=ref)
    telemetry.append_metric(
        run_dir,
        {"event": "check_result", "task_id": task_id, "check": "pass" if passed else "fail", "evidence_ref": ref, "state": state},
    )
    return {"ok": True, "task_id": task_id, "check": "pass" if passed else "fail", "evidence_ref": ref, "state": state}


def close_task(run_dir: Path, task_id: str) -> dict:
    gate = _gate(run_dir)
    if gate:
        return gate
    store = LedgerStore(run_dir)
    with store.locked() as ledger:
        task = (ledger.get("tasks") or {}).get(task_id)
        if not isinstance(task, dict):
            return {"ok": False, "error": "unknown_task"}
        if task.get("state") == "completed":
            return {"ok": False, "error": "already_completed"}
        if task.get("state") != "review":
            return {"ok": False, "error": "task_not_in_review", "state": task.get("state")}
        if not task.get("report_ref"):
            return {"ok": False, "error": "missing_report"}
        if not task.get("last_check_pass"):
            return {"ok": False, "error": "check_not_passed"}
        pass_evidence = None
        for ref in reversed(task.get("evidence_refs") or []):
            art = (ledger.get("artifacts") or {}).get(ref)
            if isinstance(art, dict) and art.get("kind") == "evidence" and art.get("result") == "pass":
                pass_evidence = ref
                break
        if not pass_evidence:
            return {"ok": False, "error": "missing_pass_evidence"}
        task["state"] = "completed"
        task["blocker"] = None
        task["updated_at"] = now_iso()
        add_event(ledger, "task_completed", task_id=task_id, report_ref=task["report_ref"], evidence_ref=pass_evidence)
        result = {
            "ok": True,
            "task_id": task_id,
            "state": "completed",
            "report_ref": task["report_ref"],
            "evidence_refs": list(task.get("evidence_refs") or []),
        }
    telemetry.append_metric(run_dir, {"event": "task_completed", "task_id": task_id, "evidence_ref": pass_evidence})
    return result


def status_for_cloud(run_dir: Path) -> dict:
    meta = read_json(run_dir / "run.json") or {}
    ledger = LedgerStore(run_dir).read()
    b = budget.assess(run_dir, meta, ledger, write_pause=False)
    tasks_out = []
    for task in (ledger.get("tasks") or {}).values():
        item = sanitize_task_for_cloud(task)
        ref = task.get("report_ref")
        if ref:
            art = (ledger.get("artifacts") or {}).get(ref)
            if isinstance(art, dict) and art.get("path"):
                stored = read_json(run_dir / str(art["path"]))
                if isinstance(stored, dict):
                    item["report"] = stored
        tasks_out.append(item)
    return {
        "ok": True,
        "run_id": meta.get("run_id"),
        "status": meta.get("status"),
        "orchestrator": (meta.get("orchestrator") or {}).get("role"),
        "budget": {
            "cloud_attempts_used": b["checks"]["cloud_attempts"]["used"],
            "cloud_attempts_cap": b["checks"]["cloud_attempts"]["cap"],
            "wall_seconds_used": b["checks"]["wall_seconds"]["used"],
            "wall_seconds_cap": b["checks"]["wall_seconds"]["cap"],
            "local_gpu_seconds_used": b["checks"]["local_gpu_seconds"]["used"],
            "local_gpu_seconds_cap": b["checks"]["local_gpu_seconds"]["cap"],
            "usd_used_estimate": b["checks"]["cloud_usd"]["used"],
            "usd_cap": b["checks"]["cloud_usd"]["cap"],
            "warnings": b["warn_reasons"],
            "limit_reached": b["limit_reached"],
        },
        "tasks": tasks_out,
        "limitations": ["Only validated bounded task summaries are visible to the cloud orchestrator."],
    }


def status_human(run_dir: Path) -> str:
    meta = read_json(run_dir / "run.json") or {}
    ledger = LedgerStore(run_dir).read()
    b = budget.assess(run_dir, meta, ledger, write_pause=False)
    lines = [
        f"Run: {meta.get('run_id')} [{meta.get('status')}]",
        f"Orchestrator: {(meta.get('orchestrator') or {}).get('route')}",
        f"Target: {meta.get('target_path')}",
        f"Wall: {b['checks']['wall_seconds']['used']}s / {b['checks']['wall_seconds']['cap']}s",
        f"Cloud attempts: {b['checks']['cloud_attempts']['used']} / {b['checks']['cloud_attempts']['cap']}",
        f"Local GPU: {b['checks']['local_gpu_seconds']['used']}s / {b['checks']['local_gpu_seconds']['cap']}s",
        f"Warnings: {', '.join(b['warn_reasons']) or 'none'}",
    ]
    for task in (ledger.get("tasks") or {}).values():
        lines.append(
            f"- {task['id']} [{task['state']}] role={task['role']} attempts={task.get('attempts',0)} report={task.get('report_ref')} evidence={','.join(task.get('evidence_refs') or []) or '-'}"
        )
    return "\n".join(lines)


def approve_task(run_dir: Path, task_id: str, note: str = "") -> dict:
    """Record an explicit owner/operator decision and requeue a needs_approval task."""
    if not isinstance(note, str) or len(note) > 500:
        return {"ok": False, "error": "invalid_note"}
    store = LedgerStore(run_dir)
    with store.locked() as ledger:
        task = (ledger.get("tasks") or {}).get(task_id)
        if not isinstance(task, dict):
            return {"ok": False, "error": "unknown_task"}
        if task.get("state") not in ("needs_approval", "failed", "blocked"):
            return {"ok": False, "error": "task_not_waiting_for_approval", "state": task.get("state")}
        resuming_review = bool(
            task.get("report_ref")
            and task.get("last_failure_class") == "acceptance_failed"
        )
        task.setdefault("decisions", []).append(
            {"ts": now_iso(), "decision": "approved_retry", "note": note or "owner/operator approved continuation"}
        )
        task["state"] = "review" if resuming_review else "queued"
        task["blocker"] = None
        task["decision_required"] = None
        task["failure_counts"] = {}
        task["last_failure_class"] = None
        task["updated_at"] = now_iso()
        add_event(ledger, "owner_decision_approved", task_id=task_id, note_present=bool(note), state=task["state"])
        out = sanitize_task_for_cloud(task)
    # Clear PAUSE left by a budget/approval gate; STOP remains if the run was explicitly stopped.
    if not budget.has_marker(run_dir, "STOP"):
        budget.clear_markers(run_dir, "PAUSE")
    telemetry.append_metric(run_dir, {"event": "owner_decision", "task_id": task_id, "decision": "approved_retry"})
    return {"ok": True, "task_id": task_id, "state": "queued", "task": out}


def stop_run(run_dir: Path) -> dict:
    budget.make_markers(run_dir, "STOP")
    meta = read_json(run_dir / "run.json") or {}
    killed = []
    cp = meta.get("cloud_proc") or {}
    pid = cp.get("pid")
    if isinstance(pid, int):
        try:
            os.killpg(pid, signal.SIGTERM)
            killed.append(pid)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
                killed.append(pid)
            except OSError:
                pass
    try:
        wpid = int((run_dir / "control" / "worker_pid").read_text().strip())
        try:
            os.killpg(wpid, signal.SIGTERM)
            killed.append(wpid)
        except OSError:
            try:
                os.kill(wpid, signal.SIGTERM)
                killed.append(wpid)
            except OSError:
                pass
    except (OSError, ValueError):
        pass
    def mutate(m):
        m["status"] = "stopped"
        m["finished_at"] = now_iso()
    update_run(run_dir, mutate)
    telemetry.append_metric(run_dir, {"event": "run_stop", "signaled": killed})
    return {"ok": True, "run_id": meta.get("run_id"), "stop_marker": True, "signaled": killed}


def resume_run(run_dir: Path, user_prompt: str | None = None, orchestrator: str | None = None) -> tuple[dict, str]:
    meta = read_json(run_dir / "run.json") or {}
    if meta.get("status") == "running":
        raise RuntimeError("run already running")
    budget.clear_markers(run_dir, "STOP")
    budget.clear_markers(run_dir, "PAUSE")
    with LedgerStore(run_dir).locked() as ledger:
        for t in (ledger.get("tasks") or {}).values():
            if t.get("state") == "running":
                t["state"] = "queued"
                t["blocker"] = "interrupted"
                t["updated_at"] = now_iso()
                add_event(ledger, "task_requeued_resume", task_id=t["id"])
    try:
        (run_dir / "control" / "worker_pid").unlink()
    except OSError:
        pass
    ledger = LedgerStore(run_dir).read()
    checkpoint = sanitized_checkpoint(ledger)
    with _run_lock(run_dir):
        meta = read_json(run_dir / "run.json")
        meta["status"] = "created"
        meta["finished_at"] = None
        write_json_private(run_dir / "run.json", meta)
    prompt = (
        "Resume this Hybrid Agent Lab run from the local checkpoint below. "
        "Call status first. Continue only queued or review tasks. Do not replay completed tasks. "
        "Checkpoint JSON: " + json.dumps(checkpoint, separators=(",", ":")) + "\n"
    )
    if user_prompt:
        prompt += "Additional user instruction: " + user_prompt
    info = launch_cloud(run_dir, prompt, orchestrator=orchestrator)
    return info, prompt


def finalize_existing_run(run_dir: Path) -> dict:
    meta = read_json(run_dir / "run.json") or {}
    ledger = LedgerStore(run_dir).read()
    b = budget.assess(run_dir, meta, ledger, write_pause=False)
    return telemetry.build_summary(run_dir, meta, ledger, b)
