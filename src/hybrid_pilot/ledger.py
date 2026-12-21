from __future__ import annotations

import fcntl
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path

from .paths import ensure_private_dir, now_iso, read_json, write_json_private

TASK_STATES = {
    "queued",
    "running",
    "review",
    "completed",
    "blocked",
    "failed",
    "cancelled",
    "needs_approval",
}
FAILURE_RETRY_CLASSES = {
    "report_invalid",
    "report_oversize",
    "worker_timeout",
    "worker_failed",
    "local_unavailable",
    "acceptance_failed",
    "forbidden_report",
}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def new_ledger(run_id: str) -> dict:
    ts = now_iso()
    return {
        "schema": 1,
        "run_id": run_id,
        "created_at": ts,
        "updated_at": ts,
        "tasks": {},
        "artifacts": {},
        "events": [],
    }


def add_event(ledger: dict, event_type: str, **fields) -> None:
    event = {"ts": now_iso(), "type": event_type}
    event.update(fields)
    ledger.setdefault("events", []).append(event)
    if len(ledger["events"]) > 300:
        ledger["events"] = ledger["events"][-300:]
    ledger["updated_at"] = now_iso()


def next_ref(ledger: dict, prefix: str) -> str:
    n = 1
    while f"{prefix}-{n:03d}" in ledger.get("artifacts", {}):
        n += 1
    return f"{prefix}-{n:03d}"


class LedgerStore:
    def __init__(self, run_dir: Path):
        self.run_dir = Path(run_dir)
        self.path = self.run_dir / "ledger.json"
        self.lock_path = self.run_dir / "ledger.lock"

    @contextmanager
    def locked(self):
        ensure_private_dir(self.run_dir)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            ledger = read_json(self.path)
            if not isinstance(ledger, dict) or "tasks" not in ledger:
                raise ValueError("ledger missing or corrupt")
            yield ledger
            write_json_private(self.path, ledger)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def read(self) -> dict:
        ledger = read_json(self.path)
        if not isinstance(ledger, dict) or "tasks" not in ledger:
            raise ValueError("ledger missing or corrupt")
        return ledger


def seed_tasks(ledger: dict, specs: list[dict], allowed_target: Path) -> None:
    if not isinstance(specs, list):
        raise ValueError("task spec must be a JSON list")
    for raw in specs:
        if not isinstance(raw, dict):
            raise ValueError("task entry must be an object")
        task_id = str(raw.get("id") or "").strip()
        if not task_id or task_id in ledger["tasks"]:
            raise ValueError(f"invalid or duplicate task id: {task_id!r}")
        if not all(c.isalnum() or c in "-_" for c in task_id) or len(task_id) > 32:
            raise ValueError("task id must be 1-32 chars of letters/digits/-/_")
        role = raw.get("role", "qwen4-worker")
        if role not in {"qwen4-worker", "deepseek-reviewer", "nemochonk-reviewer"}:
            raise ValueError("task role must be qwen4-worker, deepseek-reviewer or nemochonk-reviewer")
        goal = raw.get("goal")
        acceptance = raw.get("acceptance")
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 2000:
            raise ValueError("task goal must be a non-empty string <= 2000 chars")
        if not isinstance(acceptance, str) or not acceptance.strip() or len(acceptance) > 2000:
            raise ValueError("task acceptance must be a non-empty string <= 2000 chars")
        commands = raw.get("commands", [])
        if not isinstance(commands, list) or any(not isinstance(c, str) or len(c) > 1000 for c in commands):
            raise ValueError("task commands must be a list of strings")
        kind = raw.get("kind", "work")
        if kind not in {"work", "review"}:
            raise ValueError("task kind must be work or review")
        if kind == "review" and role != "deepseek-reviewer":
            raise ValueError("review tasks must use deepseek-reviewer")
        ts = now_iso()
        ledger["tasks"][task_id] = {
            "id": task_id,
            "goal": goal.strip(),
            "acceptance": acceptance.strip(),
            "commands": commands,
            "kind": kind,
            "role": role,
            "owner": role,
            "state": "queued",
            "attempts": 0,
            "retry_count": 0,
            "failure_counts": {},
            "last_failure_class": None,
            "created_at": ts,
            "updated_at": ts,
            "report_ref": None,
            "evidence_refs": [],
            "decisions": [],
            "report_exception": bool(raw.get("report_exception", False)),
            "last_check_pass": False,
            "blocker": None,
            "decision_required": None,
        }
        add_event(ledger, "task_created", task_id=task_id, role=role, state="queued")
    # dependencies optional, validated separately
    for raw in specs:
        deps = raw.get("dependencies", [])
        if deps:
            if not isinstance(deps, list) or any(str(d) not in ledger["tasks"] for d in deps):
                raise ValueError("dependencies must reference existing task ids")
            ledger["tasks"][str(raw["id"])]["dependencies"] = [str(d) for d in deps]
        else:
            ledger["tasks"][str(raw["id"])]["dependencies"] = []


def record_artifact(ledger: dict, run_dir: Path, rel_path: str, kind: str, extra: dict | None = None) -> str:
    full = Path(run_dir) / rel_path
    data = full.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    prefix = {"report": "R", "evidence": "E"}.get(kind, "A")
    ref = next_ref(ledger, prefix)
    entry = {
        "ref": ref,
        "kind": kind,
        "path": rel_path if not Path(rel_path).is_absolute() else None,
        "sha256": digest,
        "created_at": now_iso(),
    }
    if extra:
        entry.update(extra)
    ledger.setdefault("artifacts", {})[ref] = entry
    return ref


def sanitize_task_for_cloud(task: dict) -> dict:
    # Only bounded task fields; no local paths, raw reports or evidence contents.
    return {
        "task_id": task["id"],
        "role": task["role"],
        "kind": task["kind"],
        "goal": task["goal"][:1000],
        "acceptance": task["acceptance"][:1000],
        "state": task["state"],
        "attempts": task["attempts"],
        "retry_count": task["retry_count"],
        "dependencies": task.get("dependencies", []),
        "report_ref": task.get("report_ref"),
        "evidence_refs": list(task.get("evidence_refs", [])),
        "blocker": task.get("blocker"),
        "decision_required": task.get("decision_required"),
    }


def sanitized_checkpoint(ledger: dict) -> dict:
    tasks = []
    for task in ledger.get("tasks", {}).values():
        tasks.append(
            {
                "task_id": task["id"],
                "role": task["role"],
                "state": task["state"],
                "report_ref": task.get("report_ref"),
                "evidence_refs": list(task.get("evidence_refs", [])),
                "retry_count": task.get("retry_count", 0),
                "blocker": task.get("blocker"),
            }
        )
    return {
        "goal": "Continue queued/review/retryable failed tasks and replenish the next task batch in loop mode; never replay completed tasks.",
        "tasks": tasks,
        "note": "Local checkpoint from authoritative ledger; all artifact contents remain local.",
    }
