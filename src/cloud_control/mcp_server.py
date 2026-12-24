from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

from . import controller, paths

TOOLS = [
    {
        "name": "status",
        "description": "Read the sanitized Cloud Control ledger and budget summary for this run.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "add_task",
        "description": "Add a bounded task to the local ledger from the user's request (cloud planner). Use small concrete tasks and deterministic acceptance commands.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "minLength": 1, "maxLength": 1200},
                "acceptance": {"type": "string", "minLength": 1, "maxLength": 1200},
                "role": {"type": "string", "enum": ["qwen4-worker", "deepseek-reviewer", "nemochonk-reviewer"]},
                "kind": {"type": "string", "enum": ["work", "review"]},
                "commands": {"type": "array", "maxItems": 5, "items": {"type": "string", "maxLength": 500}},
                "dependencies": {"type": "array", "maxItems": 5, "items": {"type": "string"}}
            },
            "required": ["goal", "acceptance"],
            "additionalProperties": False,
        },
    },
    {
        "name": "delegate",
        "description": "Delegate one queued task to its assigned local worker and receive only a validated bounded report.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,32}$"}},
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "check",
        "description": "Run the deterministic acceptance check for a task in review and record local evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,32}$"}},
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "close",
        "description": "Close a task only after a validated report and a passing acceptance check evidence exist.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,32}$"}},
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
]


def _run_dir() -> Path:
    env_dir = __import__("os").environ.get("CLOUD_CONTROL_RUN_DIR")
    if not env_dir:
        raise ValueError("run_dir_missing")
    p = Path(env_dir)
    if not (p / "run.json").is_file():
        raise ValueError("run_dir_invalid")
    return p


def _call_tool(name: str, arguments: dict) -> dict:
    if name.startswith("cloud_control_"):
        name = name[len("cloud_control_"):]
    if name not in {"status", "add_task", "delegate", "check", "close"}:
        return {"ok": False, "error": "unknown_tool"}
    run_dir = _run_dir()
    try:
        if name == "status":
            return controller.status_for_cloud(run_dir)
        if name == "add_task":
            return controller.add_task_from_cloud(run_dir, arguments)
        task_id = arguments.get("task_id") if isinstance(arguments, dict) else None
        if not isinstance(task_id, str) or not task_id or len(task_id) > 32:
            return {"ok": False, "error": "invalid_task_id"}
        if name == "delegate":
            return controller.delegate_task(run_dir, task_id)
        if name == "check":
            return controller.check_task(run_dir, task_id)
        if name == "close":
            return controller.close_task(run_dir, task_id)
    except Exception:
        try:
            log = run_dir / "logs" / "mcp-errors.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(traceback.format_exc()[-4000:] + "\n")
        except Exception:
            pass
        return {"ok": False, "error": "internal_error"}
    return {"ok": False, "error": "unknown_tool"}


def _write(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            _write(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion") or "2024-11-05",
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "cloud_control", "version": "0.1.0"},
                    },
                }
            )
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            _write({"jsonrpc": "2.0", "id": msg_id, "result": {}})
        elif method == "tools/list":
            _write({"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            name = params.get("name")
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            result = _call_tool(str(name), args)
            _write(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, separators=(",", ":"))}],
                        "isError": False,
                    },
                }
            )
        elif msg_id is not None:
            _write({"jsonrpc": "2.0", "id": msg_id, "result": {}})
    return 0
