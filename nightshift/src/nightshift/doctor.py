"""Preflight probes for the nightshift lab.

Only disposable fixtures and a diagnostic report. No saved result authorizes
a job. With --runtime, also prove cgroup limits in a transient user scope.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import load_models, resolve_endpoint
from .paths import LabPaths, atomic_write, sha256_file
from .sandbox import Sandbox
from .media import DEFAULT_OUTPUT_ROOT as DEFAULT_MEDIA_ROOT

EXIT_VERIFIED = 0
EXIT_BLOCKED = 2
EXIT_UNVERIFIED = 3
RUNTIME_NAMES = ("podman", "docker", "crun", "runc", "bwrap", "qemu-system-x86_64", "virsh", "VBoxManage")
HARNESS_PATHS = {
    'opencode': ('.opencode/bin/opencode', '.local/bin/opencode'),
    'pi': ('.local/bin/pi', '.pi/agent/bin/pi'),
}
HOST_CONFIG_FILES = (
    ".config/opencode/opencode.json",
    ".pi/agent/models.json",
    ".config/local-models/models.json",
    ".local/share/bifrost-local/config.json",
)


def _run(argv: list[str], timeout: int = 15, env=None) -> tuple[int, str]:
    try:
        done = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False, env=env
        )
        return done.returncode, (done.stdout + done.stderr).strip()
    except (OSError, subprocess.SubprocessError) as error:
        return 127, str(error)


def _which(name: str) -> str | None:
    return shutil.which(name)


@dataclass
class Probe:
    name: str
    status: str  # ok | missing | unverified | blocked
    detail: str = ""
    evidence: dict = field(default_factory=dict)


class Doctor:
    """Collects capability evidence and decides whether isolation is verified."""

    def __init__(self, paths: LabPaths) -> None:
        self.paths = paths
        self.probes: list[Probe] = []

    def probe(self, name: str, status: str, detail: str = "", **evidence) -> Probe:
        item = Probe(name=name, status=status, detail=detail, evidence=evidence)
        self.probes.append(item)
        return item

    def run(self, *, runtime=False) -> dict:
        self.probes.clear()
        self._probe_runtimes()
        self._probe_namespaces()
        self._probe_resources()
        self._probe_inference()
        self._probe_harnesses()
        self._probe_browser()
        self._probe_host_config()
        self._probe_canary(runtime)
        isolation = self._isolation_verdict()
        limits_ok = any(p.name == 'worker-limits' and p.status == 'ok' for p in self.probes)
        self._probe_ai_fresh(runtime and isolation == 'verified' and limits_ok)
        verdict = 'unverified' if runtime and isolation == 'verified' and not limits_ok else isolation
        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "host": f"{platform.system()} {platform.release()}",
            "python": platform.python_version(),
            "inside_dsh_sandbox": self._inside_sandbox(),
            "isolation": isolation,
            'worker_limits': 'verified' if limits_ok else 'unverified',
            'ai_submission': getattr(self, '_ai_status', 'blocked'),
            'ai_detail': getattr(self, '_ai_detail', 'not checked'),
            "exit_code": {
                "verified": EXIT_VERIFIED,
                "blocked": EXIT_BLOCKED,
                "unverified": EXIT_UNVERIFIED,
            }[verdict],
            "probes": [p.__dict__ for p in self.probes],
        }
        self.paths.ensure()
        atomic_write(
            self.paths.runtime / "doctor.json",
            json.dumps(report, indent=2, sort_keys=True),
        )
        return report

    def _inside_sandbox(self) -> bool:
        return bool(os.environ.get("DSH_SESSION_ID")) or os.path.exists("/.dockerenv")

    def _probe_runtimes(self) -> None:
        for name in RUNTIME_NAMES:
            found = _which(name)
            if not found:
                self.probe(name, "missing", "not on PATH")
                continue
            code, out = _run([found, "--version"])
            self.probe(name, "ok" if code == 0 else "unverified", out.splitlines()[0] if out else "", path=found)

    def _probe_namespaces(self) -> None:
        for key in ("kernel.unprivileged_userns_clone", "user.max_user_namespaces"):
            try:
                value = Path("/proc/sys/" + key.replace(".", "/")).read_text().strip()
            except OSError:
                value = "unreadable"
            self.probe(key, "ok", value)
        code, out = _run(["unshare", "-U", "true"])
        self.probe("unshare-userns", "ok" if code == 0 else "blocked", out[-200:])

    def _probe_resources(self) -> None:
        mem = {}
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, _, value = line.partition(":")
                if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                    mem[key] = int(value.split()[0]) // 1024
        except (OSError, ValueError, IndexError):
            mem = {"error": "unreadable"}
        self.probe("memory", "ok" if mem.get("MemAvailable") else "unverified", **mem)
        self.probe("cpus", "ok", str(os.cpu_count()))
        usage = shutil.disk_usage(self.paths.root)
        self.probe("disk", "ok", f"{usage.free // 2**30}GiB", free_bytes=usage.free)
        controllers = ""
        try:
            controllers = Path("/sys/fs/cgroup/cgroup.controllers").read_text().strip()
        except OSError:
            pass
        self.probe("cgroup-v2", "ok" if "memory" in controllers else "unverified", controllers)
        self.probe('cgroup-manager', 'ok' if _which('systemd-run') else 'missing',
                   'transient user scope; direct cgroup writes are not required')

    def _probe_inference(self) -> None:
        models = load_models(self.paths)
        for name, entry in (models.get("models") or {}).items():
            self.probe(
                f"model:{name}",
                "ok",
                f"{entry.get('engine')} {entry.get('model_id')}",
                measured_tok_s=entry.get("measured_tok_s"),
                endpoint=entry.get("endpoint"),
            )
        try:
            endpoint = resolve_endpoint(self.paths, "deepseek")
        except Exception as error:  # noqa: BLE001 - preflight only
            self.probe("inference-endpoint", "blocked", str(error))
            return
        self.probe("inference-endpoint", "unverified", "configuration only; no direct request", endpoint=endpoint)

    def _probe_harnesses(self) -> None:
        # A launcher may read home configuration or install packages even for
        # --version. Inventory only. Never extend PATH or run a host harness.
        for name, locations in HARNESS_PATHS.items():
            candidates = [Path.home() / rel for rel in locations]
            candidates += [Path(root) / name for root in ('/usr/local/bin', '/usr/bin', '/bin')]
            found = next((p for p in candidates if p.is_file() and os.access(p, os.X_OK)), None)
            if found:
                self.probe(f'harness:{name}', 'ok', 'host executable only', path=str(found),
                           isolated=False, flags_verified=False)
            else:
                self.probe(f'harness:{name}', 'missing', 'not in known host locations')
        self.probe('ai-transport', 'blocked', 'isolated relay and harness not verified; no AI submission')

    def _probe_browser(self) -> None:
        cache = Path.home() / ".cache" / "ms-playwright"
        self.probe("playwright-cache", "ok" if cache.is_dir() else "missing", str(cache))
        self.probe("playwright-python", "ok" if shutil.which("playwright") else "missing", _which("playwright") or "")
        for name in ('ffmpeg', 'ffprobe'):
            path = _which(name)
            self.probe(f'media:{name}', 'ok' if path else 'missing', 'host discovery only', path=path)
        brave = Path('/opt/brave.com/brave/brave-browser')
        self.probe('browser:brave', 'ok' if brave.is_file() else 'missing',
                   'pinned host binary for confined check' if brave.is_file() else '', path=str(brave))
        from .paths import find_playwright_core
        pw_root = find_playwright_core()
        pw = (pw_root / 'package.json') if pw_root else None
        self.probe('browser:playwright-core', 'ok' if pw and pw.is_file() else 'missing',
                   'version verified on use' if pw and pw.is_file() else '')
        self.probe('media-broker', 'ok', 'controller allowlist; approval required per run',
                   output_root=str(DEFAULT_MEDIA_ROOT))

    def _probe_host_config(self) -> None:
        for rel in HOST_CONFIG_FILES:
            path = Path.home() / rel
            if not path.is_file():
                self.probe(f"host-config:{rel}", "missing", "absent")
                continue
            try:
                digest = sha256_file(path)
            except OSError as error:
                self.probe(f"host-config:{rel}", "unverified", str(error))
                continue
            self.probe(f"host-config:{rel}", "ok", digest[:12], sha256=digest)

    def _probe_canary(self, runtime) -> None:
        """Report plain isolation separately from a resource-confined launch."""
        sandbox = Sandbox(self.paths)
        backend = sandbox.backends[0]
        sandbox.canary(backend)
        self.probe('sandbox-canary', 'ok' if backend.verified else 'unverified',
                   f'{backend.name}: {backend.detail}', backend=backend.name)
        if not backend.verified:
            self.probe('worker-limits', 'blocked', 'isolation failed; scope not attempted')
        elif not runtime:
            self.probe('worker-limits', 'unverified', 'use doctor --runtime for a disposable user scope')
        else:
            sandbox.canary(backend, scoped=True)
            if backend.verified:
                memory, cpus, tasks = sandbox.budget
                self.probe('worker-limits', 'ok', 'kernel limits checked; ' + backend.detail,
                           memory_max=memory, swap_max=0, cpu_quota_percent=100 * cpus, tasks_max=tasks)
            else:
                self.probe('worker-limits', 'unverified', backend.detail)

    def _probe_ai_fresh(self, allowed: bool) -> None:
        self._ai_status = 'blocked'
        self._ai_detail = 'isolation or limits not verified'
        if not allowed:
            return
        try:
            from .ai_runtime import require_ai_ready
            sandbox = Sandbox(self.paths)
            evidence = require_ai_ready(self.paths, sandbox, 'pi', 'deepseek')
        except Exception as error:  # noqa: BLE001 - report exact gate
            self._ai_status = 'blocked'
            self._ai_detail = str(error)[:300]
            status, detail, ev = 'blocked', self._ai_detail, {}
        else:
            self._ai_status = 'verified'
            live = evidence.get('admission', {})
            self._ai_detail = (f"isolated Pi {evidence.get('version')} synthetic transport verified; "
                               f"resident {live.get('resident_id')} via {live.get('gateway_port')}")
            status, detail, ev = 'ok', self._ai_detail, evidence
        for probe in self.probes:
            if probe.name == 'ai-transport':
                probe.status, probe.detail, probe.evidence = status, detail, ev

    def _isolation_verdict(self) -> str:
        runtimes = [p for p in self.probes if p.name in RUNTIME_NAMES and p.status == "ok"]
        canary = [p for p in self.probes if p.name == "sandbox-canary"]
        if canary and all(p.status == "ok" for p in canary):
            return "verified"
        if runtimes:
            return "unverified"
        return "blocked"


def main(paths: LabPaths | None = None) -> int:
    doctor = Doctor(paths or LabPaths())
    report = doctor.run()
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
