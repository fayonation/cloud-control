from __future__ import annotations

import json
import shutil
from pathlib import Path

from .paths import (
    CONFIG_DIR,
    HOME,
    LOCAL_KEY_PATH,
    OPENCODE_DIR,
    PILOT_ROOT,
    SCRIPTS_DIR,
    ensure_private_dir,
    read_json,
    write_json_private,
)


def load_roles() -> dict:
    return read_json(CONFIG_DIR / "roles.json", {})


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    try:
        dst.chmod(0o600)
    except OSError:
        pass


def build_xdg_config(
    xdg_root: Path,
    run_dir: Path,
    run_id: str,
    target: Path,
    session_role: str,
    orchestrator: str = "mimo",
    sandbox: bool = False,
) -> Path:
    """Build a per-run XDG config tree with pilot agents/plugin and no secrets.

    session_role: cloud | worker | reviewer
    Returns path to opencode config directory (to use as XDG_CONFIG_HOME/opencode).
    """
    xdg_root = Path(xdg_root)
    cfg_dir = ensure_private_dir(xdg_root / "opencode")
    agents_dir = ensure_private_dir(cfg_dir / "agents")
    plugins_dir = ensure_private_dir(cfg_dir / "plugins")
    for src in sorted((OPENCODE_DIR / "agents").glob("*.md")):
        _copy_file(src, agents_dir / src.name)
    plugin_src = OPENCODE_DIR / "plugins" / "hybrid-guard.ts"
    if plugin_src.exists():
        _copy_file(plugin_src, plugins_dir / plugin_src.name)

    roles = load_roles()
    key_path = "/run/hybrid/local.key" if sandbox else str(LOCAL_KEY_PATH)
    config = {
        "$schema": "https://opencode.ai/config.json",
        "compaction": {"auto": False, "background": False},
        "experimental": {"todo": False, "subagent_depth": 1},
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "providers": {
            "bifrost-local": {
                "name": "Bifrost local (workstation models)",
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {
                    "baseURL": "http://127.0.0.1:18078/v1",
                    "headerTimeout": 900000,
                    "apiKey": "{file:" + key_path + "}",
                },
                "headers": {"x-bf-passthrough-extra-params": "true"},
                "models": {
                    "bifrost--qwen4-35b-a3b-ud-q4-k-xl": {
                        "modelID": "bifrost--qwen4-35b-a3b-ud-q4-k-xl",
                        "name": "Bifrost local Qwen4 worker (resident-bound)",
                        "limit": {"context": 262144, "output": 16384},
                    },
                    "bifrost--deepseek-v4.1-flash-1214-xolotl-fast": {
                        "modelID": "bifrost--deepseek-v4.1-flash-1214-xolotl-fast",
                        "name": "Bifrost local DeepSeek reviewer (resident-bound)",
                        "limit": {"context": 262144, "output": 16384},
                    },
                    "bifrost": {
                        "modelID": "bifrost",
                        "name": "Bifrost local primary resident",
                        "limit": {"context": 262144, "output": 16384},
                    },
                },
            }
        },
    }
    roles = load_roles()
    if session_role == "cloud":
        orch = (roles.get("cloud") or {}).get(orchestrator) or {}
        config["default_agent"] = orch.get("agent") or "hybrid-mimo"
        config["model"] = orch.get("route") or "opencode-go/mimo-v2.6-flash"
        config["mcp"] = {
            "servers": {
                "hybrid": {
                    "type": "local",
                    "command": ["/usr/bin/python3", "-B", str(SCRIPTS_DIR / "hybrid_mcp.py")],
                    "cwd": str(PILOT_ROOT),
                    "codemode": False,
                    "environment": {
                        "HYBRID_RUN_ID": run_id,
                        "HYBRID_RUN_DIR": str(run_dir),
                        "HYBRID_TARGET": str(target),
                        "HYBRID_PILOT_ROOT": str(PILOT_ROOT),
                        "HYBRID_SESSION_ROLE": "cloud",
                    },
                }
            }
        }
    else:
        config["mcp"] = {"servers": {}}
        if session_role == "worker":
            config["default_agent"] = "qwen4-worker"
            config["model"] = "bifrost-local/bifrost--qwen4-35b-a3b-ud-q4-k-xl"
        else:
            config["default_agent"] = "deepseek-reviewer"
            config["model"] = "bifrost-local/bifrost--deepseek-v4.1-flash-1214-xolotl-fast"
    write_json_private(cfg_dir / "opencode.json", config, 0o600)
    return cfg_dir


def parse_opencode_output(text: str) -> dict:
    """Parse opencode run --format json output for usage, session ids and final text.

    Observed V2 format emits step_start/step_finish/tool_use/text events with
    `part` payloads. We sum step_finish token counters (one per API step), read
    only top-level assistant text events (never tool output/reasoning), and
    collect session ids. Returns only safe counters/ids/final text.
    """
    usage = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
        "cost_usd": None,
        "usage_status": "unavailable",
    }
    session_ids: list[str] = []
    text_events: list[tuple[str, int, str]] = []
    cost_sum = 0.0
    saw_usage = False
    saw_cost = False

    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        sid = ev.get("sessionID") or ev.get("session_id")
        if isinstance(sid, str) and sid.startswith("ses_") and sid not in session_ids:
            session_ids.append(sid)
        etype = ev.get("type")
        part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
        if etype == "step_finish":
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                saw_usage = True
                inp = tokens.get("input")
                out = tokens.get("output")
                reason = tokens.get("reasoning")
                cache = tokens.get("cache")
                cache_read = tokens.get("cached_input_tokens", tokens.get("cache_read_input_tokens"))
                if isinstance(cache, dict):
                    cache_read = cache.get("read", cache.get("read_tokens", cache_read))
                total = tokens.get("total", tokens.get("total_tokens"))
                if isinstance(inp, (int, float)):
                    usage["input_tokens"] += int(inp)
                if isinstance(out, (int, float)):
                    usage["output_tokens"] += int(out)
                if isinstance(reason, (int, float)):
                    usage["reasoning_tokens"] += int(reason)
                if isinstance(cache_read, (int, float)):
                    usage["cached_input_tokens"] += int(cache_read)
                if isinstance(total, (int, float)):
                    usage["total_tokens"] += int(total)
            cost = part.get("cost")
            if isinstance(cost, (int, float)) and cost >= 0:
                saw_cost = True
                cost_sum += float(cost)
        if etype == "text" and part.get("type") == "text" and isinstance(part.get("text"), str):
            mid = part.get("messageID") or part.get("messageId") or ""
            text_events.append((str(mid), len(text_events), part["text"]))
    if not usage["total_tokens"] and saw_usage:
        usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
    if saw_cost and cost_sum > 0:
        usage["cost_usd"] = round(cost_sum, 6)
    if saw_usage:
        usage["usage_status"] = "estimated"
    final_text = ""
    if text_events:
        last_mid = text_events[-1][0]
        if last_mid:
            final_text = "\n".join(t for (mid, _, t) in text_events if mid == last_mid and t.strip()).strip()
        else:
            final_text = text_events[-1][2].strip()
    return {
        "usage": usage,
        "session_ids": session_ids,
        "server_session_id": None,
        "text": final_text,
    }

def read_opencode_db_text(data_home: Path, session_ids: list[str]) -> str:
    """Read assistant text parts from an isolated OpenCode SQLite database."""
    import sqlite3

    db = Path(data_home) / "opencode" / "opencode.db"
    if not db.is_file() or not session_ids:
        return ""
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        cur = con.cursor()
        texts: list[str] = []
        for sid in session_ids:
            rows = cur.execute(
                "select p.message_id, p.data from session_part p join session_message m on m.id=p.message_id "
                "where p.session_id=? and m.type='assistant' and p.type='text' "
                "order by m.seq desc, p.ordinal asc",
                (sid,),
            ).fetchall()
            if not rows:
                continue
            latest_msg = rows[0][0]
            for mid, data in rows:
                if mid != latest_msg:
                    continue
                try:
                    obj = json.loads(data)
                except Exception:
                    continue
                val = obj.get("text") if isinstance(obj, dict) else None
                if isinstance(val, str) and val.strip():
                    texts.append(val)
            if texts:
                break
        con.close()
        return "\n".join(texts).strip()
    except Exception:
        return ""
