"""Task state: canonical JSONL plus an atomic snapshot.

The controller owns this truth. A model's "DONE" string is never consulted.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field

from .paths import LabPaths, atomic_write

STATUSES = ("pending", "running", "passed", "failed", "blocked", "skipped")


@dataclass
class Task:
    id: str
    title: str
    requirements: tuple[str, ...] = ()
    acceptance: tuple[str, ...] = ()
    status: str = "pending"
    attempts: int = 0
    alternatives: int = 0
    evidence: list[str] = field(default_factory=list)
    note: str = ""
    argv: tuple[str, ...] = ()
    review: dict = field(default_factory=dict)
    stalled_reviews: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


class TaskState:
    def __init__(self, paths: LabPaths, run_id: str) -> None:
        self.dir = paths.run_state(run_id)
        self.jsonl = self.dir / "tasks.jsonl"
        self.snapshot = self.dir / "snapshot.json"

    def load(self) -> list[Task]:
        if not self.jsonl.is_file():
            return []
        tasks = []
        for line in self.jsonl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                tasks.append(Task(**json.loads(line)))
        return tasks

    def save(self, tasks: list[Task]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        atomic_write(self.jsonl, "".join(json.dumps(t.to_dict(), sort_keys=True) + "\n" for t in tasks))
        atomic_write(
            self.snapshot,
            json.dumps(
                {"saved_at": time.time(), "tasks": [t.to_dict() for t in tasks]},
                indent=2,
                sort_keys=True,
            ),
        )

    def add(self, task: Task) -> Task:
        tasks = self.load()
        if any(t.id == task.id for t in tasks):
            raise ValueError(f"duplicate task id: {task.id}")
        tasks.append(task)
        self.save(tasks)
        return task

    def update(self, task_id: str, **fields) -> Task:
        tasks = self.load()
        for task in tasks:
            if task.id == task_id:
                for key, value in fields.items():
                    if not hasattr(task, key):
                        raise ValueError(f"unknown task field: {key}")
                    setattr(task, key, value)
                self.save(tasks)
                return task
        raise KeyError(task_id)

    def eligible(self, max_attempts: int = 3) -> list[Task]:
        return [t for t in self.load() if t.status in ("pending", "failed") and t.attempts < max_attempts]

    def all_passed(self) -> bool:
        tasks = self.load()
        return bool(tasks) and all(t.status == "passed" for t in tasks)

    def resume(self) -> list[Task]:
        return [t for t in self.load() if t.status != "passed"]
