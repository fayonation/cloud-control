from __future__ import annotations

import json
import os
import secrets
import tempfile
from datetime import datetime, timezone
from pathlib import Path

PILOT_ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = PILOT_ROOT / "config"
OPENCODE_DIR = PILOT_ROOT / ".opencode"
SCRIPTS_DIR = PILOT_ROOT / "scripts"
RUNS_DIR = Path(os.environ.get("CLOUD_CONTROL_RUNS_DIR", str(PILOT_ROOT / "runs")))
SCRATCH_ROOT = Path(os.environ.get("CLOUD_CONTROL_SCRATCH", "/tmp/opencode" if Path("/tmp/opencode").is_dir() else tempfile.gettempdir()))

HOME = Path.home()
OPENCODE_BIN = HOME / ".opencode" / "bin" / "opencode"
LOCAL_KEY_PATH = HOME / ".local" / "share" / "bifrost-local" / "app-keys" / "opencode-local-llama.key"
LOCAL_MODEL_BIN = HOME / ".local" / "bin" / "local-model"
LOCAL_ADMIT_BIN = HOME / ".local" / "bin" / "gatekeeper-client"
LOCAL_MODEL_STATE = HOME / ".local" / "state" / "local-model" / "dsh-models.json"
OPENCODE_DATA_HOME = HOME / ".local" / "share"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"hy-{stamp}-{secrets.token_hex(3)}"


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def write_json_private(path: Path, data: object, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{secrets.token_hex(3)}")
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def write_text_private(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}-{secrets.token_hex(3)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def read_json(path: Path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def latest_run_dir() -> Path | None:
    if not RUNS_DIR.is_dir():
        return None
    candidates = [p for p in RUNS_DIR.iterdir() if p.is_dir() and (p / "run.json").is_file()]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p / "run.json").stat().st_mtime)


def resolve_run_dir(run_id: str | None) -> Path:
    if run_id:
        if run_id == "latest":
            d = latest_run_dir()
            if d is None:
                raise FileNotFoundError("no pilot runs found")
            return d
        if "/" in run_id or run_id in (".", ".."):
            raise ValueError("invalid run id")
        d = RUNS_DIR / run_id
        if not (d / "run.json").is_file():
            raise FileNotFoundError(f"run not found: {run_id}")
        return d
    env = os.environ.get("CLOUD_CONTROL_RUN_ID")
    if env:
        d = RUNS_DIR / env
        if (d / "run.json").is_file():
            return d
    d = latest_run_dir()
    if d is None:
        raise FileNotFoundError("no pilot runs found")
    return d
