"""OpenCode adapter. Isolated HOME/XDG; version and schema are detected, not assumed."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass

from ..config import LabConfig
from ..paths import LabPaths

V2_KEYS = ("agents", "permissions", "shell")
LEGACY_KEYS = ("agent", "permission", "bash")


@dataclass
class HarnessStatus:
    name: str
    binary: str | None
    version: str = ""
    schema: str = ""
    flags_verified: bool = False
    detail: str = ""


class OpenCodeAdapter:
    def __init__(self, paths: LabPaths, config: LabConfig) -> None:
        self.paths = paths
        self.config = config

    def detect(self) -> HarnessStatus:
        binary = shutil.which(str(self.config.get("harnesses.binary", "opencode")))
        if not binary:
            return HarnessStatus("opencode", None, detail="not on PATH")
        with tempfile.TemporaryDirectory(prefix="ns-opencode-") as home:
            env = dict(os.environ)
            env.update(HOME=home, XDG_DATA_HOME=home + "/data", XDG_CONFIG_HOME=home + "/config", XDG_CACHE_HOME=home + "/cache")
            done = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30, env=env, check=False)
        version = (done.stdout or done.stderr).strip().splitlines()[-1] if (done.stdout or done.stderr).strip() else ""
        return HarnessStatus(
            "opencode",
            binary,
            version=version,
            schema="v2" if version.startswith("v2") else "legacy",
            flags_verified=bool(self.config.get("opencode.flags_verified")),
            detail="isolated HOME probe",
        )

    def validate_schema(self, config_path: str) -> str:
        with open(config_path, encoding="utf-8") as stream:
            data = json.load(stream)
        if any(key in data for key in V2_KEYS):
            return "v2"
        if any(key in data for key in LEGACY_KEYS):
            return "legacy"
        return "unknown"

    def command(self, task, workspace: str, env: dict[str, str]) -> list[str]:
        if self.config.get("opencode.flags_verified") is not True:
            raise RuntimeError("opencode flags unverified; refusing to run")
        template = list(self.config.get("opencode.command") or ["opencode", "run"])
        model_flag = str(self.config.get("opencode.model_flag", "--model"))
        return template + [model_flag, str(self.config.get("harnesses.model", "deepseek")), task.title]
