"""Link the reviewed manager skill without replacing other harness skills."""
from pathlib import Path

home = Path.home()
root = Path(__file__).resolve().parents[1]
skill = root / 'skills/nightshift'
shared = home / '.agents/skills/nightshift'
links = {shared: skill}
for base in ('.claude', '.cursor', '.codex', '.config/opencode', '.pi/agent'):
    if (home / base).is_dir():
        links[home / base / 'skills/nightshift'] = shared
for dest, src in links.items():
    if dest.exists() or dest.is_symlink():
        if not dest.is_symlink() or dest.resolve() != skill:
            raise SystemExit(f'Existing skill left untouched: {dest}')
for dest, src in links.items():
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.is_symlink():
        dest.symlink_to(src, target_is_directory=True)
    assert (dest / 'SKILL.md').is_file()
    assert (dest / 'nightshift').resolve(strict=True) == root / 'bin/nightshift'
    print(dest)
