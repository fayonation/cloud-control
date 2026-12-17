"""Hash-pinned, read-only staging of the release dependencies for Pi.

Pi's managed wrapper depends on host home. The worker gets only a verified copy
of the pinned release node_modules, mounted read-only. No host config, project
trust, extensions, tools or session storage are staged.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from pathlib import Path

from .paths import ContainmentError, canonical

PI_VERSION = '1.10.0'
PI_RELEASE_SHA256 = '7ba7b3719ccdae458336a83f678e531e9a8e9b508cb3d6846dc479b6478f8707'
PI_BUNDLE = '@earendil-works/pi-coding-agent/dist/bundle/cli.js'
SECRET_NAME = re.compile(r'(?i)^(\.env(\..*)?|\.netrc|\.npmrc|id_rsa|id_ed25519|credentials|secrets|.*\.(pem|key|p12))$')


def release_digest(root: str | Path) -> str:
    root = Path(root)
    digest = hashlib.sha256()
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            payload = b'L' + bytes(path.readlink())
        elif path.is_dir():
            continue
        elif path.is_file():
            payload = b'F' + hashlib.sha256(path.read_bytes()).digest()
        else:
            raise ContainmentError('special file in staged Pi release')
        digest.update(bytes(path.relative_to(root)) + b'\0' + payload + b'\0')
    return digest.hexdigest()


def verify_release(root: str | Path) -> Path:
    """Validate layout, reject special files/secrets/escaping links and check the pin."""
    base = canonical(root)
    if not base.is_dir():
        raise ContainmentError('missing staged Pi release')
    for current, dirs, files in os.walk(base, followlinks=False):
        for name in list(dirs) + list(files):
            path = Path(current) / name
            mode = os.lstat(path).st_mode
            rel = path.relative_to(base)
            if stat.S_ISLNK(mode):
                try:
                    target = path.resolve(strict=True)
                except OSError as error:
                    raise ContainmentError(f'broken link in Pi release: {rel}') from error
                if not target.is_relative_to(base):
                    raise ContainmentError(f'escaping link in Pi release: {rel}')
                continue
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise ContainmentError(f'special file in Pi release: {rel}')
            if SECRET_NAME.match(name):
                raise ContainmentError(f'secret filename in Pi release: {rel}')
    if not (base / PI_BUNDLE).is_file():
        raise ContainmentError('Pi bundle missing from staged release')
    if release_digest(base) != PI_RELEASE_SHA256:
        raise ContainmentError('Pi release changed; review before testing')
    return base


def stage_release(destination: str | Path, release_root: str | Path | None = None) -> Path:
    """Copy the pinned release into destination (keeping internal links) and verify."""
    if release_root is None:
        release_root = Path.home() / '.pi/agent/install/releases' / PI_VERSION / 'node_modules'
    source = canonical(release_root)
    verify_release(source)
    dest = Path(destination)
    shutil.copytree(source, dest, symlinks=True)
    return verify_release(dest)
