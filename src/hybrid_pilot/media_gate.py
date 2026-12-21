"""Consume supervisor-pinned bridge-gate-v1 decisions, never worker verdicts.

Only the independent screening supervisor may install media_contracts,
input/contract digests and media_pins in private run metadata. The issuer
functions in this module run in the trusted supervisor process and are never
exposed through the cloud planner MCP tools. A pin authenticates the entire
receipt (including the independent pixel review); H cannot issue one from a
report. All failure modes are fail-closed ``Hold`` errors.
"""
import fcntl
import hashlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from .paths import write_json_private
from .snapshot import sha256_file

VIDEO = re.compile(r'\.(?:mp4|webm|mov|avi|mkv|m4v|gif|mpeg|mpg)\b', re.I)
INTENT = re.compile(r'\b(?:videos?|films?|commercials?|reels?|footage|animations?|storyboards?|cinematics?|montage|showreel|studio export|motion graphics)\b', re.I)
HEX = re.compile('[0-9a-f]{64}')
CRITERIA = ('technical', 'creative', 'playback', 'owner')
PROOF_STAGES = ('blind', 'grounded', 'playback')


class Hold(ValueError):
    pass


def require(ok, reason):
    if not ok:
        raise Hold(reason)


def canonical_sha256(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False, allow_nan=False).encode()).hexdigest()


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


def _safe_name(value, reason='invalid_media_contract'):
    require(isinstance(value, str) and value.strip() and len(value) <= 300
            and value == value.strip(), reason)
    p = Path(value)
    require(not p.is_absolute() and '..' not in p.parts and bool(p.parts)
            and p.as_posix() == value, reason)
    return value


def validate_spec(meta, task, spec):
    require(isinstance(spec, dict), 'missing_media_contract')
    require(all(isinstance(spec.get(k), str) and spec[k].strip()
                for k in ('lineage', 'stage', 'board', 'rules')), 'invalid_media_contract')
    _safe_name(spec['board'])
    _safe_name(spec['rules'])
    require(spec.get('method') == 'bounded-shell'
            and spec.get('dependencies') == task.get('dependencies')
            and spec.get('kind') == task.get('kind')
            and spec.get('commands') == task.get('commands'), 'invalid_media_contract')
    for key in ('outputs', 'references'):
        values = spec.get(key)
        require(isinstance(values, list) and values
                and all(_safe_name(v) for v in values)
                and len(set(values)) == len(values), 'invalid_media_contract')
    require(not meta.get('host_access'), 'unisolated_media')
    if task.get('kind') == 'work':
        # A session-wide unmetered allowance isn't a bounded pilot reservation.
        cap = (meta.get('caps') or {}).get('renders')
        require(task.get('commands') and type(cap) is int and cap > 0,
                'media_production_not_authorized')
    return spec


def contract(meta, task):
    spec = meta.get('media_contracts', {}).get(task['id'])
    return validate_spec(meta, task, spec)


def file_at(root, name):
    p = root / name
    require(not Path(name).is_absolute() and '..' not in Path(name).parts and p.resolve() == p
            and p.is_file() and p.stat().st_size, 'missing_or_unsafe_media_input')
    return p


def _inputs(root, spec):
    names = [spec['board'], spec['rules'], *spec['references']]
    require(len(set(names)) == len(names), 'invalid_media_contract')
    return {name: sha256_file(file_at(root, name)) for name in names}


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
        return _verify(run, meta, ledger, task, cached, seen, require_pin=True)
    except Hold:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError, RuntimeError) as exc:
        raise Hold('invalid_media_evidence') from exc


def _verify(run, meta, ledger, task, cached, seen, *, require_pin):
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
    # The contract and every input content hash are pinned when the trusted
    # supervisor issues the contract; an edited board/reference or a contract
    # injected into metadata without the issuer fails closed here.
    require(meta.get('media_contract_digests', {}).get(tid) == canonical_sha256(spec),
            'missing_or_stale_media_contract_pin')
    inputs = _inputs(root, spec)
    require(meta.get('media_input_pins', {}).get(tid) == inputs, 'missing_or_stale_media_input_pin')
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
    # Any media appearing during a multi-task run must be a declared output of
    # a trusted-issued contract. This lets a later contract output coexist
    # while earlier receipts are re-verified at resume/selection time.
    declared_outputs = set(outputs)
    declared_outputs.update(
        name for entry in (meta.get('media_contracts') or {}).values()
        if isinstance(entry, dict) and isinstance(entry.get('outputs'), list)
        for name in entry['outputs'] if isinstance(name, str))
    require(all(files.get(k) == baseline.get(k) or k in declared_outputs
                for k in files.keys() | baseline.keys()), 'undeclared_media_change')
    raw = file_at(run, f'reviews/{tid}.json').read_bytes()
    pin = hashlib.sha256(raw).hexdigest()
    if require_pin:
        stored_pin = meta.get('media_pins', {}).get(tid)
        require(isinstance(stored_pin, str) and HEX.fullmatch(stored_pin), 'missing_independent_review')
        require(stored_pin == pin, 'untrusted_review')
    receipt = json.loads(raw)
    require(isinstance(receipt, dict), 'invalid_media_evidence')
    binding = dict(version='bridge-gate-v1', run_id=meta['run_id'], task_id=tid, contract=spec,
                   goal=task['goal'], acceptance=task['acceptance'], report_ref=task['report_ref'],
                   report_sha256=ledger['artifacts'][task['report_ref']]['sha256'],
                   inputs=inputs, outputs=outputs, parents=parents)
    require(receipt.get('binding') == binding, 'stale_media_review')
    states = receipt.get('criteria')
    require(isinstance(states, dict) and set(states) == set(CRITERIA) and
            all(v in ('pass', 'fail', 'hold') for v in states.values()), 'missing_media_criteria')
    reviewer = receipt.get('reviewer')
    require(isinstance(reviewer, str) and reviewer.strip() and
            reviewer.strip().casefold() not in {str(task.get(k) or '').strip().casefold()
                                               for k in ('role', 'owner')},
            'review_not_independent')
    proof = receipt.get('proof')
    require(isinstance(proof, dict) and set(proof) == set(PROOF_STAGES)
            and len(set(proof.values())) == 3, 'missing_independent_evidence')
    for stage in PROOF_STAGES:
        proof_file = file_at(run, f'reviews/{tid}/{stage}.json')
        require(isinstance(proof.get(stage), str)
                and sha256_file(proof_file) == proof[stage], 'stale_visual_evidence')
    eligible = all(v == 'pass' for v in states.values())
    require(eligible or task['kind'] == 'review' and 'fail' in states.values(), 'media_ineligible')
    decision = dict(pin=pin, criteria=states, eligible=eligible, outputs=outputs,
                    contract_sha256=canonical_sha256(spec))
    if cached:
        ref = task['evidence_refs'][-1]
        ev = artifact(run, ledger, task, ref, 'evidence')
        require(ev['pass'] is True and ev['task_id'] == tid and ev.get('media') == decision
                and ledger['artifacts'][ref]['result'] == 'pass', 'stale_media_check')
    return decision


@contextmanager
def _run_lock(run_dir):
    fd = os.open(Path(run_dir) / 'run.lock', os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_run(run_dir):
    run_dir = Path(run_dir)
    meta = json.loads((run_dir / 'run.json').read_text(encoding='utf-8'))
    ledger = json.loads((run_dir / 'ledger.json').read_text(encoding='utf-8'))
    require(isinstance(meta, dict) and isinstance(ledger, dict), 'invalid_run_metadata')
    return run_dir, meta, ledger


def _run_root(meta):
    root = Path(meta['target_path']).resolve()
    return root


def attach_contract(meta, ledger, task_id, spec):
    """Validate and attach one trusted contract to metadata (no file I/O)."""
    task = (ledger.get('tasks') or {}).get(task_id)
    require(isinstance(task, dict), 'unknown_task')
    require(task.get('state') in ('queued', 'needs_approval'), 'media_contract_too_late')
    require(task_id not in (meta.get('media_contracts') or {}), 'media_contract_exists')
    validate_spec(meta, task, spec)
    root = _run_root(meta)
    if task['kind'] == 'work':
        for name in spec['outputs']:
            require(not (root / name).exists(), 'media_output_already_exists')
    else:
        # A review task binds an existing parent output rather than creating a
        # new media file; any brand-new output is not allowed.
        parent_outputs = {name for dep in spec['dependencies']
                          for name in (meta.get('media_contracts', {}).get(dep, {}).get('outputs') or [])}
        for name in spec['outputs']:
            require(not (root / name).exists() or name in parent_outputs,
                    'media_output_already_exists')
    inputs = _inputs(root, spec)
    digest = canonical_sha256(spec)
    meta.setdefault('media_contracts', {})[task_id] = spec
    meta.setdefault('media_input_pins', {})[task_id] = inputs
    meta.setdefault('media_contract_digests', {})[task_id] = digest
    return {'ok': True, 'task_id': task_id, 'contract_sha256': digest, 'inputs': inputs}


def issue_contract(run_dir, task_id, spec):
    """Trusted supervisor issuance: bind a media contract and input hashes.

    The task must already exist in the private ledger and still be queued for
    dispatch. Expected outputs must not exist yet and all declared inputs must
    be present inside the isolated target. Writes only private run metadata.
    """
    with _run_lock(Path(run_dir)):
        run_dir, meta, ledger = _read_run(run_dir)
        task = (ledger.get('tasks') or {}).get(task_id)
        require(isinstance(task, dict), 'unknown_task')
        require(task.get('state') in ('queued', 'needs_approval'), 'media_contract_too_late')
        require(task_id not in (meta.get('media_contracts') or {}), 'media_contract_exists')
        root = Path(meta['target_path']).resolve()
        require(not run_dir.resolve().is_relative_to(root), 'unisolated_media')
        result = attach_contract(meta, ledger, task_id, spec)
        meta['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        write_json_private(run_dir / 'run.json', meta)
        return result


def issue_pin(run_dir, task_id):
    """Trusted supervisor issuance: pin one complete independent review.

    Validates the receipt, binding, proof files, criteria, reviewer identity
    and exact output/input hashes before storing the receipt digest. A task
    without full independent evidence is refused; an honest failing review
    task can still be pinned so its rejection is authenticated.
    """
    with _run_lock(Path(run_dir)):
        run_dir, meta, ledger = _read_run(run_dir)
        task = (ledger.get('tasks') or {}).get(task_id)
        require(isinstance(task, dict), 'unknown_task')
        require(task.get('state') == 'review', 'task_not_in_review')
        require(task_id not in (meta.get('media_pins') or {}), 'media_pin_exists')
        try:
            decision = _verify(run_dir, meta, ledger, task, False, (), require_pin=False)
        except Hold:
            raise
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
                RecursionError, RuntimeError) as exc:
            raise Hold('invalid_media_evidence') from exc
        require(isinstance(decision, dict), 'media_not_scoped')
        meta.setdefault('media_pins', {})[task_id] = decision['pin']
        meta['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        write_json_private(run_dir / 'run.json', meta)
        return {'ok': True, 'task_id': task_id, 'pin': decision['pin'],
                'decision': decision}


def select_artifact(run_dir, task_id):
    """Return exactly one finished, eligible output artifact and its digest.

    Re-verifies the completed task, its independent evidence and whole parent
    chain from disk; stale, unpinned or ambiguous outputs fail closed.
    """
    try:
        run_dir, meta, ledger = _read_run(run_dir)
        task = (ledger.get('tasks') or {}).get(task_id)
        require(isinstance(task, dict), 'unknown_task')
        require(task.get('state') == 'completed' and task.get('last_check_pass') is True,
                'task_not_completed')
        require(task.get('kind') == 'work', 'not_work_artifact')
        spec = contract(meta, task)
        require(len(spec['outputs']) == 1, 'ambiguous_media_outputs')
        decision = verify(run_dir, meta, ledger, task, True)
        require(isinstance(decision, dict) and decision.get('eligible') is True,
                'media_ineligible')
        name = spec['outputs'][0]
        root = Path(meta['target_path']).resolve()
        path = file_at(root, name)
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        require(digest == decision['outputs'][name], 'media_changed_during_selection')
        return {
            'ok': True,
            'run_id': meta.get('run_id'),
            'task_id': task_id,
            'path': str(path),
            'relative_path': name,
            'sha256': digest,
            'bytes': len(data),
            'pin': decision['pin'],
            'criteria': decision['criteria'],
            'contract_sha256': decision['contract_sha256'],
        }
    except Hold:
        raise
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            RecursionError, RuntimeError) as exc:
        raise Hold('invalid_media_evidence') from exc


def hold(task, reason):
    task.update(last_check_pass=False, blocker=reason, media_required=True, media_eligible=False)
    if task['state'] == 'completed':
        task['state'] = 'review'
    return {'ok': False, 'error': reason, 'check': 'hold', 'eligible': False}
