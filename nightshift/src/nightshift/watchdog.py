"""No-progress watchdog.

Distinguishes a real stall from legitimate long generation: streaming
heartbeats and source/evidence changes count as progress, repeated identical
failures and reasoning-without-action do not.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from pathlib import Path

from .paths import sha256_file


def _digest(path: str) -> str:
    """Digest a file or a directory tree cheaply."""
    target = Path(path)
    if target.is_file():
        return sha256_file(target)
    digest = hashlib.sha256()
    for item in sorted(target.rglob("*")):
        if item.is_file():
            digest.update(f"{item.relative_to(target)}:{item.stat().st_size}".encode())
    return digest.hexdigest()


@dataclass
class WatchdogConfig:
    inactivity_s: int = 900
    repeated_signature_limit: int = 3
    reasoning_without_action_limit: int = 5


@dataclass
class Progress:
    last_progress: float = 0.0
    source_digest: str = ""
    evidence_digest: str = ""
    signatures: dict[str, int] = field(default_factory=dict)
    reasoning_without_action: int = 0
    heartbeat: float = 0.0


class Watchdog:
    def __init__(self, config: WatchdogConfig | None = None) -> None:
        self.config = config or WatchdogConfig()
        self.progress = Progress(last_progress=time.monotonic())

    def observe(
        self,
        source: str,
        evidence: str,
        signature: str = "",
        reasoning: bool = False,
        heartbeat: bool = False,
    ) -> str | None:
        """Record one observation; return a stall reason or None."""
        now = time.monotonic()
        source_digest = _digest(source) if source else ""
        evidence_digest = _digest(evidence) if evidence else ""
        changed = (
            source_digest != self.progress.source_digest
            or evidence_digest != self.progress.evidence_digest
        )
        if changed:
            self.progress.source_digest = source_digest
            self.progress.evidence_digest = evidence_digest
            self.progress.last_progress = now
        if heartbeat:
            self.progress.heartbeat = now
            self.progress.last_progress = now
        if signature:
            self.progress.signatures[signature] = self.progress.signatures.get(signature, 0) + 1
            if self.progress.signatures[signature] >= self.config.repeated_signature_limit:
                return f"repeated failure signature: {signature}"
        if reasoning:
            self.progress.reasoning_without_action += 1
            if self.progress.reasoning_without_action >= self.config.reasoning_without_action_limit:
                return "reasoning without action"
        else:
            self.progress.reasoning_without_action = 0
        if now - self.progress.last_progress > self.config.inactivity_s:
            return f"inactivity: {int(now - self.progress.last_progress)}s"
        return None

    def stalled(self) -> str | None:
        if time.monotonic() - self.progress.last_progress > self.config.inactivity_s:
            return f"inactivity: {int(time.monotonic() - self.progress.last_progress)}s"
        return None