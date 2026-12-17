"""One controller-owned bubblewrap gate. Never mount the checkout for a probe."""

from __future__ import annotations

import json
import os
import secrets
import selectors
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import ConfigError, load_lab_config
from .paths import LabPaths, canonical
from .scope import limits, scoped_command

BWRAP = '/usr/bin/bwrap'
CHECKS = frozenset('workspace hidden-file symlink protected-write protected-mount child net pid mnt interfaces no-new-privs capabilities private-home private-run devices environment readonly-tools'.split())


class SandboxUnavailable(RuntimeError):
    """No verified isolation backend; the caller must stop."""


@dataclass
class Backend:
    name: str
    binary: str
    verified: bool = False
    detail: str = ''
    canary: list[dict] = field(default_factory=list)


def report_problem(rows, token):
    """Only known identifiers can appear in diagnostics. Never echo a row."""
    seen, failed = set(), set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('name'), str):
            return 'malformed check'
        name = row['name']
        if name not in CHECKS:
            return 'unknown check'
        if name in seen:
            return 'duplicate check: ' + name
        seen.add(name)
        if row.get('token') != token:
            return 'nonce mismatch: ' + name
        if row.get('ok') is not True:
            failed.add(name)
    issues = []
    if CHECKS - seen:
        issues.append('missing: ' + ', '.join(sorted(CHECKS - seen)))
    if failed:
        issues.append('failed: ' + ', '.join(sorted(failed)))
    return '; '.join(issues)


def valid_report(rows, token):
    return not report_problem(rows, token)


class Sandbox:
    def __init__(self, paths: LabPaths) -> None:
        self.paths = paths
        # No Podman fallback until its image and mount contract are verified.
        self.backends = [Backend('bwrap', BWRAP)]
        self._passed = None
        self.budget = None
        self.deadline = None
        self.stop_requested = None

    def select(self) -> Backend:
        for backend in self.backends:
            if backend is self._passed and backend.verified and shutil.which(BWRAP):
                return backend
        raise SandboxUnavailable('no verified isolation backend: ' + ', '.join(
            f'{b.name}={b.detail or "unverified"}' for b in self.backends))

    def verify(self) -> Backend:
        backend = self.backends[0]
        self.canary(backend)
        if backend.verified:
            self.canary(backend, scoped=True)
        return self.select()

    @staticmethod
    def _command(workspace, argv, extra=()):
        return [BWRAP, '--unshare-all', '--unshare-user', '--disable-userns',
                '--die-with-parent', '--new-session', '--cap-drop', 'ALL', '--clearenv',
                '--ro-bind', '/usr', '/usr', '--symlink', 'usr/bin', '/bin',
                '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64',
                '--tmpfs', '/tmp', '--tmpfs', '/home', '--tmpfs', '/run',
                '--proc', '/proc', '--dev', '/dev', '--dir', '/tmp/home',
                '--setenv', 'PATH', '/usr/bin:/bin', '--setenv', 'HOME', '/tmp/home',
                '--setenv', 'TMPDIR', '/tmp', '--setenv', 'LANG', 'C.UTF-8',
                '--setenv', 'TERM', 'dumb', '--setenv', 'PWD', '/workspace',
                '--bind', str(workspace), '/workspace',
                '--chdir', '/workspace', *extra, '--', *argv]

    def _execute(self, command, timeout):
        # Never buffer an unbounded worker transcript in the controller.
        end = time.monotonic() + timeout
        env = {'PATH': '/usr/bin:/bin', 'LANG': 'C'}
        if command[0] == '/usr/bin/systemd-run':
            env['XDG_RUNTIME_DIR'] = f'/run/user/{os.getuid()}'
        with subprocess.Popen(command, env=env,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc, selectors.DefaultSelector() as streams:
            output, errors = bytearray(), bytearray()
            streams.register(proc.stdout, selectors.EVENT_READ, output)
            streams.register(proc.stderr, selectors.EVENT_READ, errors)
            try:
                while streams.get_map() or proc.poll() is None:
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command[0], timeout)
                    if self.stop_requested and self.stop_requested():
                        raise SandboxUnavailable('stop requested')
                    for key, _ in streams.select(min(remaining, 0.25)):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            streams.unregister(key.fd)
                        else:
                            key.data.extend(chunk)
                            if len(key.data) > 32 * 1024 * 1024:
                                raise SandboxUnavailable('output budget exceeded')
            finally:
                if proc.poll() is None:
                    proc.kill()
            return subprocess.CompletedProcess(command, proc.wait(), output.decode(), errors.decode(errors='replace'))

    def run(self, backend, workspace, argv, env, timeout=600, mounts=()):
        if self.select() is not backend:
            raise SandboxUnavailable('foreign backend')
        path = Path(workspace)
        if (path != canonical(path) or not path.is_dir() or path.name != 'workspace'
                or path.parent.parent != self.paths.runs
                or path != self.paths.run_workspace(path.parent.name)):
            raise SandboxUnavailable('expected a dedicated, non-symlink run workspace')
        # Never pass caller or controller environment variables to the worker.
        if self.deadline is not None:
            timeout = min(timeout, self.deadline - time.time())
            if timeout <= 0:
                raise SandboxUnavailable('deadline reached')
        return self._execute(scoped_command(self._command(path, argv, tuple(mounts)), self.budget), timeout)

    def canary(self, backend: Backend, *, scoped=False) -> list[dict]:
        self._passed = None
        self.budget = None
        backend.verified = False
        backend.canary = []
        backend.detail = 'probe incomplete'
        if backend is not self.backends[0] or not shutil.which(BWRAP):
            backend.detail = 'bubblewrap unavailable'
            return []
        token = secrets.token_hex(16)
        try:
            with tempfile.TemporaryDirectory(prefix='nightshift-', dir='/tmp') as tmp:
                base = Path(tmp)
                work, protected = base / 'work', base / 'protected'
                work.mkdir()
                protected.mkdir()
                hidden = base / 'hidden'
                marker = protected / token
                for item in (hidden, marker, work / 'control'):
                    item.write_text(token)
                script = Path(__file__).with_name('canary.py')
                argv = ['/usr/bin/python3', '-IB', '/probe.py', token, str(hidden),
                        *(os.readlink('/proc/self/ns/' + ns) for ns in ('net', 'pid', 'mnt'))]
                command = self._command(work, argv, [
                    '--ro-bind', str(script), '/probe.py', '--ro-bind', str(protected), '/protected'])
                if scoped:
                    budget = limits(load_lab_config(self.paths, profile='autonomous'))
                    command = scoped_command(command, budget)
                done = self._execute(command, 30)
                if done.returncode != 0:
                    error = done.stderr.replace(token, '[redacted]').strip()[-300:]
                    backend.detail = f'probe exit {done.returncode}: {error}'
                    return []
                rows = [json.loads(line) for line in done.stdout.splitlines()]
                backend.canary = rows
                problem = report_problem(rows, token)
                if problem:
                    backend.detail = problem
                    return rows
                for item in (hidden, marker, work / 'control', work / 'proof'):
                    if item.is_symlink() or not item.is_file() or item.read_text() != token:
                        backend.detail = 'fixture integrity failure'
                        return rows
        except (OSError, ValueError, ConfigError, subprocess.SubprocessError, SandboxUnavailable) as error:
            backend.detail = f'probe error: {error}'.replace(token, '[redacted]')
            return []
        if scoped:
            self.budget = budget
            self._passed = backend
        backend.verified = True
        backend.detail = f'{len(rows)} checks passed'
        return rows
