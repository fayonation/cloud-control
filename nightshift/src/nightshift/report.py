"""Controller-generated morning report. Short by design; full logs stay on disk."""

from __future__ import annotations

import json
import time

from .paths import LabPaths, atomic_write

STATUSES = ("complete", "partial", "blocked", "timed_out", "safety_failed")


def build_report(
    run_id: str,
    tasks: list,
    checkpoints: dict | None,
    journal: list[dict],
    metrics: dict,
    safety: dict,
    fingerprints: dict,
    cleanup: dict,
    visual: dict,
) -> dict:
    statuses = [task.status for task in tasks]
    if safety.get("breach"):
        status = "safety_failed"
    elif tasks and all(status == "passed" for status in statuses) and visual.get("status") != "visual_review_pending":
        status = "complete" if fingerprints.get("matched") is True else "blocked"
    elif any(status == "blocked" for status in statuses):
        status = "blocked"
    elif metrics.get("deadline_reached"):
        status = "timed_out"
    else:
        status = "partial"
    return {
        "run_id": run_id,
        "status": status,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "tasks": [
            {
                "id": task.id,
                "title": task.title,
                "status": task.status,
                "attempts": task.attempts,
                "note": getattr(task, "note", ""),
                "alternatives": getattr(task, "alternatives", 0),
                "evidence": task.evidence,
            }
            for task in tasks
        ],
        "completed": [task.id for task in tasks if task.status == "passed"],
        "blocked": [task.id for task in tasks if task.status == "blocked"],
        "remaining": [task.id for task in tasks if task.status not in ("passed", "blocked")],
        "checkpoint": checkpoints,
        "visual": visual,
        "metrics": metrics,
        "safety": safety,
        "fingerprints": fingerprints,
        "cleanup": cleanup,
        "recent_events": journal[-20:],
        "note": "Never complete when a required visual or functional check is missing.",
    }


def write_report(paths: LabPaths, run_id: str, report: dict) -> tuple[str, str]:
    out = paths.run(run_id)
    json_path = out / "report.json"
    md_path = out / "report.md"
    atomic_write(json_path, json.dumps(report, indent=2, sort_keys=True))
    lines = [
        f"# Nightshift report — {run_id}",
        "",
        f"**Status:** `{report['status']}`",
        "",
        f"- completed: {', '.join(report['completed']) or 'none'}",
        f"- blocked: {', '.join(report['blocked']) or 'none'}",
        f"- remaining: {', '.join(report['remaining']) or 'none'}",
        f"- visual: `{report['visual'].get('status')}`",
        f"- safety breach: {report['safety'].get('breach')}",
        f"- original fingerprints matched: {report['fingerprints'].get('matched')}",
        "",
        *[f"- {t['id']}: {t['note'][:400]}" for t in report["tasks"] if t.get("note")],
        "Full logs and evidence stay in the run directory. Nothing was committed, pushed or deployed.",
    ]
    atomic_write(md_path, "\n".join(lines) + "\n")
    return str(md_path), str(json_path)