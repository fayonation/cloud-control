"""Consume supervisor-pinned bridge-gate-v1 decisions, never worker verdicts.

Only the independent screening supervisor may install media_contracts and
media_pins in private run metadata. A pin authenticates the entire receipt
(including the independent pixel review); H cannot issue one from a report.
"""
import hashlib
import json
import os
import re
from pathlib import Path

from .snapshot import sha256_file

VIDEO = re.compile(r'\.(?:mp4|webm|mov|avi|mkv|m4v|gif|mpeg|mpg)\b', re.I)
INTENT = re.compile(r'\b(?:videos?|films?|commercials?|reels?|footage|animations?|storyboards?|cinematics?|montage|showreel|studio export|motion graphics)\b', re.I)
HEX = re.compile('[0-9a-f]{64}')


class Hold(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise Hold(reason)


def pixels(path):
    with path.open('rb') as f:
        head = f.read(16)
    return (head[4:8] == b'ftyp' or head.startswith((b'\x1aE\xdf\xa3', b'GIF8', b'\x00\x00\x01\xba'))
            or head.startswith(b'RIFF') and head[8:12] == b'AVI ')


def inventory(root):
    result = {}
    def fail(exc):
        raise exc
    for folder, dirs, names in os.walk(root, onerror=fail):
        if '.git' in dirs:
            dirs.remove('.git')
        for name in names:
            p = Path(folder) / name
            if not p.is_symlink() and p.is_file() and (VIDEO.search(name) or pixels(p)):
                result[str(p.relative_to(root))] = sha256_file(p)
    return result


def scoped(meta, task):
    text = '\n'.join([meta.get('prompt') or '', task['goal'], task['acceptance'], *task['commands']])
    return bool(task.get('media_required') or task['id'] in meta.get('media_contracts', {})
                or VIDEO.search(text) or INTENT.search(text))


def contract(meta, task):
    spec = meta.get('media_contracts', {}).get(task['id'])
    require(isinstance(spec, dict), 'missing_media_contract')
    require(all(isinstance(spec.get(k), str) and spec[k].strip() for k in ('lineage', 'stage', 'board', 'rules'))
            and spec.get('method') == 'bounded-shell' and spec.get('dependencies') == task['dependencies']
            and spec.get('kind') == task['kind'] and spec.get('commands') == task['commands']
            and all(isinstance(spec.get(k), list) and spec[k] for k in ('outputs', 'references')),
            'invalid_media_contract')
    require(not meta.get('host_access'), 'unisolated_media')
    if task['kind'] == 'work':
        # A session-wide unmetered allowance isn't a bounded pilot reservation.
        cap = meta.get('caps', {}).get('renders')
        require(task['commands'] and type(cap) is int and cap > 0, 'media_production_not_authorized')
    return spec


def file_at(root, name):
    p = root / name
    require(not Path(name).is_absolute() and '..' not in Path(name).parts and p.resolve() == p
            and p.is_file() and p.stat().st_size, 'missing_or_unsafe_media_input')
    return p


def artifact(run, ledger, task, ref, kind):
    entry = ledger['artifacts'][ref]
    path = file_at(run, entry['path'])
    data = path.read_bytes()
    require(entry['task_id'] == task['id'] and entry['kind'] == kind
            and hashlib.sha256(data).hexdigest() == entry['sha256'], 'stale_media_artifact')
    return json.loads(data)


def verify(run, meta, ledger, task, cached=False, seen=()):
    """Return the live decision, None for ordinary tasks, or raise Hold."""
    try:
        return _verify(run, meta, ledger, task, cached, seen)
    except Hold:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError, RuntimeError) as exc:
        raise Hold('invalid_media_evidence') from exc


def _verify(run, meta, ledger, task, cached, seen):
    tid = task['id']
    require(tid not in seen, 'media_dependency_cycle')
    root = Path(meta['target_path'])
    files = inventory(root)
    required = scoped(meta, task)
    if not required:
        report = ledger.get('artifacts', {}).get(task.get('report_ref'))
        if report and report.get('kind') == 'report':
            obj = artifact(run, ledger, task, task['report_ref'], 'report')
            required = any(VIDEO.search(p) for p in obj.get('changed_paths', []) + obj.get('artifact_refs', []))
        if not required and files == meta.get('media_baseline', {}):
            return None
    task['media_required'] = True
    spec = contract(meta, task)
    require(not run.resolve().is_relative_to(root.resolve()), 'unisolated_media')
    artifact(run, ledger, task, task['report_ref'], 'report')
    parents = {}
    for dep in spec['dependencies']:
        parent = ledger['tasks'][dep]
        require(parent['state'] == 'completed' and parent['last_check_pass'], 'media_parent_pending')
        decision = verify(run, meta, ledger, parent, True, (*seen, tid))
        require(decision and decision['eligible'], 'media_parent_ineligible')
        parents[dep] = decision['pin']
    outputs = {name: sha256_file(file_at(root, name)) for name in spec['outputs']}
    require(all(pixels(root / name) for name in outputs), 'missing_video_bytes')
    baseline = meta.get('media_baseline', {})
    require(all(files.get(k) == baseline.get(k) or k in outputs or
                any(k in meta['media_contracts'][d]['outputs'] for d in parents)
                for k in files.keys() | baseline.keys()), 'undeclared_media_change')
    inputs = {name: sha256_file(file_at(root, name)) for name in [spec['board'], spec['rules'], *spec['references']]}
    pin = meta.get('media_pins', {}).get(tid)
    require(isinstance(pin, str) and HEX.fullmatch(pin), 'missing_independent_review')
    raw = file_at(run, f'reviews/{tid}.json').read_bytes()
    require(hashlib.sha256(raw).hexdigest() == pin, 'untrusted_review')
    receipt = json.loads(raw)
    binding = dict(version='bridge-gate-v1', run_id=meta['run_id'], task_id=tid, contract=spec,
                   goal=task['goal'], acceptance=task['acceptance'], report_ref=task['report_ref'],
                   report_sha256=ledger['artifacts'][task['report_ref']]['sha256'],
                   inputs=inputs, outputs=outputs, parents=parents)
    require(receipt['binding'] == binding, 'stale_media_review')
    states = receipt['criteria']
    require(set(states) == {'technical', 'creative', 'playback', 'owner'} and
            all(v in ('pass', 'fail', 'hold') for v in states.values()), 'missing_media_criteria')
    reviewer = receipt['reviewer']
    require(isinstance(reviewer, str) and reviewer.strip() and
            reviewer.strip().casefold() not in {task[k].strip().casefold() for k in ('role', 'owner')},
            'review_not_independent')
    for stage in ('blind', 'grounded', 'playback'):
        proof = file_at(run, f'reviews/{tid}/{stage}.json')
        require(sha256_file(proof) == receipt['proof'][stage], 'stale_visual_evidence')
    require(set(receipt['proof']) == {'blind', 'grounded', 'playback'} and
            len(set(receipt['proof'].values())) == 3, 'missing_independent_evidence')
    eligible = all(v == 'pass' for v in states.values())
    require(eligible or task['kind'] == 'review' and 'fail' in states.values(), 'media_ineligible')
    decision = dict(pin=pin, criteria=states, eligible=eligible)
    if cached:
        ref = task['evidence_refs'][-1]
        ev = artifact(run, ledger, task, ref, 'evidence')
        require(ev['pass'] is True and ev['task_id'] == tid and ev.get('media') == decision
                and ledger['artifacts'][ref]['result'] == 'pass', 'stale_media_check')
    return decision


def hold(task, reason):
    task.update(last_check_pass=False, blocker=reason, media_required=True, media_eligible=False)
    if task['state'] == 'completed':
        task['state'] = 'review'
    return {'ok': False, 'error': reason, 'check': 'hold', 'eligible': False}
