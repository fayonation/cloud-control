"""Hats orchestrator adapter. Auto-commit and unsafe integrations are refused."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass

from ..config import LabConfig
from ..paths import LabPaths


@dataclass
class OrchestratorStatus:
    name: str
    binary: str | None
    version: str = ""
    flags_verified: bool = False
    detail: str = ""


class HatsOrchestrator:
    def __init__(self, paths: LabPaths, config: LabConfig) -> None:
        self.paths = paths
        self.config = config

    def detect(self) -> OrchestratorStatus:
        binary = shutil.which(str(self.config.get("orchestrators.binary", "hats")))
        if not binary:
            return OrchestratorStatus("hats", None, detail="not on PATH")
        done = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30, check=False)
        version = (done.stdout or done.stderr).strip().splitlines()[-1] if (done.stdout or done.stderr).strip() else ""
        return OrchestratorStatus(
            "hats",
            binary,
            version=version,
            flags_verified=bool(self.config.get("orchestrators.hats.flags_verified")),
            detail="version probe",
        )

    def command(self, task, workspace: str, env: dict[str, str]) -> list[str]:
        if self.config.get("orchestrators.hats.auto_commit"):
            raise RuntimeError("hats auto-commit must be disabled")
        if not self.config.get("orchestrators.hats.flags_verified"):
            raise RuntimeError("hats flags unverified; refusing to run")
        template = list(self.config.get("orchestrators.hats.command") or ["hats", "run"])
        return template + [task.title]

    def run(self, task, workspace: str, env: dict[str, str]) -> dict:
        done = subprocess.run(
            self.command(task, workspace, env),
            capture_output=True,
            text=True,
            timeout=3600,
            cwd=workspace,
            env=env,
            check=False,
        )
        return {
            "status": "done" if done.returncode == 0 else "failed",
            "exit_code": done.returncode,
            "output": (done.stdout + done.stderr)[-4000:],
            "signature": f"hats:{done.returncode}",
        }