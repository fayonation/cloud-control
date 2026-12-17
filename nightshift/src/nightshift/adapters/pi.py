"""Pi adapter. Pi has no OS sandbox: the whole process is isolated."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass

from ..config import LabConfig
from ..paths import LabPaths
from ..ai_runtime import IsolatedPi


@dataclass
class PiStatus:
    binary: str | None
    version: str = ""
    agent_dir: str = ""
    flags_verified: bool = False
    detail: str = ""


class PiAdapter:
    def __init__(self, paths: LabPaths, config: LabConfig, run_id: str = '') -> None:
        self.paths = paths
        self.config = config
        self.isolated = IsolatedPi(paths, config, run_id)

    def detect(self) -> PiStatus:
        binary = shutil.which(str(self.config.get("harnesses.binary", "pi")))
        if not binary:
            return PiStatus(None, detail="not on PATH")
        with tempfile.TemporaryDirectory(prefix="ns-pi-") as home:
            env = dict(os.environ)
            env.update(HOME=home, PI_CODING_AGENT_DIR=home + "/agent")
            done = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30, env=env, check=False)
        version = (done.stdout or done.stderr).strip().splitlines()[-1] if (done.stdout or done.stderr).strip() else ""
        return PiStatus(
            binary,
            version=version,
            agent_dir=str(self.config.get("pi.agent_dir", "")),
            flags_verified=bool(self.config.get("pi.flags_verified")),
            detail="isolated PI_CODING_AGENT_DIR probe",
        )

    def command(self, task, workspace: str, env: dict[str, str]) -> list[str]:
        if self.config.get("pi.flags_verified") is not True:
            raise RuntimeError("pi flags unverified; refusing to run")
        template = list(self.config.get("pi.command") or ["pi", "-p"])
        model_flag = str(self.config.get("pi.model_flag", "--model"))
        return template + [model_flag, str(self.config.get("harnesses.model", "deepseek")), task.title]
    def execute(self, sandbox, backend, task, workspace: str, timeout: int = 3600):
        return self.isolated.execute(sandbox, backend, task, workspace, timeout=timeout)
