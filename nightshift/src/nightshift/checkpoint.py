"""Controller-owned checkpoints. The worker can never edit these."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

from .import_export import manifest
from .paths import LabPaths, atomic_write, canonical, require_within


class CheckpointStore:
    def __init__(self, paths: LabPaths, run_id: str, keep: int = 5) -> None:
        self.dir = paths.run_checkpoints(run_id)
        self.keep = keep

    def create(self, label: str, workspace: str | Path, state: dict) -> dict:
        workspace = canonical(workspace)
        require_within(workspace, self.dir.parent, "checkpoint workspace")
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"-{time.monotonic_ns()}"
        target = self.dir / stamp
        files = target / "files"
        files.mkdir(parents=True, exist_ok=True)
        for path in sorted(workspace.rglob("*")):
            if path.is_file() and not path.is_symlink():
                dest = files / path.relative_to(workspace)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
        meta = {
            "id": target.name,
            "label": label,
            "created": time.time(),
            "workspace": str(workspace),
            "manifest": manifest(files),
            "state": state,
        }
        atomic_write(target / "meta.json", json.dumps(meta, indent=2, sort_keys=True))
        self._prune()
        return meta

    def latest(self) -> dict | None:
        if not self.dir.is_dir():
            return None
        stamps = sorted(p for p in self.dir.iterdir() if (p / "meta.json").is_file())
        if not stamps:
            return None
        return json.loads((stamps[-1] / "meta.json").read_text(encoding="utf-8"))

    def restore(self, checkpoint_id: str, workspace: str | Path) -> None:
        workspace = Path(workspace)
        if workspace != self.dir.parent / 'workspace' or canonical(workspace) != workspace:
            raise PermissionError('invalid restore destination')
        if not checkpoint_id or Path(checkpoint_id).name != checkpoint_id or checkpoint_id == '..':
            raise PermissionError('invalid checkpoint id')
        source = self.dir / checkpoint_id / "files"
        if canonical(source) != source:
            raise PermissionError('linked checkpoint')
        if not source.is_dir():
            raise FileNotFoundError(checkpoint_id)
        for path in sorted(source.rglob("*")):
            if path.is_file():
                dest = workspace / path.relative_to(source)
                if canonical(dest) != dest or canonical(path) != path or (dest.exists() and dest.stat().st_nlink != 1):
                    raise PermissionError('linked restore path')
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)

    def _prune(self) -> None:
        stamps = sorted(p for p in self.dir.iterdir() if (p / "meta.json").is_file())
        for old in stamps[: max(0, len(stamps) - self.keep)]:
            shutil.rmtree(old, ignore_errors=True)
