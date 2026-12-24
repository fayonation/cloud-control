from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from .paths import CONFIG_DIR, now_iso, read_json, write_json_private, write_text_private


def load_profile(profile: str = "setup_smoke") -> dict:
    data = read_json(CONFIG_DIR / "budget.json", {})
    if profile not in data:
        raise ValueError(f"unknown budget profile: {profile}")
    caps = dict(data[profile])
    return caps


def make_markers(run_dir: Path, name: str) -> bool:
    """Write a STOP/PAUSE marker in run root and bwrap-visible control dir."""
    changed = False
    for base in (run_dir, run_dir / "control"):
        base.mkdir(parents=True, exist_ok=True)
        p = base / name
        if not p.exists():
            write_text_private(p, now_iso() + "\n", 0o600)
            changed = True
    return changed


def clear_markers(run_dir: Path, name: str) -> bool:
    changed = False
    for base in (run_dir, run_dir / "control"):
        p = base / name
        if p.exists():
            p.unlink()
            changed = True
    return changed


def has_marker(run_dir: Path, name: str) -> bool:
    return (run_dir / name).exists() or (run_dir / "control" / name).exists()


def write_cloud_cap(run_dir: Path, attempts: int) -> None:
    text = str(max(0, int(attempts)))
    write_text_private(run_dir / "budget" / "cloud_attempt_cap", text + "\n", 0o600)
    write_text_private(run_dir / "control" / "budget" / "cloud_attempt_cap", text + "\n", 0o600)


def cloud_attempts(run_dir: Path) -> int:
    p = run_dir / "budget" / "cloud_attempts.jsonl"
    try:
        return sum(1 for line in p.read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        return 0


def _parse_iso(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def cap_semantics(value) -> str:
    """Explicit semantics for a numeric cap value.

    - ``0`` → ``disabled``: the capability is off; any use trips the limit.
    - ``N > 0`` → ``bounded``: warn at warn_fraction, limit at N.
    - ``None`` or ``"unmetered"`` → ``unmetered``: authorized local
      rendering/inference — measured and reported, never a limit.

    Unknown values fail closed (``disabled``), consistent with the lab's
    fail-closed policy. Cloud caps never accept ``unmetered``.
    """
    if isinstance(value, str):
        return "unmetered" if value.strip().lower() == "unmetered" else "disabled"
    if value is None:
        return "unmetered"
    if isinstance(value, (int, float)):
        return "disabled" if value <= 0 else "bounded"
    return "unmetered"


def deadline_from_meta(run_meta: dict) -> float | None:
    """Effective wall deadline (epoch seconds) from persisted run metadata."""
    direct = _parse_iso(run_meta.get("deadline_at"))
    if direct is not None:
        return direct
    caps = run_meta.get("caps") or {}
    wall = caps.get("wall_seconds")
    if not isinstance(wall, (int, float)):
        return None
    started = _parse_iso(run_meta.get("started_at") or run_meta.get("created_at"))
    if started is None:
        return None
    return started + float(wall)


def assess(run_dir: Path, run_meta: dict, ledger: dict | None = None, write_pause: bool = True) -> dict:
    caps = run_meta.get("caps") or {}
    now = time.time()
    started = _parse_iso(run_meta.get("started_at") or run_meta.get("created_at")) or now
    elapsed_wall = max(0.0, now - started)
    attempts = cloud_attempts(run_dir)
    usage = run_meta.get("usage") or {}
    cloud = usage.get("cloud") or {}
    usd_observed = cloud.get("cost_usd")
    usd_estimated = cloud.get("estimated_usd")
    observed_cost = isinstance(usd_observed, (int, float)) and usd_observed > 0
    known_cost = observed_cost or isinstance(usd_estimated, (int, float))
    usd_value = usd_observed if observed_cost else (
        usd_estimated if isinstance(usd_estimated, (int, float)) else None
    )
    local_gpu = float(run_meta.get("local_gpu_seconds_used") or 0.0)
    renders = int(run_meta.get("renders_used") or 0)

    checks = {
        "cloud_usd": {
            "used": round(usd_value, 6) if known_cost else None,
            "cap": caps.get("cloud_usd"),
            "status": "observed" if observed_cost else ("estimated" if known_cost else "unavailable"),
        },
        "cloud_attempts": {"used": attempts, "cap": caps.get("cloud_attempts"), "status": "observed"},
        "wall_seconds": {"used": round(elapsed_wall, 1), "cap": caps.get("wall_seconds"), "status": "observed"},
        "local_gpu_seconds": {"used": round(local_gpu, 1), "cap": caps.get("local_gpu_seconds"), "status": "observed"},
        "renders": {"used": renders, "cap": caps.get("renders"), "status": "observed"},
    }
    limit_reasons: list[str] = []
    warn_reasons: list[str] = []
    warn_fraction = float(caps.get("warn_fraction", 0.7))
    for name, item in checks.items():
        used, cap = item["used"], item["cap"]
        semantics = cap_semantics(cap)
        item["semantics"] = semantics
        if used is None:
            continue
        if semantics == "unmetered":
            # Authorized local capability: measured and reported, never a limit.
            item["status"] = "unmetered"
            continue
        if semantics == "disabled":
            # Capability is off: any use trips the limit.
            if used > 0:
                limit_reasons.append(name)
            continue
        # Bounded.
        if isinstance(cap, (int, float)) and cap > 0:
            if used >= cap:
                limit_reasons.append(name)
            elif used >= cap * warn_fraction:
                warn_reasons.append(name)
    result = {
        "checks": checks,
        "warn_reasons": warn_reasons,
        "limit_reasons": limit_reasons,
        "limit_reached": bool(limit_reasons),
        "warn_reached": bool(warn_reasons),
        "checked_at": now_iso(),
    }
    if limit_reasons and write_pause:
        make_markers(run_dir, "PAUSE")
    return result


def snapshot_rate_template(run_dir: Path, run_meta: dict) -> None:
    template = read_json(CONFIG_DIR / "rates.json", {})
    snapshot = {
        "schema": 1,
        "captured_at": now_iso(),
        "note": template.get("note"),
        "cloud": {
            "provider": (run_meta.get("orchestrator") or {}).get("provider"),
            "model": (run_meta.get("orchestrator") or {}).get("route"),
            "allowance_status": "estimated",
            "source": (template.get("cloud") or {}).get("source"),
            "token_model": (template.get("cloud") or {}).get("token_model"),
            "warning": "No hardcoded price/allowance values; use session response metadata and label gaps.",
        },
        "local": template.get("local", {}),
    }
    write_json_private(run_dir / "rates_snapshot.json", snapshot)
