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
    managed_residency = True  # Owner approved managed automatic handoff 2026-12-16.

    def __init__(self, studio):
        self.studio = studio

    def gate(self):
        return json.loads(command('local-model', 'admission', 'status', '--json'))

    def current(self):
        rows = json.loads(command('local-model', 'capacity', '--json'))['residents']
        if not rows:
            return None
        if len(rows) != 1 or rows[0]['health'] is not True or rows[0]['state'] != 'active':
            raise Hold('Shared or unhealthy resident')
        return rows[0]['id']

    def idle(self, owner=None):
        gate = self.gate()
        if (gate['reachable'] is not True or gate['active_slots'] != 0 or gate['queue'] != 0
                or gate['paused'] is not bool(owner) or (owner and gate['reason'] != owner)):
            raise Hold('Admission busy, paused or unknown')

    def release(self, owner):
        gate = self.gate()
        if gate['reachable'] and gate['paused'] and gate['reason'] == owner:
            command('local-model', 'admission', 'resume', '--yes')

    def transition(self, target, allowed, owner):
        gate = self.gate()
        if gate.get('paused') and gate.get('reason') == owner:
            self.release(owner)
        actual = self.current()
        if actual == target:
            return
        self.idle()
        if actual and actual not in allowed:
            raise Hold('Unrelated resident')
        if not self.managed_residency:
            raise Hold('Owner-only resident: automatic handoff unavailable')
        if actual:
            if '--idle-only' not in command('local-model', '--help'):
                raise Hold('Switcher lacks idle-only stop')
            try:
                command('local-model','admission','pause','--reason',owner,'--yes')
                self.idle(owner)
                if self.current() != actual:
                    raise Hold('Resident changed while draining')
                command('local-model','stop',actual,'--idle-only','--yes')
                if self.current() is not None:
                    raise Hold('Resident did not release')
            finally:
                self.release(owner)
        if target:
            self.idle()
            with self.studio.render_gate('studio-release'):
                self.studio.release_idle_comfy()
            if self.current() is not None:
                raise Hold('GPU claimed by another job')
            # If the baseline desktop leaves the model a few MiB short, use the
            # switcher's approved temporary app-parking path and verify health.
            try:
                command('local-model','start',target)
            except subprocess.CalledProcessError as error:
                detail = ((error.stderr or error.stdout or '') or str(error))[-400:]
                if 'VRAM' not in detail and 'MiB' not in detail and 'needs about' not in detail:
                    raise Hold('Model start failed: '+detail)
                command('local-model','run-alone',target,'--yes','--free-vram')
            if self.current() != target:
                raise Hold('Model not healthy')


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
