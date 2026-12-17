"""Path and containment helpers.

Every path that leaves the trusted controller is validated here. The worker
never gets to call these helpers; they are used by the controller to refuse
escapes, symlinks and absolute paths before anything is written or read.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path
from typing import Iterator

LAB_ENV = "NIGHTSHIFT_LAB"
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SKIP_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".next",
    ".turbo",
    "dist",
    "build",
    "target",
    ".runtime",
    "runs",
}


class ContainmentError(Exception):
    """A path would escape the lab root or the run workspace."""


def repo_root() -> Path:
    """The nightshift-lab checkout (src/nightshift/paths.py -> repo root)."""
    return Path(__file__).resolve().parents[2]


def lab_root() -> Path:
    """Lab root: NIGHTSHIFT_LAB override, else the checkout root."""
    override = os.environ.get(LAB_ENV)
    if override:
        return Path(os.path.realpath(override))
    return repo_root()


def canonical(path: str | Path) -> Path:
    """Resolve symlinks and relative components without requiring existence."""
    return Path(os.path.realpath(os.path.abspath(str(path))))


def is_within(path: str | Path, root: str | Path) -> bool:
    """True when path is inside root after symlink resolution."""
    try:
        return os.path.commonpath([str(canonical(path)), str(canonical(root))]) == str(
            canonical(root)
        )
    except ValueError:
        return False


def require_within(path: str | Path, root: str | Path, what: str = "path") -> Path:
    """Return the canonical path or raise ContainmentError."""
    resolved = canonical(path)
    if not is_within(resolved, root):
        raise ContainmentError(f"{what} escapes {canonical(root)}: {resolved}")
    return resolved


def safe_relative(root: str | Path, rel: str) -> Path:
    """Join a relative path under root, refusing absolute and escaping parts."""
    if os.path.isabs(rel):
        raise ContainmentError(f"absolute path not allowed: {rel}")
    parts = Path(rel).parts
    if any(part in ("..", ".") for part in parts):
        raise ContainmentError(f"relative path escapes root: {rel}")
    return require_within(Path(root).joinpath(*parts), root, "relative path")


def validate_run_id(run_id: str) -> str:
    if not RUN_ID_RE.match(run_id or ""):
        raise ContainmentError(f"invalid run id: {run_id!r}")
    return run_id


def atomic_write(path: str | Path, data: bytes | str, mode: int = 0o644) -> None:
    """Write atomically: temp file in the same directory, fsync, rename."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode("utf-8") if isinstance(data, str) else data
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def walk_files(root: str | Path, skip_dirs: set[str] | None = None) -> Iterator[Path]:
    """Yield regular files under root, pruning heavy/VCS directories."""
    skip = SKIP_DIR_NAMES if skip_dirs is None else skip_dirs
    base = Path(root)
    for current, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for name in sorted(files):
            candidate = Path(current) / name
            if candidate.is_symlink():
                continue
            if candidate.is_file():
                yield candidate


class LabPaths:
    """Resolved locations of one lab checkout."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = canonical(root or lab_root())
        self.runtime = self.root / ".runtime"
        self.runs = self.root / "runs"
        self.config = self.root / "config"
        self.policy = self.root / "policy"
        self.sandbox = self.root / "sandbox"
        self.verification = self.root / "verification"
        self.benchmarks = self.root / "benchmarks"
        self.experiments = self.root / "experiments"
        self.skills = self.root / "skills"
        self.manifest = self.runtime / "lab-manifest.json"

    def run(self, run_id: str) -> Path:
        return self.runs / validate_run_id(run_id)

    def run_workspace(self, run_id: str) -> Path:
        return self.run(run_id) / "workspace"

    def run_evidence(self, run_id: str) -> Path:
        return self.run(run_id) / "evidence"

    def run_checkpoints(self, run_id: str) -> Path:
        return self.run(run_id) / "checkpoints"

    def run_logs(self, run_id: str) -> Path:
        return self.run(run_id) / "logs"

    def run_state(self, run_id: str) -> Path:
        return self.run(run_id) / "state"

    def run_export(self, run_id: str) -> Path:
        return self.run(run_id) / "export"

    def ensure(self) -> None:
        for path in (
            self.runtime,
            self.runs,
            self.experiments / "results",
        ):
            path.mkdir(parents=True, exist_ok=True)


def find_playwright_core(home: str | Path | None = None) -> Path | None:
    """Locate a local pinned playwright-core install without naming a project."""
    import glob
    home = Path(home or Path.home())
    raw = []
    env = os.environ.get("PLAYWRIGHT_CORE")
    if env:
        raw.append(env)
    for depth in ("*", "*/*", "*/*/*"):
        raw.append(str(
            home / "ai-workspace" / "workspaces" / depth / "node_modules" / ".pnpm"
            / "playwright-core@1.62.1" / "node_modules" / "playwright-core"
        ))
    raw.append(str(
        home / "node_modules" / ".pnpm"
        / "playwright-core@1.62.1" / "node_modules" / "playwright-core"
    ))
    seen: set[str] = set()
    for item in raw:
        matches = glob.glob(item) if any(ch in item for ch in "*?[") else [item]
        for match in sorted(matches):
            candidate = Path(match)
            if str(candidate) in seen:
                continue
            seen.add(str(candidate))
            if (candidate / "package.json").is_file():
                return candidate
    return None
