"""Cleanup moves selected runs to recovery; never recursively delete user data."""

import fcntl
import hashlib
import tempfile
from pathlib import Path

from .paths import LabPaths, canonical


class Cleaner:
    def __init__(self, paths: LabPaths) -> None:
        self.paths = paths

    def preview(self, selection=None, all_=False):
        root = self.paths.runs
        if root != canonical(root) or (selection and all_):
            raise PermissionError('ambiguous cleanup target')
        targets = sorted(root.iterdir()) if root.is_dir() else []
        if selection:
            targets = [Path(p) for p in selection]
        resources = []
        for path in targets:
            if (path.parent != root or path != canonical(path) or not path.is_dir()
                    or path.is_mount() or self.paths.run(path.name) != path):
                raise PermissionError(f'not a dedicated run: {path}')
            stat = path.stat()
            resources.append(dict(path=str(path), identity=[stat.st_dev, stat.st_ino, stat.st_ctime_ns]))
        token = hashlib.sha256(repr(resources).encode()).hexdigest()
        return {'resources': resources, 'token': token, 'note': 'Move to .recovery; no permanent deletion.'}

    def clean(self, selection, all_, confirm, token=None):
        if not confirm or not (selection or all_):
            raise PermissionError('explicit selection and confirmation required')
        preview = self.preview(selection, all_)
        if token != preview['token']:
            raise PermissionError('supply --token from a current preview')
        recovery = self.paths.root / '.recovery'
        if recovery != canonical(recovery):
            raise PermissionError('linked recovery directory')
        recovery.mkdir(mode=0o700, exist_ok=True)
        destination = Path(tempfile.mkdtemp(dir=recovery, prefix='runs-'))
        moved = []
        for item in preview['resources']:
            path = Path(item['path'])
            if (path / '.lock').is_symlink():
                raise PermissionError('linked run lock')
            with (path / '.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if path != canonical(path) or path.stat().st_ino != item['identity'][1]:
                    raise PermissionError('run changed after preview')
                target = destination / path.name
                path.rename(target)
                moved.append(str(target))
        return {'recovered_to': moved, 'count': len(moved)}
