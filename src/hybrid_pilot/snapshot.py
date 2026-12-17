from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import stat
import time
from pathlib import Path

from .paths import (
    ensure_private_dir,
    now_iso,
    read_json,
    write_json_private,
    write_text_private,
)

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".next",
    ".turbo",
    "build",
    "dist",
    "target",
    "runs",
    ".runtime",
}

MAX_MANIFEST_FILES = 5000
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_COPY_BYTES = 256 * 1024 * 1024
MAX_EXPORT_FILES = 5000
MAX_EXPORT_COPY_BYTES = 64 * 1024 * 1024
MAX_DIFF_BYTES = 2 * 1024 * 1024
MAX_DIFF_TOTAL = 8 * 1024 * 1024
DEFAULT_KEEP_CHECKPOINTS = 3


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def dir_size_bytes(root: Path) -> int:
    total = 0
    base = Path(root)
    if not base.exists():
        return 0
    for current, dirs, files in os.walk(base, followlinks=False):
        for name in files:
            p = Path(current) / name
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def check_disk_cap(run_dir: Path, cap_mb: float | None) -> dict:
    used = dir_size_bytes(run_dir)
    used_mb = round(used / (1024 * 1024), 2)
    cap = None if cap_mb is None else float(cap_mb)
    ok = cap is None or cap <= 0 or used <= cap * 1024 * 1024
    return {"ok": ok, "used_bytes": used, "used_mb": used_mb, "cap_mb": cap}


def _walk_regular(base: Path):
    """Yield (rel, path, stat) for regular non-hidden-cache files, skipping links."""
    for current, dirs, files in os.walk(base, followlinks=False):
        cur_path = Path(current)
        keep = []
        for name in sorted(dirs):
            p = cur_path / name
            if name in SKIP_DIRS or p.is_symlink():
                continue
            keep.append(name)
        dirs[:] = keep
        for name in sorted(files):
            p = cur_path / name
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            yield p.relative_to(base).as_posix(), p, st


def copy_tree_bounded(source: Path, dest_files: Path, max_bytes: int = MAX_COPY_BYTES) -> dict:
    """Copy regular files from source into dest_files, bounded by total bytes."""
    ensure_private_dir(dest_files)
    copied = 0
    bytes_copied = 0
    skipped = 0
    truncated = False
    for rel, path, st in _walk_regular(Path(source)):
        if copied >= MAX_MANIFEST_FILES:
            truncated = True
            break
        if st.st_size > MAX_FILE_BYTES:
            skipped += 1
            continue
        if bytes_copied + st.st_size > max_bytes:
            truncated = True
            break
        dest = dest_files / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
        copied += 1
        bytes_copied += st.st_size
    return {
        "copied_files": copied,
        "copied_bytes": bytes_copied,
        "skipped": skipped,
        "truncated": truncated,
    }


def write_baseline(run_dir: Path, target: Path) -> dict:
    """Record a baseline manifest and bounded copy of the target workspace."""
    base = Path(target)
    files: dict[str, dict] = {}
    truncated = False
    skipped = 0
    for rel, path, st in _walk_regular(base):
        if len(files) >= MAX_MANIFEST_FILES:
            truncated = True
            break
        if st.st_size > MAX_FILE_BYTES:
            skipped += 1
            continue
        try:
            digest = sha256_file(path)
        except OSError:
            skipped += 1
            continue
        files[rel] = {"size": st.st_size, "sha256": digest}
    copy_dir = ensure_private_dir(run_dir / "baseline" / "files")
    copy_info = copy_tree_bounded(base, copy_dir)
    record = {
        "schema": 1,
        "created_at": now_iso(),
        "root": str(base),
        "file_count": len(files),
        "truncated": truncated,
        "skipped": skipped,
        "copy": copy_info,
        "files": files,
    }
    write_json_private(run_dir / "baseline.json", record)
    return record


def create_checkpoint(
    run_dir: Path,
    target: Path,
    label: str,
    state: dict | None = None,
    keep: int = DEFAULT_KEEP_CHECKPOINTS,
) -> dict:
    """Create a controller-owned bounded workspace checkpoint and prune old ones."""
    root = ensure_private_dir(Path(run_dir) / "checkpoints")
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + f"-{time.monotonic_ns()}"
    cp_dir = ensure_private_dir(root / stamp)
    files_dir = ensure_private_dir(cp_dir / "files")
    copy_info = copy_tree_bounded(Path(target), files_dir)
    meta = {
        "id": stamp,
        "label": label,
        "created_at": now_iso(),
        "target": str(target),
        "state": state or {},
        **copy_info,
    }
    write_json_private(cp_dir / "meta.json", meta)
    _prune_checkpoints(run_dir, keep=max(1, int(keep)))
    return meta


def _prune_checkpoints(run_dir: Path, keep: int) -> None:
    root = Path(run_dir) / "checkpoints"
    if not root.is_dir():
        return
    metas = []
    for child in root.iterdir():
        if child.is_dir() and (child / "meta.json").is_file() and not child.is_symlink():
            try:
                mtime = child.stat().st_mtime_ns
            except OSError:
                continue
            metas.append((mtime, child))
    metas.sort()
    for _, old in metas[: max(0, len(metas) - keep)]:
        # Only remove controller-created checkpoint directories inside run_dir.
        try:
            if old.resolve().parent == root.resolve() and old.name not in ("", ".", ".."):
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass


def list_checkpoints(run_dir: Path) -> list[dict]:
    root = Path(run_dir) / "checkpoints"
    if not root.is_dir():
        return []
    out = []
    for child in root.iterdir():
        if child.is_dir() and (child / "meta.json").is_file() and not child.is_symlink():
            data = read_json(child / "meta.json")
            if isinstance(data, dict):
                out.append(data)
    out.sort(key=lambda x: str(x.get("created_at") or x.get("id") or ""))
    return out


def latest_checkpoint(run_dir: Path) -> dict | None:
    cps = list_checkpoints(run_dir)
    return cps[-1] if cps else None


def export_run(run_dir: Path, target: Path) -> dict:
    """Review-only export: added/modified/deleted summary + patch under run_dir."""
    baseline = read_json(Path(run_dir) / "baseline.json")
    if not isinstance(baseline, dict) or not isinstance(baseline.get("files"), dict):
        return {"ok": False, "error": "baseline_missing"}
    base_files = baseline["files"]
    current: dict[str, dict] = {}
    for rel, path, st in _walk_regular(Path(target)):
        if len(current) >= MAX_MANIFEST_FILES:
            break
        if st.st_size > MAX_FILE_BYTES:
            continue
        try:
            digest = sha256_file(path)
        except OSError:
            continue
        current[rel] = {"size": st.st_size, "sha256": digest}
    added = sorted(set(current) - set(base_files))
    deleted = sorted(set(base_files) - set(current))
    modified = sorted(
        rel for rel in set(current) & set(base_files)
        if current[rel]["sha256"] != base_files[rel]["sha256"]
    )
    if len(added) + len(modified) + len(deleted) > MAX_EXPORT_FILES:
        return {"ok": False, "error": "export_too_many_files"}
    export_dir = ensure_private_dir(Path(run_dir) / "export")
    base_copy = Path(run_dir) / "baseline" / "files"
    chunks: list[str] = []
    binary: list[str] = []
    skipped: list[str] = []
    diff_bytes = 0
    copy_bytes = 0
    copied_files = 0
    for rel in modified + added:
        cur_path = Path(target) / rel
        old_path = base_copy / rel
        try:
            new_bytes = cur_path.read_bytes()
        except OSError:
            skipped.append(rel)
            continue
        old_bytes = b""
        if rel in modified:
            if not old_path.is_file():
                skipped.append(rel)
                continue
            try:
                old_bytes = old_path.read_bytes()
            except OSError:
                skipped.append(rel)
                continue
        is_binary = b"\x00" in new_bytes[:8192] or b"\x00" in old_bytes[:8192]
        if is_binary or len(new_bytes) > MAX_DIFF_BYTES or len(old_bytes) > MAX_DIFF_BYTES:
            binary.append(rel)
        elif diff_bytes < MAX_DIFF_TOTAL:
            try:
                old_text = old_bytes.decode("utf-8")
                new_text = new_bytes.decode("utf-8")
            except UnicodeDecodeError:
                binary.append(rel)
            else:
                piece = "".join(
                    difflib.unified_diff(
                        old_text.splitlines(True),
                        new_text.splitlines(True),
                        fromfile=f"a/{rel}" if rel in modified else "/dev/null",
                        tofile=f"b/{rel}",
                    )
                )
                if diff_bytes + len(piece.encode("utf-8")) > MAX_DIFF_TOTAL:
                    skipped.append(rel)
                else:
                    chunks.append(piece)
                    diff_bytes += len(piece.encode("utf-8"))
        if copy_bytes + len(new_bytes) <= MAX_EXPORT_COPY_BYTES:
            dest = export_dir / "new-files" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(new_bytes)
            copy_bytes += len(new_bytes)
            copied_files += 1
        else:
            skipped.append(rel)
    write_text_private(export_dir / "patch.diff", "".join(chunks), 0o600)
    write_text_private(
        export_dir / "deleted.txt",
        "\n".join(deleted) + ("\n" if deleted else ""),
        0o600,
    )
    summary = {
        "ok": True,
        "run_id": read_json(Path(run_dir) / "run.json", {}).get("run_id"),
        "added": added,
        "modified": modified,
        "deleted": deleted,
        "binary": sorted(set(binary)),
        "skipped": sorted(set(skipped)),
        "changes": {
            rel: {
                "status": "added" if rel in added else "modified",
                "sha256": current[rel]["sha256"],
                "size": current[rel]["size"],
                "binary": rel in binary,
            }
            for rel in sorted(added + modified)
        },
        "baseline_files": len(base_files),
        "current_files": len(current),
        "copied_files": copied_files,
        "copied_bytes": copy_bytes,
        "diff_bytes": diff_bytes,
        "export_dir": str(export_dir),
        "note": "Review-only export; nothing was applied to the target workspace.",
    }
    write_json_private(export_dir / "manifest.json", summary)
    write_text_private(
        export_dir / "report.md",
        f"# Export {summary['run_id']}\n\n"
        f"- added: {len(added)}\n"
        f"- modified: {len(modified)}\n"
        f"- deleted: {len(deleted)}\n"
        f"- binary: {len(summary['binary'])}\n"
        f"- skipped: {len(summary['skipped'])}\n\n"
        "Review before applying. Nothing was committed, pushed or deployed.\n",
        0o600,
    )
    return summary
