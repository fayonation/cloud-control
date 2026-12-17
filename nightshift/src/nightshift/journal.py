"""Bounded logs. Raw logs are kept for trusted verification and diagnosis."""

from __future__ import annotations

import json
import os
import time

from .paths import LabPaths, atomic_write

DEFAULT_MAX_BYTES = 50 * 1024 * 1024


class Journal:
    def __init__(self, paths: LabPaths, run_id: str, max_bytes: int = DEFAULT_MAX_BYTES) -> None:
        self.dir = paths.run_logs(run_id)
        self.path = self.dir / "journal.jsonl"
        self.max_bytes = max_bytes

    def append(self, event: str, **fields) -> dict:
        self.dir.mkdir(parents=True, exist_ok=True)
        entry = {"time": time.time(), "event": event, **fields}
        line = json.dumps(entry, sort_keys=True) + "\n"
        if self.path.is_file() and self.path.stat().st_size + len(line) > self.max_bytes:
            os.replace(self.path, self.path.with_suffix(".1"))
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(line)
        return entry

    def tail(self, count: int = 50) -> list[dict]:
        if not self.path.is_file():
            return []
        lines = self.path.read_text(encoding="utf-8").splitlines()[-count:]
        return [json.loads(line) for line in lines if line.strip()]

    def write_summary(self, name: str, text: str) -> None:
        atomic_write(self.dir / name, text)