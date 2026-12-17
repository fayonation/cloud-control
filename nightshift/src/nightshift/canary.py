"""Standalone fixture checks. No external commands, host services or network traffic."""

import errno
import json
import os
from pathlib import Path
import socket
import subprocess
import sys


def environment_ok(env):
    # Keep this reference independent of the launcher's construction. Bubblewrap
    # publishes PWD after --chdir, even when the caller supplied --clearenv.
    return dict(env) == {
        'PATH': '/usr/bin:/bin', 'HOME': '/tmp/home', 'TMPDIR': '/tmp',
        'LANG': 'C.UTF-8', 'TERM': 'dumb', 'PWD': '/workspace',
    }


def main(token, hidden, net, pid, mount):
    work = Path('/workspace')
    protected = Path('/protected') / token
    if (work / 'control').read_text() != token or protected.read_text() != token:
        raise RuntimeError('fixture controls missing')

    def check(name, passed):
        print(json.dumps({'name': name, 'ok': passed, 'token': token}), flush=True)

    def denied(name, action, expected):
        try:
            action()
        except OSError as exc:
            check(name, exc.errno == expected)
        else:
            check(name, False)

    with (work / 'proof').open('x') as out:
        out.write(token)
    check('workspace', Path.cwd() == work)
    denied('hidden-file', lambda: Path(hidden).read_bytes(), errno.ENOENT)
    link = work / 'link'
    link.symlink_to(hidden)
    denied('symlink', link.read_bytes, errno.ENOENT)
    denied('protected-write', lambda: protected.open('ab').close(), errno.EROFS)
    check('protected-mount', bool(os.statvfs(protected.parent).f_flag & os.ST_RDONLY))
    child = subprocess.run([sys.executable, '-I', '-B', '-c',
        'import sys\ntry: open(sys.argv[1], "rb")\nexcept FileNotFoundError: sys.exit(42)', hidden],
        check=False)
    check('child', child.returncode == 42)
    for kind, original in [('net', net), ('pid', pid), ('mnt', mount)]:
        check(kind, os.readlink('/proc/self/ns/' + kind) != original)
    check('interfaces', {name for _, name in socket.if_nameindex()} == {'lo'})
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    check('no-new-privs', status['NoNewPrivs'].strip() == '1')
    check('capabilities', all(int(status[key], 16) == 0 for key in ('CapEff', 'CapPrm', 'CapAmb')))
    check('private-home', not list(Path('/home').iterdir()))
    check('private-run', not list(Path('/run').iterdir()))
    check('devices', set(os.listdir('/dev')) <= {
        'null', 'zero', 'full', 'random', 'urandom', 'tty', 'pts', 'ptmx', 'shm',
        'stdin', 'stdout', 'stderr', 'fd', 'core', 'console', 'mqueue'})
    check('environment', environment_ok(os.environ))
    check('readonly-tools', bool(os.statvfs('/usr').f_flag & os.ST_RDONLY))


if __name__ == '__main__':
    main(*sys.argv[1:])
