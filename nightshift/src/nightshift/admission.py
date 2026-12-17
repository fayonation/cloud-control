"""Controller-side local admission gate and live model identity checks.

The worker never talks to the admission sidecar directly. The controller checks
fresh capacity, confirms the configured Bifrost alias resolves to the resident
admitted model, takes one lease per bounded task and releases it on every exit.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .config import load_models, resolve_endpoint
from .paths import LabPaths


class AdmissionError(RuntimeError):
    """Admission or model identity is not currently usable."""


def _which_client() -> str:
    from pathlib import Path
    path = shutil.which('local-admit-client')
    if not path:
        for candidate in (Path.home() / '.local/bin/local-admit-client',
                          Path('/usr/local/bin/local-admit-client')):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                path = str(candidate)
                break
    if not path:
        raise AdmissionError('local-admit-client missing')
    return path


def _client(args: list[str], timeout: int = 30) -> dict:
    path = _which_client()
    try:
        done = subprocess.run([path, *args], capture_output=True, text=True,
                              timeout=timeout, check=False,
                              env={'PATH': '/usr/bin:/bin:/usr/local/bin',
                                   'HOME': os.path.expanduser('~')})
    except (OSError, subprocess.SubprocessError) as error:
        raise AdmissionError(f'admit client failed: {error}') from error
    try:
        return json.loads(done.stdout)
    except ValueError as error:
        raise AdmissionError(f'admit client returned invalid json (exit {done.returncode})') from error


def capacity() -> dict:
    data = _client(['capacity'])
    if not data.get('ok') or not data.get('gateway_reachable'):
        raise AdmissionError(f"capacity not ok: {data.get('error') or data.get('reasons')}")
    return data


def current_resident(cap: dict | None = None) -> dict:
    cap = cap if cap is not None else capacity()
    residents = [r for r in cap.get('residents') or [] if r.get('health') and r.get('served')]
    if not residents:
        raise AdmissionError('no healthy resident admitted model')
    return sorted(residents, key=lambda r: r.get('state') != 'active')[0]


def _models(endpoint: str, key: str, base: str | None = None) -> list[str]:
    url = (base or endpoint).rstrip('/') + '/models'
    request = urllib.request.Request(url, headers={'x-bf-vk': key})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            data = json.loads(response.read().decode('utf-8'))
    except (OSError, ValueError, urllib.error.URLError) as error:
        raise AdmissionError(f'model listing failed for {base or endpoint}: {error}') from error
    return [str(item.get('id')) for item in data.get('data') or [] if isinstance(item, dict)]


def verify_live(paths: LabPaths, alias: str = 'deepseek') -> dict:
    """Fresh read-only proof of admission gate plus configured model identity."""
    cap = capacity()
    gate = cap.get('gate') or {}
    admission_state = cap.get('admission') or {}
    if (admission_state.get('gate') != 'running'
            or gate.get('paused') or gate.get('blockers')):
        raise AdmissionError('admission gate not running or blocked')
    resident = current_resident(cap)
    models = load_models(paths)
    entry = (models.get('models') or {}).get(alias)
    if not isinstance(entry, dict):
        raise AdmissionError(f'unknown model alias: {alias}')
    endpoint = resolve_endpoint(paths, alias)
    model_id = str(entry.get('model_id') or '')
    key_path = os.path.expanduser(str(entry.get('key_path') or ''))
    if not key_path or not os.path.isfile(key_path):
        raise AdmissionError('model key path missing for controller-side relay')
    with open(key_path, encoding='utf-8') as stream:
        key = stream.read().strip()
    if not key:
        raise AdmissionError('empty controller-side model key')
    bifrost_ids = _models(endpoint, key)
    if model_id not in bifrost_ids:
        raise AdmissionError(f'configured model id {model_id!r} not served by Bifrost ({bifrost_ids})')
    gateway = str((cap.get('gateway') or {}).get('port') or 0)
    if not gateway:
        raise AdmissionError('gateway port missing from capacity')
    gateway_ids = _models(endpoint, key, base=f'http://127.0.0.1:{gateway}/v1')
    served = str(resident.get('served') or resident.get('id') or '')
    if not any(served in item or item.endswith(served) or resident['id'] in item for item in gateway_ids):
        raise AdmissionError(
            f'resident {resident.get("id")!r} not listed by admitted gateway ({gateway_ids})')
    return {
        'alias': alias,
        'model_id': model_id,
        'served_by_bifrost': bifrost_ids,
        'resident_id': resident.get('id'),
        'resident_served': served,
        'gateway_ids': gateway_ids,
        'gateway_port': int(gateway),
        'gate_state': admission_state.get('gate'),
        'queued': gate.get('queued'),
    }


@dataclass
class Lease:
    lease_id: str
    request_id: str
    model: str
    decision: str = 'admitted'

    def release(self, outcome: str = 'completed') -> None:
        if not self.lease_id:
            return
        try:
            _client(['release', '--lease-id', self.lease_id, '--outcome', outcome])
        finally:
            self.lease_id = ''


def acquire(request_id: str, model: str, max_tokens: int, deadline_s: int = 600,
            wait_s: float = 0.0, priority: str = 'fast') -> Lease:
    """Take a lease. Queued states are bounded and re-checked; rejections are final."""
    deadline_s = max(1, int(deadline_s))
    max_tokens = max(1, min(int(max_tokens), 8192))
    wait_until = time.monotonic() + max(0.0, wait_s)
    while True:
        data = _client(['admit', '--request-id', request_id, '--model', model,
                        '--priority', priority, '--deadline', str(deadline_s),
                        '--max-tokens', str(max_tokens)], timeout=30)
        decision = data.get('decision')
        if decision == 'admitted' and data.get('lease_id'):
            return Lease(str(data['lease_id']), request_id, model, 'admitted')
        if decision == 'queued':
            retry = data.get('retry_after_ms')
            delay = 0.25 if retry is None else max(0.05, min(2.0, float(retry) / 1000.0))
            if time.monotonic() + delay > wait_until:
                raise AdmissionError(f"admission queued: {data.get('reason') or 'queue full'}")
            time.sleep(delay)
            continue
        raise AdmissionError(f"admission {decision or 'failed'}: {data.get('reason') or 'no lease'}")
