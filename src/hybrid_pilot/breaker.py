"""Global infrastructure circuit breakers for Hybrid Agent Lab runs.

Infrastructure failures (wrong resident model, admission contention, gateway
or engine unavailability, missing render access) are shared problems: retrying
them independently per task burns cloud attempts and hides the real blocker.
This module fingerprints such failures, deduplicates them globally, drives
bounded recovery and pauses cloud planning while deterministic recovery runs.

Pure logic + thin persistence: the registry lives in run.json under
`infra_blockers`; the controller owns all locking and side effects.
"""

from __future__ import annotations

from .paths import now_iso

# Occurrences of one fingerprint before a global blocker opens.
DEDUP_THRESHOLD = 2
# Bounded recovery cycles per fingerprint before it is called unrecoverable.
MAX_RECOVERY_CYCLES = 2
# Backoff between recovery cycles (seconds).
BACKOFF_SCHEDULE_S = (30.0, 120.0)

OPEN_STATES = ("open", "recovering")
BLOCKING_STATES = ("open", "recovering", "exhausted")

# Failure classes that describe infrastructure (not worker quality) problems.
INFRA_FAILURE_CLASSES = frozenset({
    "local_unavailable",
    "infra_resource",
    "rendering_unavailable",
    "monitoring_unavailable",
})


def fingerprint(failure_class: str, stage: str, detail: str | None = None, role: str | None = None) -> str:
    """Stable fingerprint: class:stage[:detail[:role]]."""
    parts = [str(failure_class), str(stage)]
    if detail:
        parts.append(str(detail).replace(":", "_")[:80])
    if role:
        parts.append(str(role))
    return ":".join(parts)


def ensure_registry(meta: dict) -> dict:
    reg = meta.get("infra_blockers")
    if not isinstance(reg, dict):
        reg = {}
        meta["infra_blockers"] = reg
    return reg


def get(meta: dict, fp: str) -> dict | None:
    return ensure_registry(meta).get(fp)


def list_open(meta: dict) -> list[tuple[str, dict]]:
    return [(fp, b) for fp, b in ensure_registry(meta).items() if isinstance(b, dict) and b.get("state") in BLOCKING_STATES]


def record_occurrence(
    meta: dict,
    fp: str,
    role: str | None = None,
    detail: str | None = None,
    task_id: str | None = None,
    remedy: str | None = None,
) -> dict:
    """Record one infrastructure failure occurrence; open a blocker at threshold.

    Returns the blocker dict. Re-occurrence after a successful recovery marks
    the blocker exhausted (flapping is not recoverable by repeating).
    """
    reg = ensure_registry(meta)
    blocker = reg.get(fp)
    if not isinstance(blocker, dict):
        blocker = {
            "fingerprint": fp,
            "count": 0,
            "state": "none",
            "role": role,
            "detail": detail,
            "remedy": remedy,
            "tasks": [],
            "recovery_cycles": 0,
            "first_ts": now_iso(),
            "last_ts": now_iso(),
        }
        reg[fp] = blocker
    blocker["count"] = int(blocker.get("count") or 0) + 1
    blocker["last_ts"] = now_iso()
    if role and not blocker.get("role"):
        blocker["role"] = role
    if detail and not blocker.get("detail"):
        blocker["detail"] = detail
    if remedy:
        blocker["remedy"] = remedy
    if task_id and task_id not in (blocker.get("tasks") or []):
        blocker.setdefault("tasks", []).append(task_id)
    state = blocker.get("state")
    if blocker["count"] >= DEDUP_THRESHOLD:
        if state == "recovered":
            # Flapping: recovered once, broken again → stop retrying.
            blocker["state"] = "exhausted"
            blocker["terminal_reason"] = f"flapping:{fp}"
        elif state in ("none", "open"):
            blocker["state"] = "open"
    return blocker


def dispatch_blocked(meta: dict, role: str | None, failure_class: str) -> dict | None:
    """Return the blocking entry if dispatch for this role/class must not run."""
    prefix = f"{failure_class}:"
    for fp, blocker in ensure_registry(meta).items():
        if not isinstance(blocker, dict):
            continue
        if blocker.get("state") not in BLOCKING_STATES:
            continue
        if blocker.get("role") and role and blocker.get("role") != role:
            continue
        if fp.startswith(prefix) or failure_class == "local_unavailable":
            # local_unavailable covers resource/admission/probe stages; keep
            # dispatch stopped for the whole class while any entry blocks.
            return blocker
    return None


def mark_recovering(meta: dict, fp: str) -> None:
    blocker = ensure_registry(meta).get(fp)
    if isinstance(blocker, dict) and blocker.get("state") in ("open", "none"):
        blocker["state"] = "recovering"
        blocker["recovery_started_ts"] = now_iso()


def recovery_due(meta: dict, fp: str) -> bool:
    """True when another bounded recovery cycle may run for this fingerprint."""
    blocker = ensure_registry(meta).get(fp)
    if not isinstance(blocker, dict):
        return False
    cycles = int(blocker.get("recovery_cycles") or 0)
    return cycles < MAX_RECOVERY_CYCLES and blocker.get("state") in ("open", "recovering")


def mark_recovery_attempt(meta: dict, fp: str, ok: bool, error: str | None = None) -> dict:
    """Record one recovery cycle outcome. Returns the updated blocker."""
    blocker = ensure_registry(meta).get(fp)
    if not isinstance(blocker, dict):
        return {}
    blocker["recovery_cycles"] = int(blocker.get("recovery_cycles") or 0) + 1
    blocker["last_recovery_ts"] = now_iso()
    if ok:
        blocker["state"] = "recovered"
        blocker["recovered_ts"] = now_iso()
        blocker.pop("terminal_reason", None)
    else:
        blocker["last_recovery_error"] = error
        if not recovery_due(meta, fp):
            blocker["state"] = "exhausted"
            blocker["terminal_reason"] = f"recovery_exhausted:{fp}"
        else:
            blocker["state"] = "open"
    return blocker


def mark_recovered(meta: dict, fp: str) -> None:
    blocker = ensure_registry(meta).get(fp)
    if isinstance(blocker, dict):
        blocker["state"] = "recovered"
        blocker["recovered_ts"] = now_iso()


def set_planning_pause(meta: dict, paused: bool, reason: str | None = None) -> None:
    meta["planning_paused"] = bool(paused)
    meta["planning_pause_reason"] = reason if paused else None
    meta["planning_pause_ts"] = now_iso()


def planning_paused(meta: dict) -> bool:
    return bool(meta.get("planning_paused")) and bool(list_open(meta))


def refresh_planning_pause(meta: dict) -> bool:
    """Recompute planning pause from blocker states. Returns the new value."""
    blocked = [fp for fp, b in list_open(meta)]
    paused = bool(blocked)
    set_planning_pause(meta, paused, reason=",".join(blocked[:3]) if paused else None)
    return paused


def critical_blockers(meta: dict) -> list[tuple[str, dict]]:
    """Exhausted (unrecoverable) blockers needing an immediate owner alert."""
    return [(fp, b) for fp, b in ensure_registry(meta).items() if isinstance(b, dict) and b.get("state") == "exhausted"]


def backoff_s(cycles: int) -> float:
    if cycles <= 0:
        return 0.0
    idx = min(cycles - 1, len(BACKOFF_SCHEDULE_S) - 1)
    return BACKOFF_SCHEDULE_S[idx]
