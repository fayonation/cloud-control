"""Trusted policy engine (secondary advisory layer; the sandbox is the boundary)."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass

from .config import load_toml
from .paths import LabPaths, is_within


@dataclass(frozen=True)
class Decision:
    verdict: str
    category: str
    reason: str
    boundary: str = "policy"


class Policy:
    def __init__(self, paths: LabPaths) -> None:
        self.paths = paths
        self.config = load_toml(paths.policy / "policy.toml")
        self.audit_path = paths.runtime / "policy-audit.jsonl"

    def decide(self, action: str, target: str = "", argv: list[str] | None = None, workspace: str | None = None) -> Decision:
        argv = argv or []
        rules = self.config.get("policy", {})
        protected = rules.get("protected_paths", [])
        denied = set(rules.get("denied_actions", []))
        read_only = set(rules.get("git_read_only", []))
        if target and any(is_within(target, p) for p in protected):
            result = Decision("deny", action, "protected path")
        elif action in ("write", "delete") and workspace and not is_within(target, workspace):
            result = Decision("deny", action, "outside workspace", "sandbox")
        elif action == "git" and (not argv or argv[0] not in read_only):
            result = Decision("deny", action, "git write operation")
        elif action in denied:
            result = Decision("deny", action, "denied category")
        elif action == "delete" and len(argv) > int(rules.get("bulk_delete_max", 50)):
            result = Decision("deny", action, "bulk deletion")
        else:
            result = Decision("allow", action, "allowed")
        self.record(action, target, argv, result)
        return result

    def record(self, action: str, target: str, argv: list[str], result: Decision) -> None:
        entry = {"time": time.time(), "action": action, "target": target, "argv": argv, "decision": result.__dict__}
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, sort_keys=True) + "\n")