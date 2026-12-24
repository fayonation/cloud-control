"""Trusted host process only. No worker-supplied commands, models or paths."""
import json
import secrets
import subprocess
import time
from pathlib import Path
from .paths import atomic_write


class Hold(RuntimeError):
    pass


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=360).stdout


class Switcher:
    """Compatibility adapter over the canonical GPU-window owner.

    All pauses, drain checks, idle-stops and switches are performed by
    ``~/.agents/scripts/llm-render-switcher/gpu_window.py`` (leased pauses, never an
    indefinite one).  Kept so Night Shift's phase runner / old callers keep a
    stable method surface.
    """
    managed_residency = True  # Owner approved managed automatic handoff 2026-12-16.

    def __init__(self, studio):
        self.studio = studio

    @staticmethod
    def _gw():
        import sys
        path = str(Path.home() / ".agents" / "scripts" / "llm-render-switcher")
        if path not in sys.path:
            sys.path.insert(0, path)
        import gpu_window
        return gpu_window

    def gate(self):
        gate = self._gw().gate_status()
        if not isinstance(gate, dict):
            return {"reachable": False, "paused": None, "reason": None,
                    "active_slots": None, "queue": None}
        return {"reachable": True, "paused": bool(gate.get("paused")),
                "reason": gate.get("reason"),
                "active_slots": gate.get("active_slots"),
                "queue": gate.get("queue")}

    def current(self):
        gw = self._gw()
        rows = gw.resident_rows()
        if not rows:
            return None
        if len(rows) != 1 or rows[0].get("health") is not True \
                or rows[0].get("state") != "active":
            raise Hold('Shared or unhealthy resident')
        return rows[0]["id"]

    def idle(self, owner=None):
        gw = self._gw()
        try:
            gw.require_idle()
        except gw.WindowError as exc:
            raise Hold('Admission busy, paused or unknown') from exc

    def release(self, owner):
        """Legacy cleanup: resume an indefinite pause left by an old run."""
        gw = self._gw()
        gate = gw.gate_status()
        if not isinstance(gate, dict):
            return
        if (gate.get("paused") and not gate.get("pause_expires_at")
                and gate.get("reason") == owner):
            gw.control_call("POST", "/resume", {})

    def transition(self, target, allowed, owner):
        gw = self._gw()
        actual = self.current()
        if actual == target:
            return
        if actual and actual not in allowed:
            raise Hold('Unrelated resident')
        if not self.managed_residency:
            raise Hold('Owner-only resident: automatic handoff unavailable')
        try:
            gw.swap(target, owner, ttl=120.0, idle_wait=60.0, drain_wait=0.0,
                    release_comfy=bool(target), say=lambda _message: None)
        except gw.WindowError as exc:
            raise Hold(str(exc)) from exc
        if self.current() != target:
            raise Hold('Resident did not release' if target is None
                       else 'Model not healthy')


def drive(path, stages, switcher, reviewer, *, deadline):
    """Call under the shared Studio lock. Callbacks reconcile their own receipts."""
    path = Path(path)
    names = list(stages)
    if path.exists():
        job = json.loads(path.read_text())
        if job['plan'] != names or job['reviewer'] != reviewer:
            raise Hold('Plan changed; reconcile previous job')
    else:
        job = dict(plan=names, reviewer=reviewer, original=switcher.current(),
                   token='studio-'+secrets.token_hex(12), completed=[], deadline=deadline)
    def save(phase, **data):
        job.update(phase=phase, **data)
        atomic_write(path, json.dumps(job, indent=2))
    if job.get('phase') == 'done':
        return job['result']
    allowed = {job['original'], reviewer}
    try:
        for name, (resource, work) in stages.items():
            if name in job['completed'] or job.get('terminal'):
                continue
            if time.time() >= job['deadline']:
                raise Hold('Budget expired')
            target = {'image':None, 'video':None, 'review':reviewer}[resource]
            save('handoff', next_stage=name, resource=resource, error=None)
            switcher.transition(target, allowed, job['token'])
            if switcher.current() != target:
                raise Hold('Unexpected resident after handoff')
            save('running')
            result, terminal = work()
            job['completed'].append(name)
            save('verified', result=result, terminal=terminal)
        save('restoring')
        switcher.transition(job['original'], allowed, job['token'])
        if switcher.current() != job['original']:
            raise Hold('Original session unavailable')
        save('done')
        return job['result']
    except Exception as exc:
        save('paused', error=str(exc)[:350], interrupted=job.get('phase'))
        raise
