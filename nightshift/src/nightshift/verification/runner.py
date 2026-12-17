"""Trusted verifier.

Acceptance commands run inside the sandbox. Without a verified backend the
verifier refuses; agent-written pass flags are never trusted.
"""

from dataclasses import dataclass, field
from pathlib import Path

from ..media import MediaError, load_approval
from ..paths import LabPaths
from ..sandbox import Backend, Sandbox, SandboxUnavailable


@dataclass
class CheckResult:
    command: str
    exit_code: int
    output: str
    trusted: bool = True


class TrustedVerifier:
    def __init__(self, paths: LabPaths, sandbox: Sandbox, run_id: str | None = None) -> None:
        self.paths = paths
        self.sandbox = sandbox
        self.run_id = run_id

    def _mounts(self) -> list[str]:
        mounts: list[str] = []
        if self.run_id:
            try:
                approval = load_approval(self.paths, self.run_id)
                if Path(approval['output_dir']).is_dir():
                    mounts += ['--ro-bind', approval['output_dir'], '/output']
            except MediaError:
                pass
        trusted = self.paths.verification / 'trusted'
        if trusted.is_dir():
            mounts += ['--ro-bind', str(trusted), '/trusted']
        from ..paths import find_playwright_core
        pw = find_playwright_core()
        if pw and pw.is_dir():
            mounts += ['--ro-bind', str(pw), '/pw']
        brave = Path('/opt/brave.com')
        if brave.is_dir():
            mounts += ['--ro-bind', str(brave), '/opt/brave.com']
        return mounts

    def run(
        self,
        backend: Backend,
        workspace: str,
        commands: list[str],
        env: dict[str, str],
        timeout: int = 900,
    ) -> list[CheckResult]:
        results = []
        mounts = self._mounts()
        for command in commands:
            done = self.sandbox.run(
                backend, workspace, ["/bin/sh", "-c", command], env, timeout=timeout,
                mounts=mounts
            )
            results.append(
                CheckResult(
                    command=command,
                    exit_code=done.returncode,
                    output=(done.stdout + done.stderr)[-4000:],
                )
            )
        return results

    def visual_gate(self, evidence: str, vision_available: bool) -> dict:
        if not vision_available:
            return {
                "status": "visual_review_pending",
                "reason": "no verified local vision model; screenshots and DOM checks alone cannot pass",
            }
        return {"status": "pending", "evidence": evidence}