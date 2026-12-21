"""Independent deterministic watchdog for Hybrid Agent Lab runs.

Runs as a separate pilot-owned process (started by the launcher, stopped on
clean exit) so monitoring survives supervisor death. It consumes no model and
no cloud context: it only reads run files and fans out alerts through the
shared alerts module (dedup state is shared with the supervisor, so the owner
is never double-notified for the same condition).

Detected conditions:
- stale_heartbeat: the supervisor stopped writing heartbeats while the run is
  still active (supervisor death / hang).
- zero_productive_work: the run is active beyond the zero-progress window with
  zero completed tasks, regardless of resources consumed.
- budget_warn / budget_limit: budget assessment crossed a threshold.
- infra_blocker: an infrastructure blocker is open, recovering or exhausted.
- deadline_soon: the run deadline is within the proximity window.

The watchdog exits when the run reaches a terminal status, a STOP marker
appears, or the max runtime expires.
"""

from __future__ import annotations

import time
from pathlib import Path

from . import alerts, budget, breaker
from .ledger import LedgerStore

TERMINAL_STATUSES = {"completed", "stopped", "timed_out", "failed", "cancelled", "needs_approval", "verification", "partial", "blocked"}
STALE_HEARTBEAT_S = 180.0
DEADLINE_PROXIMITY_S = 600.0
DEFAULT_INTERVAL_S = 30.0
ZERO_PRODUCTIVE_CONDITION = "zero_productive_work"


def _read(run_dir: Path, name: str):
    try:
        from .paths import read_json

        return read_json(run_dir / name, None)
    except Exception:
        return None


def productive_totals(run_dir: Path, meta: dict) -> dict:
    try:
        ledger = LedgerStore(run_dir).read()
    except Exception:
        ledger = {"tasks": {}}
    tasks = list((ledger.get("tasks") or {}).values())
    return {
        "completed": sum(1 for t in tasks if t.get("state") == "completed"),
        "local_gpu_seconds": round(float(meta.get("local_gpu_seconds_used") or 0.0), 2),
        "renders": int(meta.get("renders_used") or 0),
    }


def check_once(run_dir: Path, meta: dict | None = None, now: float | None = None) -> list[dict]:
    """Evaluate all watchdog conditions once. Returns fired conditions."""
    run_dir = Path(run_dir)
    now = now if now is not None else time.time()
    meta = meta if isinstance(meta, dict) else (_read(run_dir, "run.json") or {})
    caps = meta.get("caps") or {}
    fired: list[dict] = []
    status = str(meta.get("status") or "")

    # 1. Stale heartbeat: supervisor alive writes every ~5s during segments.
    heartbeat = _read(run_dir, "heartbeat.json") or {}
    hb_epoch = heartbeat.get("epoch")
    if status in ("created", "running") and isinstance(hb_epoch, (int, float)):
        age = now - float(hb_epoch)
        if age > STALE_HEARTBEAT_S:
            fired.append({"condition": "stale_heartbeat", "message": f"No supervisor heartbeat for {int(age)}s while status is {status}. The supervisor may have died; the run is unmonitored until it resumes.", "fingerprint": f"stale_heartbeat:{meta.get('run_id')}", "severity": "critical"})

    # 2. Zero productive work beyond the window.
    zero_window = float(meta.get("zero_progress_alert_s") or caps.get("zero_progress_alert_s") or 900)
    if zero_window > 0 and status in ("created", "running"):
        started = budget._parse_iso(meta.get("started_at")) or budget._parse_iso(meta.get("created_at"))
        if started is not None and (now - float(started)) >= zero_window:
            totals = productive_totals(run_dir, meta)
            if totals["completed"] == 0:
                fired.append({
                    "condition": ZERO_PRODUCTIVE_CONDITION,
                    "message": f"Run active {int(now - float(started))}s with zero completed tasks. Owner review recommended.",
                    "fingerprint": f"zero_productive:{meta.get('run_id')}",
                    "severity": "critical",
                })

    if status == "running" and meta.get("requires_rendering"):
        start = budget._parse_iso(meta.get("started_at"))
        period = int((now-start)//900) if start else 0
        if period > 0:
            totals = productive_totals(run_dir, meta)
            fired.append(dict(condition="production_progress", severity="info",
                fingerprint=f"production_progress:{period}",
                message=f"{period*15} min: {totals['completed']} tasks completed, "
                        f"{totals['renders']} renders recorded, {totals['local_gpu_seconds']} local GPU seconds. "
                        f"Open blockers: {len(list(breaker.list_open(meta)))}."))

    # 3/4. Budget warn/limit.
    try:
        b = budget.assess(run_dir, meta, None, write_pause=False)
    except Exception:
        b = {}
    for reason in b.get("limit_reasons") or []:
        fired.append({"condition": "budget_limit", "message": f"Budget limit reached: {reason}.", "fingerprint": f"budget_limit:{reason}", "severity": "critical"})
    for reason in b.get("warn_reasons") or []:
        fired.append({"condition": "budget_warn", "message": f"Budget warning (70%): {reason}.", "fingerprint": f"budget_warn:{reason}", "severity": "warning"})

    # 5. Open infrastructure blockers.
    for fp, blk in breaker.list_open(meta):
        state = blk.get("state")
        if state == "exhausted":
            fired.append({"condition": "infra_blocker", "message": f"Infrastructure blocker unrecoverable: {fp}. Owner decision required.", "fingerprint": fp, "severity": "critical"})
        elif state in ("open", "recovering"):
            fired.append({"condition": "infra_blocker", "message": f"Infrastructure blocker {state}: {fp}. Bounded recovery is running; planning paused.", "fingerprint": fp, "severity": "warning"})

    # 6. Deadline proximity.
    deadline = budget.deadline_from_meta(meta)
    if deadline is not None and status in ("created", "running"):
        remaining = float(deadline) - now
        if 0 < remaining <= DEADLINE_PROXIMITY_S:
            fired.append({"condition": "deadline_soon", "message": f"Run deadline in {int(remaining)}s.", "fingerprint": f"deadline_soon:{meta.get('run_id')}", "severity": "warning"})
    return fired


def run_watchdog(run_dir: Path, interval_s: float = DEFAULT_INTERVAL_S, max_runtime_s: float | None = None, one_shot: bool = False) -> dict:
    """Watchdog main loop. Exits on terminal status, STOP marker or max runtime."""
    run_dir = Path(run_dir)
    started = time.time()
    iterations = 0
    while True:
        iterations += 1
        meta = _read(run_dir, "run.json") or {}
        status = str(meta.get("status") or "")
        if status in TERMINAL_STATUSES:
            return {"exited": "terminal_status", "status": status, "iterations": iterations}
        if budget.has_marker(run_dir, "STOP"):
            return {"exited": "stop_marker", "iterations": iterations}
        if max_runtime_s is not None and (time.time() - started) >= float(max_runtime_s):
            return {"exited": "max_runtime", "iterations": iterations}
        try:
            for item in check_once(run_dir, meta):
                alerts.send_alert(
                    run_dir,
                    meta,
                    item["condition"],
                    item["message"],
                    fingerprint=item.get("fingerprint"),
                    severity=item.get("severity", "warning"),
                    **({"cooldown_s": 901} if item["condition"] == "production_progress" else {}),
                )
        except Exception:
            pass  # monitoring must never crash the run; alerts are best-effort
        if one_shot:
            return {"exited": "one_shot", "iterations": iterations}
        time.sleep(max(1.0, float(interval_s)))
