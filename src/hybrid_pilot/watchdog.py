from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

from .snapshot import SKIP_DIRS


def workspace_digest(target: Path, max_files: int = 2000) -> str:
    """Cheap change digest of the target workspace (paths, size, mtime)."""
    digest = hashlib.sha256()
    base = Path(target)
    count = 0
    try:
        for current, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = sorted(
                d
                for d in dirs
                if d not in SKIP_DIRS and not (Path(current) / d).is_symlink()
            )
            for name in sorted(files):
                p = Path(current) / name
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                rel = p.relative_to(base).as_posix()
                digest.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode())
                count += 1
                if count >= max_files:
                    return digest.hexdigest()
    except OSError:
        pass
    return digest.hexdigest()


def progress_digest(parts: list[str]) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(str(part).encode("utf-8", errors="replace"))
        h.update(b"\0")
    return h.hexdigest()


class Watchdog:
    """No-progress watchdog for a supervised cloud segment.

    Progress is any change in the combined digest (raw log size, ledger task
    state, workspace manifest). Time is injectable for tests.
    """

    def __init__(self, inactivity_s: float = 900.0) -> None:
        self.inactivity_s = float(inactivity_s)
        self.last_digest: str | None = None
        self.last_progress = time.monotonic()
        self.last_seen = self.last_progress

    def observe(self, digest: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else float(now)
        self.last_seen = now
        if self.last_digest is None:
            self.last_digest = digest
            if now - self.last_progress > self.inactivity_s:
                self.last_progress = now
            return True
        if digest != self.last_digest:
            self.last_digest = digest
            self.last_progress = now
            return True
        return False

    def stalled(self, now: float | None = None) -> bool:
        if self.inactivity_s <= 0:
            return False
        now = time.monotonic() if now is None else float(now)
        return (now - self.last_progress) > self.inactivity_s

    def elapsed_idle(self, now: float | None = None) -> float:
        now = time.monotonic() if now is None else float(now)
        return max(0.0, now - self.last_progress)
