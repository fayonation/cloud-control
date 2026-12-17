"""Safe source import and export.

The original project is only ever read. The worker gets a filtered copy with
no `.git`, no secrets, no dependency caches and no escaping symlinks. Export
produces a reviewable patch; nothing is applied automatically.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .paths import (
    LabPaths,
    atomic_write,
    canonical,
    is_within,
    require_within,
    sha256_file,
    walk_files,
)

SECRET_NAMES = (".env", ".netrc", ".npmrc", ".pypirc", "id_rsa", "id_ed25519", "credentials", "secrets")
SECRET_PATTERN = re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}")
EXCLUDE_DIRS = {".git", "node_modules", ".venv", "__pycache__", ".runtime", "runs", ".tox", ".recovery", ".ssh", ".aws", ".gnupg"}
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_EXPORT_FILES = 5000
MAX_EXPORT_BYTES = 256 * 1024 * 1024
MAX_DIFF_BYTES = 2 * 1024 * 1024


class ImportError_(Exception):
    """Source selection or export violated the contract."""


class StorageError(ImportError_):
    """Run storage exceeded the configured disk budget."""


def tree_problems(root: str | Path, skip_dirs: set[str] | None = None) -> list[dict]:
    """List links and special files anywhere selected under root."""
    base = Path(root)
    problems: list[dict] = []
    skip = EXCLUDE_DIRS if skip_dirs is None else skip_dirs
    for current, dirs, files in os.walk(base, followlinks=False):
        keep = []
        for name in sorted(dirs):
            path = Path(current) / name
            rel = str(path.relative_to(base))
            if path.is_symlink():
                problems.append({'path': rel, 'reason': 'linked directory'})
                continue
            if name in skip:
                continue
            keep.append(name)
        dirs[:] = keep
        for name in sorted(files):
            path = Path(current) / name
            rel = str(path.relative_to(base))
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                problems.append({'path': rel, 'reason': 'symlink'})
            elif not stat.S_ISREG(mode):
                problems.append({'path': rel, 'reason': 'special file'})
    return problems


def selected_manifest(source: str | Path, exclude: tuple[str, ...] = ()) -> tuple[dict[str, dict], list[dict]]:
    """Read-only manifest of files the import contract would select."""
    base = Path(source)
    result: dict[str, dict] = {}
    problems: list[dict] = []
    for current, dirs, files in os.walk(base, followlinks=False):
        keep = []
        for name in sorted(dirs):
            path = Path(current) / name
            rel = path.relative_to(base)
            if path.is_symlink():
                problems.append({'path': str(rel), 'reason': 'linked directory'})
                continue
            if name in EXCLUDE_DIRS or any(part in exclude for part in rel.parts):
                continue
            keep.append(name)
        dirs[:] = keep
        for name in sorted(files):
            path = Path(current) / name
            rel = path.relative_to(base)
            if any(part in exclude for part in rel.parts):
                continue
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                problems.append({'path': str(rel), 'reason': 'symlink'})
                continue
            if not stat.S_ISREG(mode) or path.stat().st_size > MAX_FILE_BYTES:
                problems.append({'path': str(rel), 'reason': 'special or oversized'})
                continue
            if scan_secrets(path):
                continue
            result[str(rel)] = {
                'size': path.stat().st_size,
                'mode': oct(path.stat().st_mode),
                'sha256': sha256_file(path),
            }
    return result, problems


def verify_source_unchanged(paths: LabPaths, run_id: str) -> dict:
    """Compare the original selected files with the import fingerprints."""
    record_path = paths.run(run_id) / 'import.json'
    try:
        record = json.loads(record_path.read_text(encoding='utf-8'))
        source = Path(record['source'])
        exclude = tuple(record.get('exclude') or ())
        baseline = record['baseline']
    except (OSError, ValueError, KeyError) as error:
        return {'matched': False, 'reason': f'unreadable import record: {error}'}
    if not source.is_dir() or source.is_symlink():
        return {'matched': False, 'reason': 'original source directory missing or linked'}
    current, problems = selected_manifest(source, exclude)
    known_rejected = {str(item.get('path')) for item in record.get('rejected') or []
                      if isinstance(item, dict)}
    problems = [item for item in problems if str(item.get('path')) not in known_rejected]
    if problems:
        return {'matched': False, 'reason': 'links or special files in original source',
                'problems': problems}
    added = sorted(set(current) - set(baseline))
    removed = sorted(set(baseline) - set(current))
    changed = sorted(rel for rel in set(current) & set(baseline)
                     if current[rel]['sha256'] != baseline[rel]['sha256']
                     or current[rel]['size'] != baseline[rel]['size'])
    matched = not (added or removed or changed)
    return {'matched': matched, 'added': added, 'removed': removed, 'changed': changed,
            'checked_files': len(current), 'source': str(source)}


def disk_limit_bytes(paths: LabPaths) -> int:
    config = paths.root / 'config' / 'lab.toml'
    try:
        with open(config, 'rb') as handle:
            data = tomllib.load(handle)
        gib = float((data.get('budgets') or {}).get('run_disk_gib', 10))
        if not 0 < gib <= 1024:
            return 10 * 2**30
        return int(gib * 2**30)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return 10 * 2**30


def run_disk_usage(run_dir: str | Path) -> int:
    total = 0
    for current, dirs, files in os.walk(run_dir, followlinks=False):
        for name in files + dirs:
            path = Path(current) / name
            try:
                mode = os.lstat(path).st_mode
            except OSError:
                continue
            if stat.S_ISREG(mode):
                total += os.lstat(path).st_size
            elif stat.S_ISLNK(mode):
                total += os.lstat(path).st_size
    return total


def check_disk_budget(paths: LabPaths, run_id: str) -> dict:
    used = run_disk_usage(paths.run(run_id))
    limit = disk_limit_bytes(paths)
    if used > limit:
        raise StorageError(f'run disk budget exceeded: {used} > {limit} bytes')
    return {'used_bytes': used, 'limit_bytes': limit}


def scan_secrets(path: str | Path) -> list[str]:
    """Return reasons this file looks like a secret."""
    target = Path(path)
    reasons = []
    if target.name in SECRET_NAMES or target.name.startswith('.env.'):
        reasons.append(f"secret filename: {target.name}")
    if target.suffix in (".pem", ".key", ".p12", ".keystore"):
        reasons.append(f"secret extension: {target.suffix}")
    try:
        if target.stat().st_size <= MAX_FILE_BYTES:
            text = target.read_text(errors="ignore")
            if SECRET_PATTERN.search(text):
                reasons.append("secret-looking content")
    except OSError:
        pass
    return reasons


def manifest(root: str | Path) -> dict[str, dict]:
    """Content manifest: relative path -> size, mode, sha256."""
    result: dict[str, dict] = {}
    for path in walk_files(root, EXCLUDE_DIRS):
        rel = str(path.relative_to(root))
        stat = path.stat()
        result[rel] = {
            "size": stat.st_size,
            "mode": oct(stat.st_mode),
            "sha256": sha256_file(path),
        }
    return result


@dataclass
class SourceSelection:
    source: str
    include_untracked: bool = False
    include_dirty: bool = False
    exclude: tuple[str, ...] = ()


def import_source(paths: LabPaths, run_id: str, selection: SourceSelection) -> dict:
    """Copy a filtered source into the run workspace and baseline."""
    source = canonical(selection.source)
    if (not source.is_dir() or source in (Path('/'), Path.home(), Path.home().parent)
            or source in paths.root.parents or paths.root in source.parents):
        raise ImportError_("select a project directory, not a parent or controller state")
    workspace = paths.run_workspace(run_id)
    baseline_dir = paths.run(run_id) / "baseline"
    if workspace.exists():
        raise ImportError_("run already has a workspace")
    workspace.mkdir(parents=True)
    baseline_dir.mkdir(parents=True)
    copied: list[str] = []
    rejected: list[dict] = []
    for current, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDE_DIRS)
        for name in sorted(files):
            path = Path(current) / name
            rel = path.relative_to(source)
            if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_FILE_BYTES:
                rejected.append({"path": str(rel), "reason": "linked, special or oversized"})
                continue
            if any(part in selection.exclude for part in rel.parts):
                continue
            reasons = scan_secrets(path)
            if reasons:
                rejected.append({"path": str(rel), "reason": "; ".join(reasons)})
                continue
            for target in (workspace / rel, baseline_dir / rel):
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            copied.append(str(rel))
    record = {
        "run_id": run_id,
        "source": str(source),
        "exclude": list(selection.exclude),
        "copied": len(copied),
        "rejected": rejected,
        "baseline": manifest(baseline_dir),
        "source_manifest": manifest(baseline_dir),
    }
    atomic_write(paths.run(run_id) / "import.json", json.dumps(record, indent=2, sort_keys=True))
    return record


def export_run(paths: LabPaths, run_id: str) -> dict:
    """Diff the candidate against the imported baseline; never apply."""
    run = paths.run(run_id)
    workspace = paths.run_workspace(run_id)
    baseline_dir = run / "baseline"
    original_check = verify_source_unchanged(paths, run_id)
    if not original_check.get('matched'):
        raise ImportError_("original source changed since import: " + original_check.get('reason', 'fingerprint mismatch'))
    record = json.loads((run / "import.json").read_text(encoding="utf-8"))
    baseline = record["baseline"]
    problems = tree_problems(workspace)
    if problems:
        raise ImportError_("workspace contains links or special files: " + json.dumps(problems[:5]))
    current = manifest(workspace)
    added = sorted(set(current) - set(baseline))
    deleted = sorted(set(baseline) - set(current))
    modified = sorted(
        rel for rel in set(current) & set(baseline)
        if current[rel]["sha256"] != baseline[rel]["sha256"]
    )
    if len(added) + len(modified) + len(deleted) > MAX_EXPORT_FILES:
        raise ImportError_("export too large")
    total_bytes = sum(current[rel]["size"] for rel in added + modified)
    if total_bytes > MAX_EXPORT_BYTES:
        raise ImportError_("export byte budget exceeded")
    check_disk_budget(paths, run_id)
    out = paths.run_export(run_id)
    out.mkdir(parents=True, exist_ok=True)
    chunks: list[str] = []
    binary: list[str] = []
    for rel in modified + added:
        old_path = baseline_dir / rel
        new_path = workspace / rel
        old_bytes = old_path.read_bytes() if old_path.is_file() else b""
        new_bytes = new_path.read_bytes()
        try:
            if len(old_bytes) > MAX_DIFF_BYTES or len(new_bytes) > MAX_DIFF_BYTES:
                raise UnicodeDecodeError('utf-8', b'', 0, 1, 'large')
            old_text = old_bytes.decode('utf-8')
            new_text = new_bytes.decode('utf-8')
        except UnicodeDecodeError:
            binary.append(rel)
        else:
            chunks.append("".join(difflib.unified_diff(
                old_text.splitlines(True), new_text.splitlines(True),
                fromfile=f"a/{rel}", tofile=f"b/{rel}")))
    atomic_write(out / "patch.diff", "".join(chunks))
    for rel in modified + added:
        dest = out / "new-files" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(workspace / rel, dest)
    atomic_write(out / "deleted.txt", "\n".join(deleted) + ("\n" if deleted else ""))
    changes = {
        rel: {"status": "added" if rel in added else "modified",
              "sha256": current[rel]["sha256"], "size": current[rel]["size"],
              "binary": rel in binary}
        for rel in sorted(added + modified)
    }
    summary = {
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "binary": binary,
        "changes": changes,
        "baseline_files": len(baseline),
        "current_files": len(current),
        "export_bytes": total_bytes,
    }
    atomic_write(out / "manifest.json", json.dumps(summary, indent=2))
    atomic_write(
        out / "report.md",
        f"# Export {run_id}\n\n- added: {len(added)}\n- modified: {len(modified)}\n"
        f"- deleted: {len(deleted)}\n- binary: {len(binary)}\n\n"
        "Review before applying. Nothing was committed, pushed or deployed.\n",
    )
    return summary


def fingerprint_source(source: str | Path) -> dict[str, dict]:
    """Read-only content manifest of an original project."""
    return manifest(canonical(source))
