"""Fresh isolated Pi runtime and transport probes, plus task execution."""

from __future__ import annotations

import json
import os
import secrets
import shutil
from pathlib import Path
from unittest.mock import patch

from . import admission
from .media import MediaBroker, MediaError, load_approval, reference_mounts
from .config import LabConfig, resolve_endpoint
from .paths import LabPaths, canonical
from .pi_runtime import PI_VERSION, stage_release, verify_release
from .relay import RelayHandler, RelayServer
from .sandbox import Sandbox, SandboxUnavailable

BRIDGE = canonical(Path(__file__).resolve().parents[2] / 'sandbox' / 'pi_bridge.py')
MEDIA_TOOL = canonical(Path(__file__).resolve().parents[2] / 'sandbox' / 'media_tool.py')
NODE = Path('/usr/bin/node')
BUNDLE = '@earendil-works/pi-coding-agent/dist/bundle/cli.js'


def _mounts(node_modules: Path, sock: str) -> list[str]:
    return ['--ro-bind', str(canonical(node_modules)), '/node_modules',
            '--ro-bind', str(canonical(BRIDGE)), '/pi_bridge.py',
            '--ro-bind', sock, '/relay.sock']


def verify_runtime(paths: LabPaths, sandbox: Sandbox, backend) -> dict:
    """Real Pi 1.10.0 in confinement against a synthetic relay; no model, no keys."""
    if not NODE.is_file():
        raise RuntimeError('node runtime missing for Pi')
    if not BRIDGE.is_file():
        raise RuntimeError('pi bridge missing')
    source = Path.home() / '.pi/agent/install/releases' / PI_VERSION / 'node_modules'
    verify_release(source)
    token = secrets.token_hex(8)
    probe_dir = paths.runs / ('probe-' + token)
    workspace = probe_dir / 'workspace'
    workspace.mkdir(parents=True, mode=0o700)
    try:
        node_modules = stage_release(probe_dir / 'node_modules', source)
        answer = secrets.token_hex(12)
        seen = []

        def fake(self, method, path, body, timeout=None):
            data = json.loads(body)
            seen.append((method, path, data.get('model')))
            chunks = []
            for delta, reason in [({'role': 'assistant', 'content': answer}, None),
                                  ({}, 'stop')]:
                chunk = {'id': 'fixture', 'object': 'chat.completion.chunk',
                         'created': 1, 'model': 'bifrost',
                         'choices': [{'index': 0, 'delta': delta,
                                      'finish_reason': reason}]}
                chunks.append('data: ' + json.dumps(chunk) + '\n\n')
            return 200, (''.join(chunks) + 'data: [DONE]\n\n').encode()

        with patch('nightshift.relay.load_models', return_value={}), \
                patch('nightshift.relay.resolve_endpoint', return_value='http://127.0.0.1:9/v1'), \
                patch.object(RelayHandler, '_forward', fake):
            relay = RelayServer(paths)
            sock = relay.start()
            try:
                result = sandbox.run(
                    backend, workspace,
                    ['/usr/bin/python3', '-IB', '/pi_bridge.py',
                     'Return fixture response', 'bifrost', '64'],
                    {}, timeout=45, mounts=_mounts(node_modules, sock))
                if result.returncode or answer not in result.stdout:
                    raise RuntimeError('isolated Pi runtime probe failed: ' + (
                        result.stderr[-400:] + result.stdout[-300:]))
                check = sandbox.run(
                    backend, workspace,
                    ['/bin/sh', '-c', 'test ! -e /relay.sock && test ! -e /node_modules && test ! -e /pi_bridge.py'],
                    {}, timeout=30)
                if check.returncode != 0:
                    raise RuntimeError('probe mounts visible to separate checker')
            finally:
                relay.stop()
        if seen != [('POST', '/v1/chat/completions', 'bifrost')]:
            raise RuntimeError(f'probe request contract mismatch: {seen}')
        return {'harness': 'pi', 'version': PI_VERSION, 'runtime_verified': True,
                'synthetic_requests': len(seen)}
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


class IsolatedPi:
    """Runs one bounded Pi task with relay, admission lease and cleanup."""

    def __init__(self, paths: LabPaths, config: LabConfig, run_id: str) -> None:
        self.paths = paths
        self.config = config
        self.run_id = run_id

    def stage(self) -> Path:
        dest = self.paths.run(self.run_id) / 'staged' / 'pi-node_modules'
        if dest.exists():
            return verify_release(dest)
        source = Path.home() / '.pi/agent/install/releases' / PI_VERSION / 'node_modules'
        verify_release(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        return stage_release(dest, source)

    def execute(self, sandbox: Sandbox, backend, task, workspace: str, timeout: int = 3600):
        node_modules = self.stage()
        resident = admission.current_resident()
        max_tokens = int(self.config.get('harnesses.model_max_tokens', 4096))
        request_id = f'ns-{self.run_id}-{task.id}'[:120]
        lease = admission.acquire(request_id, str(resident['id']), max_tokens,
                                  deadline_s=min(600, max(30, int(timeout))),
                                  wait_s=30.0, priority='fast')
        outcome = 'failed'
        relay = RelayServer(self.paths)
        sock = relay.start()
        media = None
        try:
            mounts = _mounts(node_modules, sock)
            try:
                approval = load_approval(self.paths, self.run_id)
                media = MediaBroker(self.paths, self.run_id, workspace, lease=lease)
                media_sock = media.start()
                mounts += ['--ro-bind', str(MEDIA_TOOL), '/media_tool.py',
                           '--ro-bind', media_sock, '/media.sock']
                mounts += reference_mounts(approval)
            except MediaError:
                pass
            checks = '\n'.join(f'- {c}' for c in task.acceptance)
            prompt = (
                f'Task {task.id}: {task.title}\n\n'
                'Work only inside /workspace. Read the card files and GIVE-TO-AGENT.md in /workspace. '
                'Create real artifacts; never fake checks or results.\n'
                'Media publication uses the controller broker only: run '
                '/usr/bin/python3 -IB /media_tool.py with one JSON argument '
                '{"op":"publish","source_rel":"<workspace file>","dest_rel":"<cards/NN/take-01/file>","kind":"video|still|audio|source","id":"NN","take":"take-01",...}; '
                'or {"op":"image","preset":"sd15","prompt":"...","dest_rel":"...",...}; '
                'or {"op":"status",...} to record blocked/partial rows. '
                'The actual take in the acceptance path overrides the take-01 example. Never reuse an earlier destination. '
                'On revision, preserve prior sources, use a distinct technique based on observed defects, and record the change. '
                'Read-only references are under /references. The trusted verifier runs these acceptance checks later:\n'
                f'{checks}'
            )
            result = sandbox.run(
                backend, workspace,
                ['/usr/bin/python3', '-IB', '/pi_bridge.py', prompt,
                 str(self.config.get('harnesses.model', 'bifrost')), str(min(max_tokens, 4096))],
                {}, timeout=timeout, mounts=mounts)
            outcome = 'completed' if result.returncode == 0 else 'failed'
            return result
        finally:
            if media is not None:
                try:
                    media.stop()
                except Exception:
                    pass
            relay.stop()
            try:
                lease.release(outcome)
            except Exception:
                pass


def require_ai_ready(paths: LabPaths, sandbox: Sandbox, harness: str, model: str) -> dict:
    """Fresh gates for AI submission: sandbox, runtime transport and admission."""
    if harness != 'pi':
        raise RuntimeError(f'{harness} flags are not verified; only isolated Pi is enabled')
    backend = sandbox.verify()
    evidence = verify_runtime(paths, sandbox, backend)
    live = admission.verify_live(paths, model)
    evidence['admission'] = live
    return evidence
