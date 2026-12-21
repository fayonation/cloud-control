"""Owner-facing alert fan-out for Hybrid Agent Lab runs.

Deterministic and independent of the cloud orchestrator: every alert is written
to the run's local audit trail (alerts.jsonl + journal + run.json warnings) and,
when available, delivered to a desktop notification and to the originating
OpenCode conversation via the shared service inbox.

Alerts are deduplicated by (condition, fingerprint) with a cooldown so a
flapping blocker cannot spam the owner, and they never raise into the caller.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from . import paths
from .paths import OPENCODE_BIN, ensure_private_dir, now_iso, read_json, write_json_private

ALERTS_FILE = "alerts.jsonl"
STATE_FILE = "alert_state.json"
JOURNAL_FILE = ("logs", "journal.jsonl")
DEFAULT_COOLDOWN_S = 900.0
MAX_TEXT = 900  # bounded alert text; never send raw logs/secrets
SEVERITIES = ("info", "warning", "critical")
CHAT_TIMEOUT_S = 120.0
DESKTOP_TIMEOUT_S = 10.0


def _dedup_key(condition: str, fingerprint: str | None) -> str:
    return f"{condition}:{fingerprint or '-'}"


def _journal(run_dir: Path, event: str, **fields) -> None:
    try:
        logs_dir = ensure_private_dir(Path(run_dir) / "logs")
        path = logs_dir / "journal.jsonl"
        record = {"ts": now_iso(), "event": event}
        record.update({k: v for k, v in fields.items() if k not in ("prompt", "content", "text", "report", "raw", "message")})
        line = json.dumps(record, sort_keys=True, default=str) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(line)
        finally:
            pass
    except OSError:
        pass


def _load_state(run_dir: Path) -> dict:
    data = read_json(Path(run_dir) / STATE_FILE, None)
    return data if isinstance(data, dict) else {"sent": {}}


def _save_state(run_dir: Path, state: dict) -> None:
    try:
        write_json_private(Path(run_dir) / STATE_FILE, state)
    except OSError:
        pass


def _append_alerts_file(run_dir: Path, record: dict) -> None:
    try:
        ensure_private_dir(Path(run_dir))
        path = Path(run_dir) / ALERTS_FILE
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    except OSError:
        pass


def _add_warning(run_dir: Path, warning: str) -> None:
    """Record the warning in run.json under the run lock (best effort)."""
    try:
        run_dir = Path(run_dir)
        lock_path = run_dir / "run.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            meta = read_json(run_dir / "run.json")
            if isinstance(meta, dict):
                warnings = meta.setdefault("warnings", [])
                if warning not in warnings:
                    warnings.append(warning)
                meta["updated_at"] = now_iso()
                write_json_private(run_dir / "run.json", meta)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    except OSError:
        pass


def _notify_desktop(title: str, body: str) -> bool:
    notify = shutil.which("notify-send")
    if not notify:
        return False
    try:
        cp = subprocess.run(
            [notify, f"Hybrid Lab — {title}", body[:400]],
            capture_output=True,
            timeout=DESKTOP_TIMEOUT_S,
        )
        return cp.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _session_exists(session_id):
    if not re.fullmatch(r"ses_[a-zA-Z0-9_-]+",session_id):
        return False
    try:
        cp=subprocess.run([str(OPENCODE_BIN),"api","get",f"/api/session/{session_id}"],
                          capture_output=True,text=True,timeout=10,stdin=subprocess.DEVNULL)
        return cp.returncode==0 and json.loads(cp.stdout)["data"]["id"]==session_id
    except (OSError,ValueError,TypeError,KeyError,subprocess.TimeoutExpired):
        return False


def _notify_origin_session(run_meta: dict, title: str, body: str, *, resume=True) -> dict:
    """Deliver to an existing shared-service session; never spawn a standalone server."""
    session_id = str(run_meta.get("notify_session") or "").strip()
    run_id = str(run_meta.get("run_id") or "run")
    if not re.fullmatch(r"ses_[a-zA-Z0-9_-]+",session_id):
        return {"ok": False, "skipped": "no_origin_session"}
    if not Path(OPENCODE_BIN).is_file():
        return {"ok": False, "skipped": "opencode_missing"}
    prompt = (
        f"[Hybrid Agent Lab alert] {title}\nRun: {run_id}\n\n{body[:MAX_TEXT]}\n\n"
        "Acknowledge briefly if action is needed; otherwise no reply is required."
    )
    cmd = [
        str(OPENCODE_BIN),
        "api","post",f"/api/session/{session_id}/prompt","--data",
        json.dumps({"text":prompt,"delivery":"steer","resume":resume}),
    ]
    try:
        cp = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=CHAT_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
        receipt=json.loads(cp.stdout)["data"]
        if cp.returncode or receipt["sessionID"]!=session_id or not receipt["id"]:
            return {"ok":False,"error":"wrong_receipt"}
        return {"ok":True,"receipt":receipt["id"],"session":session_id}
    except (ValueError,TypeError,KeyError):
        return {"ok":False,"error":"missing_receipt"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "chat_timeout"}
    except OSError as exc:
        return {"ok": False, "error": type(exc).__name__}


def send_alert(
    run_dir: Path,
    run_meta: dict | None,
    condition: str,
    message: str,
    fingerprint: str | None = None,
    severity: str = "critical",
    cooldown_s: float | None = None,
    force: bool = False,
) -> dict:
    """Fan out one alert. Returns {ok, deduplicated, channels, alert_id}.

    Never raises: delivery problems are recorded in the returned result and in
    alerts.jsonl. Dedup: the same (condition, fingerprint) inside the cooldown
    window is recorded as a suppressed repeat unless force=True.
    """
    run_dir = Path(run_dir)
    run_meta = run_meta if isinstance(run_meta, dict) else {}
    run_id = str(run_meta.get("run_id") or run_dir.name)
    if severity not in SEVERITIES:
        severity = "critical"
    if cooldown_s is None:
        cooldown_s = float(run_meta.get("alert_cooldown_s") or DEFAULT_COOLDOWN_S)
    key = _dedup_key(condition, fingerprint)
    state = _load_state(run_dir)
    sent = state.setdefault("sent", {})
    now = time.time()
    prev = sent.get(key) or {}
    deduplicated = False
    if not force and isinstance(prev.get("ts_epoch"), (int, float)) and (now - float(prev["ts_epoch"])) < float(cooldown_s):
        deduplicated = True
    record = {
        "ts": now_iso(),
        "ts_epoch": round(now, 3),
        "run_id": run_id,
        "condition": condition,
        "fingerprint": fingerprint,
        "severity": severity,
        "message": str(message)[:MAX_TEXT],
        "deduplicated": deduplicated,
    }
    channels: dict[str, dict] = {}

    def _safe_append(rec: dict) -> None:
        # Audit-trail delivery must never raise into the controller.
        try:
            _append_alerts_file(run_dir, rec)
        except OSError:
            pass

    if not deduplicated:
        _safe_append(record)
        _journal(run_dir, "owner_alert", condition=condition, severity=severity, fingerprint=fingerprint, run_id=run_id)
        _add_warning(run_dir, f"alert:{condition}")
        title = f"{condition} ({severity})"
        body = record["message"]
        channels["desktop"] = {"ok": _notify_desktop(title, body)}
        channels["origin_chat"] = _notify_origin_session(run_meta, title, body)
        sent[key] = {"ts": record["ts"], "ts_epoch": record["ts_epoch"], "count": int(prev.get("count") or 0) + 1}
        state["sent"] = sent
        _save_state(run_dir, state)
        record["channels"] = channels
        _safe_append({"ts": record["ts"], "run_id": run_id, "event": "alert_channels", "channels": channels})
    else:
        _safe_append(record)
        prev["count"] = int(prev.get("count") or 1)
        prev["last_seen"] = record["ts"]
        sent[key] = prev
        state["sent"] = sent
        _save_state(run_dir, state)
    return {
        "ok": True,
        "deduplicated": deduplicated,
        "alert_id": key,
        "severity": severity,
        "channels": channels if not deduplicated else {"deduplicated": True},
    }


def alert_channels_available(run_meta: dict | None) -> dict:
    """Describe which delivery channels are currently usable (for readiness)."""
    run_meta = run_meta if isinstance(run_meta, dict) else {}
    session_id = str(run_meta.get("notify_session") or "")
    return {
        "audit_file": True,
        "desktop": bool(shutil.which("notify-send")),
        "origin_chat": bool(session_id) and _session_exists(session_id),
        "origin_session": session_id or None,
    }
