from __future__ import annotations

import json
import os
from pathlib import Path

from .paths import ensure_private_dir, now_iso, write_json_private, write_text_private

_DROP_KEYS = {
    "prompt",
    "content",
    "text",
    "raw",
    "stdout",
    "stderr",
    "report",
    "headers",
    "authorization",
    "api_key",
    "secret",
    "password",
    "cookie",
}


def _clean(value):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in _DROP_KEYS:
                continue
            out[k] = _clean(v)
        return out
    if isinstance(value, list):
        return [_clean(v) for v in value[:100]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and len(value) > 500:
            return value[:500] + "…"
        return value
    return str(value)


def append_metric(run_dir: Path, event: dict) -> None:
    ensure_private_dir(run_dir)
    path = run_dir / "metrics.jsonl"
    record = {"ts": now_iso()}
    record.update(event)
    record = _clean(record)
    line = json.dumps(record, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


def _empty_usage() -> dict:
    return {
        "logical_tasks": 0,
        "requests": 0,
        "retry_attempts": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
        "cost_usd": None,
        "estimated_usd": None,
        "usage_status": "unavailable",
        "duration_s": 0.0,
    }


def merge_usage(current: dict | None, incoming: dict) -> dict:
    out = dict(current or {})
    for key, val in incoming.items():
        if key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "total_tokens", "logical_tasks", "requests", "retry_attempts"):
            out[key] = int(out.get(key) or 0) + int(val or 0)
        elif key in ("cost_usd", "duration_s"):
            if val is not None:
                out[key] = float(out.get(key) or 0.0) + float(val)
        elif key == "estimated_usd":
            if val is not None:
                out[key] = float(out.get(key) or 0.0) + float(val)
        else:
            out[key] = val
    return out


def aggregate_from_metrics(run_dir: Path) -> dict:
    per_model: dict[str, dict] = {}
    path = run_dir / "metrics.jsonl"
    if not path.exists():
        return {"cloud": {}, "local": {}, "other": {}}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get("event") not in ("cloud_run_end", "worker_end"):
            continue
        scope = "cloud" if ev.get("event") == "cloud_run_end" else "local"
        key = str(ev.get("role") or ev.get("model") or "unknown")
        bucket = per_model.setdefault(f"{scope}:{key}", _empty_usage())
        usage = ev.get("usage") or {}
        for field in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens", "total_tokens"):
            bucket[field] = int(bucket.get(field) or 0) + int(usage.get(field) or 0)
        if usage.get("cost_usd") is not None:
            bucket["cost_usd"] = float(bucket.get("cost_usd") or 0) + float(usage["cost_usd"])
            bucket["usage_status"] = "estimated"
        elif usage.get("usage_status"):
            bucket["usage_status"] = usage["usage_status"]
        bucket["requests"] = int(bucket.get("requests") or 0) + int(ev.get("requests") or usage.get("requests") or 0)
        bucket["logical_tasks"] = int(bucket.get("logical_tasks") or 0) + int(ev.get("logical_tasks") or 0)
        bucket["duration_s"] = float(bucket.get("duration_s") or 0) + float(ev.get("duration_s") or 0)
    out = {"cloud": {}, "local": {}, "other": {}}
    for full_key, bucket in per_model.items():
        scope, key = full_key.split(":", 1)
        out[scope][key] = bucket
    return out


def build_summary(run_dir: Path, run_meta: dict, ledger: dict, budget_result: dict) -> dict:
    tasks = list((ledger.get("tasks") or {}).values())
    states: dict[str, int] = {}
    for task in tasks:
        states[task.get("state", "unknown")] = states.get(task.get("state", "unknown"), 0) + 1
    usage = run_meta.get("usage") or aggregate_from_metrics(run_dir)
    cloud = (usage.get("cloud") or {}).get("orchestrator") or {}
    qwen = (usage.get("local") or {}).get("qwen4-worker") or {}
    deepseek = (usage.get("local") or {}).get("deepseek-reviewer") or {}
    other = [v for k, v in (usage.get("local") or {}).items() if k not in ("qwen4-worker", "deepseek-reviewer")]
    completed = states.get("completed", 0)
    report_stats = {"validated": 0, "rejected": 0, "avg_chars": 0, "max_chars": 0, "avg_approx_tokens": 0}
    report_chars: list[int] = []
    model_switches = 0
    switch_duration = 0.0
    try:
        for line in (run_dir / "metrics.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("event") == "model_switch":
                model_switches += 1
                switch_duration += float(ev.get("duration_s") or 0.0)
            elif ev.get("event") == "report_validated":
                report_stats["validated"] += 1
                report_chars.append(int(ev.get("report_chars") or 0))
            elif ev.get("event") == "report_rejected":
                report_stats["rejected"] += 1
    except OSError:
        pass
    if report_chars:
        report_stats["avg_chars"] = round(sum(report_chars) / len(report_chars), 1)
        report_stats["max_chars"] = max(report_chars)
        report_stats["avg_approx_tokens"] = round(report_stats["avg_chars"] / 4, 1)
    verified_tasks = sum(1 for t in tasks if t.get("state") == "completed")
    cloud_requests = budget_result.get("checks", {}).get("cloud_attempts", {}).get("used", 0)
    cloud_cost = cloud.get("cost_usd")
    cost_per_task = None
    if verified_tasks > 0 and isinstance(cloud_cost, (int, float)):
        cost_per_task = round(cloud_cost / verified_tasks, 6)
    summary = {
        "run_id": run_meta.get("run_id"),
        "status": run_meta.get("status"),
        "created_at": run_meta.get("created_at"),
        "updated_at": now_iso(),
        "orchestrator": run_meta.get("orchestrator"),
        "model_switches": model_switches,
        "model_switch_duration_s": round(switch_duration, 2),
        "report_stats": report_stats,
        "target_path": run_meta.get("target_path"),
        "caps": run_meta.get("caps"),
        "budget": budget_result,
        "tasks": {
            "total": len(tasks),
            "states": states,
            "verified_completed": verified_tasks,
            "rows": [
                {
                    "task_id": t["id"],
                    "role": t["role"],
                    "state": t["state"],
                    "attempts": t.get("attempts", 0),
                    "retry_count": t.get("retry_count", 0),
                    "report_ref": t.get("report_ref"),
                    "evidence_refs": t.get("evidence_refs", []),
                    "blocker": t.get("blocker"),
                }
                for t in tasks
            ],
        },
        "metrics": {
            "cloud": {
                "provider": "opencode-go",
                "model": (run_meta.get("orchestrator") or {}).get("route"),
                "requests_observed": cloud_requests,
                "usage": cloud,
            },
            "local": {"qwen4-worker": qwen, "deepseek-reviewer": deepseek},
            "other": other,
            "cloud_usage_per_verified_task": cost_per_task if cost_per_task is not None else "undefined" if verified_tasks == 0 else "unavailable",
        },
        "limitations": [
            "Cloud mid-run HTTP interception is limited to the pilot guard hooks; verify provider transport in metrics.",
            "Local token totals contain no cloud charge; electricity/opportunity cost is unmeasured.",
            "Automated temporal video review is not_verified; manual review fallback applies.",
        ],
    }
    write_json_private(run_dir / "summary.json", summary)
    md = render_summary_md(summary)
    write_text_private(run_dir / "summary.md", md)
    return summary


def render_summary_md(summary: dict) -> str:
    m = summary["metrics"]
    cloud = m["cloud"]["usage"] or {}
    local = m["local"]
    budget = summary["budget"]["checks"]
    lines = [
        f"# Hybrid Agent Lab run {summary['run_id']}",
        "",
        f"- Status: **{summary['status']}**",
        f"- Orchestrator: `{summary.get('orchestrator', {}).get('route')}`",
        f"- Target: `{summary.get('target_path')}` (local only)",
        f"- Tasks: {summary['tasks']['total']} total, completed {summary['tasks']['verified_completed']}",
        "",
        "## Budget",
        "",
        "| Control | Used | Cap | Status |",
        "|---|---:|---:|---|",
    ]
    for name, item in budget.items():
        used = item.get("used")
        used_txt = "unavailable" if used is None else used
        lines.append(f"| {name} | {used_txt} | {item.get('cap')} | {item.get('status')} |")
    lines += [
        "",
        "## Metrics",
        "",
        "| Metric | Cloud orchestrator | Local Qwen4 | Local DeepSeek | Other / total |",
        "|---|---|---|---|---|",
        f"| Requests / retry attempts | {m['cloud']['requests_observed']} / 0 | {local.get('qwen4-worker', {}).get('requests', 0)} | {local.get('deepseek-reviewer', {}).get('requests', 0)} | unavailable |",
        f"| Input / cached input / output tokens | {cloud.get('input_tokens', 0)} / {cloud.get('cached_input_tokens', 0)} / {cloud.get('output_tokens', 0)} | {local.get('qwen4-worker', {}).get('input_tokens', 'unavailable')} / {local.get('qwen4-worker', {}).get('cached_input_tokens', 'unavailable')} / {local.get('qwen4-worker', {}).get('output_tokens', 'unavailable')} | {local.get('deepseek-reviewer', {}).get('input_tokens', 'unavailable')} / {local.get('deepseek-reviewer', {}).get('cached_input_tokens', 'unavailable')} / {local.get('deepseek-reviewer', {}).get('output_tokens', 'unavailable')} | unavailable |",
        f"| Reasoning tokens (if exposed) | {cloud.get('reasoning_tokens', 0)} | {local.get('qwen4-worker', {}).get('reasoning_tokens', 'unavailable')} | {local.get('deepseek-reviewer', {}).get('reasoning_tokens', 'unavailable')} | unavailable |",
        f"| Wall time / model switches | {round(cloud.get('duration_s', 0) or 0, 1)}s / {summary.get('model_switches', 0)} ({summary.get('model_switch_duration_s', 0)}s switch) | - | - | - |",
        f"| Estimated allowance debit | {cloud.get('cost_usd', 'unavailable')} | N/A | N/A | |",
        f"| Usage per verified task | {m['cloud_usage_per_verified_task']} | N/A | N/A | |",
        "",
        "## Reports",
        "",
        f"- Validated reports: **{summary.get('report_stats', {}).get('validated', 0)}** · rejected: **{summary.get('report_stats', {}).get('rejected', 0)}** · avg size: **{summary.get('report_stats', {}).get('avg_chars', 0)} chars (~{summary.get('report_stats', {}).get('avg_approx_tokens', 0)} tokens)** · max: **{summary.get('report_stats', {}).get('max_chars', 0)} chars**",
        "",
        "## Tasks",
        "",
        "| Task | Role | State | Attempts | Report | Evidence |",
        "|---|---|---|---:|---|---|",
    ]
    for row in summary["tasks"]["rows"]:
        lines.append(
            f"| {row['task_id']} | {row['role']} | {row['state']} | {row['attempts']} | {row.get('report_ref') or '-'} | {', '.join(row.get('evidence_refs') or []) or '-'} |"
        )
    lines += ["", "## Limitations", ""] + [f"- {x}" for x in summary.get("limitations", [])] + [""]
    return "\n".join(lines)
