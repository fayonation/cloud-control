"""Controller-side media allowlist, output approval, references and artifacts.

The worker only sees a narrow Unix socket and read-only hash-checked
references. Media operations are fixed executors, never a shell or a proxy to
service sockets or GPU management. Output is limited to one freshly approved
directory per run.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import stat
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from . import admission
from .paths import LabPaths, atomic_write, canonical, is_within, safe_relative, sha256_file

DEFAULT_OUTPUT_ROOT = os.path.expanduser('~/Desktop/Visual AI Outputs/NightShift')
SERVICES = frozenset({'image', 'video', 'audio', 'plate', 'publish', 'synthetic', 'status', 'retrieve', 'tts'})
KINDS = {'image': 'still', 'still': 'still', 'video': 'video', 'audio': 'audio'}
ID_RE = re.compile(r'^[0-9]{2}$')
IMAGE_PRESETS = frozenset({'sd15', 'z-image', 'flux3', 'qwen'})
STATUSES = frozenset({'unstarted', 'blocked', 'failed', 'partial', 'verified'})
LOCAL_BIN = os.path.expanduser('~/.local/bin')
SPEECH = os.path.join(LOCAL_BIN, 'speech')
VOICE_RE = re.compile(r'^[a-z0-9_-]{1,32}$')
TAKE_RE = re.compile(r'^take-[0-9]{2}$')
REL_RE = re.compile(r'^[A-Za-z0-9._\-/]+$')
MAX_MESSAGE = 512 * 1024
FFMPEG = '/usr/bin/ffmpeg'
FFPROBE = '/usr/bin/ffprobe'
AI_IMAGE = os.path.join(LOCAL_BIN, 'ai-image')
AI_VIDEO = os.path.join(LOCAL_BIN, 'ai-video')
STUDIO_AUDIO = os.path.join(LOCAL_BIN, 'studio-audio')
STUDIO_PLATE = os.path.join(LOCAL_BIN, 'studio-plate')


class MediaError(Exception):
    """A media request or approval violates the contract."""


def output_root(paths: LabPaths) -> Path:
    import tomllib
    config = paths.root / 'config' / 'lab.toml'
    try:
        with open(config, 'rb') as handle:
            data = tomllib.load(handle)
        value = (data.get('media') or {}).get('output_root') or DEFAULT_OUTPUT_ROOT
    except (OSError, tomllib.TOMLDecodeError):
        value = DEFAULT_OUTPUT_ROOT
    return canonical(os.path.expanduser(value))


def approve_output(paths: LabPaths, run_id: str, output_dir: str,
                   services: list[str] | None = None,
                   references: list[dict] | None = None) -> dict:
    """Controller-only approval of one fresh output directory for a run."""
    root = output_root(paths)
    target = canonical(output_dir)
    if not str(output_dir).startswith('/'):
        raise MediaError('output directory must be absolute')
    if not is_within(target, root):
        raise MediaError(f'output directory must be under {root}')
    if target.parent != root:
        raise MediaError('output directory must be a direct child of the approved root named <run-id>')
    if target.name != run_id:
        raise MediaError('output directory basename must equal the run id')
    if target.exists() or target.is_symlink():
        raise MediaError('approved output directory must be fresh (absent)')
    services = list(services or [])
    if any(service not in SERVICES for service in services):
        raise MediaError('unknown media service in approval')
    refs = []
    names = set()
    for item in references or []:
        if not isinstance(item, dict) or not isinstance(item.get('name'), str):
            raise MediaError('invalid reference entry')
        name = item['name']
        if not re.match(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$', name) or name in names:
            raise MediaError('invalid or duplicate reference name')
        host_path = canonical(item.get('path', ''))
        if not host_path.is_file() or host_path.is_symlink() or not is_within(host_path, host_path.parent):
            raise MediaError('reference must be a regular non-linked file')
        expected = str(item.get('sha256') or '')
        actual = sha256_file(host_path)
        if not re.fullmatch(r'[0-9a-f]{64}', expected) or expected != actual:
            raise MediaError(f'reference hash mismatch: {name}')
        refs.append({'name': name, 'path': str(host_path), 'sha256': actual,
                     'size': host_path.stat().st_size})
        names.add(name)
    record = {
        'run_id': run_id,
        'output_dir': str(target),
        'output_root': str(root),
        'services': services,
        'references': refs,
        'approved_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
    }
    path = paths.run(run_id) / 'media-approval.json'
    atomic_write(path, json.dumps(record, indent=2, sort_keys=True), mode=0o600)
    return record


def load_approval(paths: LabPaths, run_id: str) -> dict:
    path = paths.run(run_id) / 'media-approval.json'
    if path.is_symlink() or not path.is_file():
        raise MediaError('no approved output mapping for this run')
    record = json.loads(path.read_text(encoding='utf-8'))
    if record.get('run_id') != run_id:
        raise MediaError('approval run id mismatch')
    root = output_root(paths)
    target = canonical(record.get('output_dir', ''))
    if target.name != run_id or target.parent != root or record.get('output_root') != str(root):
        raise MediaError('approval output directory no longer matches the approved root')
    for item in record.get('references') or []:
        host_path = canonical(item.get('path', ''))
        if not host_path.is_file() or host_path.is_symlink():
            raise MediaError(f"reference missing: {item.get('name')}")
        if sha256_file(host_path) != item.get('sha256'):
            raise MediaError(f"reference changed: {item.get('name')}")
    return record


def reference_mounts(approval: dict) -> list[str]:
    refs = approval.get('references') or []
    if not refs:
        return []
    mounts = ['--dir', '/references']
    for item in refs:
        mounts += ['--ro-bind', item['path'], '/references/' + item['name']]
    return mounts


def _run(argv: list[str], timeout: int = 1200, env: dict | None = None) -> subprocess.CompletedProcess:
    base = {'PATH': '/usr/bin:/bin:' + LOCAL_BIN, 'HOME': os.path.expanduser('~'),
            'LANG': 'C.UTF-8', 'TMPDIR': '/tmp'}
    if env:
        base.update(env)
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                          check=False, env=base)


def verify_media(path: str | Path, kind: str | None = None) -> dict:
    """FFprobe streams and full FFmpeg decode with bounded checks."""
    target = Path(path)
    if not target.is_file() or target.is_symlink():
        raise MediaError('media file missing or linked')
    probe = _run([FFPROBE, '-v', 'error', '-count_frames', '-show_streams',
                  '-show_format', '-of', 'json', str(target)], timeout=120)
    if probe.returncode != 0:
        return {'ok': False, 'reason': 'ffprobe failed', 'stderr': probe.stderr[-500:]}
    try:
        info = json.loads(probe.stdout)
    except ValueError:
        return {'ok': False, 'reason': 'ffprobe invalid json'}
    streams = info.get('streams') or []
    video = next((s for s in streams if s.get('codec_type') == 'video'), None)
    audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    decode = _run([FFMPEG, '-v', 'error', '-xerror', '-i', str(target), '-f', 'null', '-'], timeout=300)
    result = {
        'ok': decode.returncode == 0,
        'kind': kind or ('video' if video else 'audio'),
        'size': target.stat().st_size,
        'sha256': sha256_file(target),
        'decode_ok': decode.returncode == 0,
        'streams': len(streams),
        'format': info.get('format', {}).get('format_name'),
        'duration': float(info.get('format', {}).get('duration') or 0),
    }
    if decode.returncode != 0:
        result['reason'] = 'decode failed'
        result['stderr'] = decode.stderr[-500:]
    if video:
        result.update({
            'width': video.get('width'), 'height': video.get('height'),
            'codec': video.get('codec_name'), 'pix_fmt': video.get('pix_fmt'),
            'fps': video.get('avg_frame_rate'), 'frames': video.get('nb_read_frames'),
        })
    if audio:
        result.update({'audio_codec': audio.get('codec_name'),
                       'sample_rate': audio.get('sample_rate')})
    if result['kind'] == 'still':
        result['ok'] = result['ok'] and bool(video) and video.get('codec_name') in (
            'png', 'mjpeg', 'webp', 'bmp', 'gif')
    elif result['kind'] == 'video':
        result['ok'] = result['ok'] and video is not None and video.get('codec_name') == 'h264' \
            and video.get('pix_fmt') == 'yuv420p'
    elif result['kind'] == 'audio':
        result['ok'] = result['ok'] and audio is not None
    return result


class ArtifactLedger:
    def __init__(self, approval: dict) -> None:
        self.dir = Path(approval['output_dir'])
        self.run_id = approval['run_id']
        self.path = self.dir / 'manifest.json'
        self.lock = threading.Lock()

    def _load(self) -> dict:
        if self.path.is_file():
            return json.loads(self.path.read_text(encoding='utf-8'))
        return {'run_id': self.run_id, 'output_dir': str(self.dir), 'entries': {}, 'updated': None}

    def update(self, card_id: str | None, take: str | None, **fields) -> None:
        if not card_id or not take:
            return
        if not ID_RE.match(card_id) or not TAKE_RE.match(take):
            raise MediaError('invalid card id or take id')
        with self.lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            data = self._load()
            entry = data['entries'].setdefault(card_id, {}).setdefault(take, {})
            if entry.get('screen') and 'screen' not in fields:
                raise MediaError('screened take is immutable; use a new take')
            entry.update(fields)
            entry['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            data['updated'] = entry['updated_at']
            atomic_write(self.path, json.dumps(data, indent=2, sort_keys=True))


def _safe_rel(rel) -> str:
    if not isinstance(rel, str) or not rel or not REL_RE.match(rel):
        raise MediaError('invalid relative path')
    parts = Path(rel).parts
    if any(part in ('.', '..') for part in parts) or rel.startswith('/'):
        raise MediaError('path escapes output directory')
    return rel


def _bounded_int(value, low, high, what):
    if type(value) is not int or not low <= value <= high:
        raise MediaError(f'invalid {what}')
    return value


class MediaBroker:
    """Narrow controller-side socket. One JSON request, one JSON reply."""

    def __init__(self, paths: LabPaths, run_id: str, workspace: str | Path,
                 lease=None) -> None:
        self.paths = paths
        self.run_id = run_id
        self.lease = lease
        self.workspace = canonical(workspace)
        self.approval = load_approval(paths, run_id)
        self.outdir = canonical(self.approval['output_dir'])
        self.ledger = ArtifactLedger(self.approval)
        paths.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._dir = tempfile.mkdtemp(prefix='media-', dir=str(paths.runtime))
        os.chmod(self._dir, 0o700)
        self.socket_path = os.path.join(self._dir, 'media.sock')
        self.server = socketserver.ThreadingUnixStreamServer(
            self.socket_path, _MediaHandler, bind_and_activate=False)
        self.server.broker = self
        self.thread: threading.Thread | None = None
        self.identity = None

    def start(self) -> str:
        if os.path.lexists(self.socket_path):
            raise MediaError('socket path exists')
        self.server.server_bind()
        self.identity = os.lstat(self.socket_path)
        os.chmod(self.socket_path, 0o600)
        self.server.server_activate()
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self.socket_path

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        if (self.identity is not None and os.path.lexists(self.socket_path)
                and os.path.samestat(self.identity, os.lstat(self.socket_path))):
            os.unlink(self.socket_path)
        try:
            os.rmdir(self._dir)
        except OSError:
            pass

    @contextlib.contextmanager
    def _gpu_window(self, op: str):
        """Run a GPU media op inside the canonical leased GPU window.

        The task's admission slot is suspended for the duration so the window
        owner (llm-render-switcher/gpu_window) can drain, pause admission, idle-stop
        the resident LLM, run ComfyUI, then restore the resident; the slot is
        re-acquired before the worker gets its reply.
        """
        import sys
        path = str(Path.home() / ".agents" / "scripts" / "llm-render-switcher")
        if path not in sys.path:
            sys.path.insert(0, path)
        import gpu_window as gw
        with admission.gpu_slot(self.lease):
            with gw.window(f"nightshift media {op}", ttl=120.0, idle_wait=600.0,
                           start_comfy=False, restore=True, release_comfy=True,
                           say=gw.stderr_say):
                yield

    def handle(self, request) -> dict:
        if not isinstance(request, dict) or not isinstance(request.get('op'), str):
            raise MediaError('malformed request')
        op = request['op']
        if op not in self.approval.get('services', []):
            raise MediaError(f'media operation not approved: {op}')
        card_id = request.get('id')
        take = request.get('take')
        if card_id is not None and not ID_RE.match(str(card_id)):
            raise MediaError('invalid card id')
        if take is not None and not TAKE_RE.match(str(take)):
            raise MediaError('invalid take id')
        if op == 'publish':
            return self._publish(request)
        if op == 'synthetic':
            return self._synthetic(request)
        if op == 'status':
            return self._status(request)
        if op == 'retrieve':
            return self._retrieve(request)
        if op == 'tts':
            return self._tts(request)
        if op == 'image':
            return self._generative(request, 'image', AI_IMAGE)
        if op == 'video':
            return self._generative(request, 'video', AI_VIDEO)
        if op == 'audio':
            return self._generative(request, 'audio', STUDIO_AUDIO)
        if op == 'plate':
            return self._plate(request)
        raise MediaError('unknown operation')

    def _refresh_gallery(self) -> None:
        try:
            from .gallery import build_gallery
            build_gallery(self.paths, self.run_id)
        except Exception:
            pass

    def _status(self, request: dict) -> dict:
        status = request.get('status')
        if status not in STATUSES:
            raise MediaError('invalid status')
        card_id, take = request.get('id'), request.get('take')
        if not card_id or not take:
            raise MediaError('status requires id and take')
        if status == 'verified':
            # A status row cannot claim verified; only a trusted artifact
            # publish/generation record can mark a take verified.
            raise MediaError('verified status requires a verified artifact')
        fields = {'status': status, 'reason': str(request.get('reason') or '')[:500]}
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        fields['updated_at'] = now
        for key in ('title', 'question', 'prompt_source', 'kind'):
            if request.get(key) is not None:
                fields[key] = str(request[key])[:500]
        if request.get('meta') is not None:
            if not isinstance(request.get('meta'), dict):
                raise MediaError('invalid meta')
            fields['meta'] = request['meta']
        self.ledger.update(card_id, take, **fields)
        self._refresh_gallery()
        return {'ok': True, 'status': status, 'path': None}

    def _retrieve(self, request: dict) -> dict:
        source_rel = _safe_rel(request.get('source_rel'))
        src = self.outdir / source_rel
        cur = self.outdir
        for part in Path(source_rel).parts:
            cur = cur / part
            if cur.is_symlink():
                raise MediaError('linked output path rejected')
        if not src.is_file() or src.stat().st_size > 128 * 1024 * 1024:
            raise MediaError('source missing or too large')
        dest_rel = _safe_rel(request.get('dest_rel'))
        cur = self.workspace
        for part in Path(dest_rel).parts:
            cur = cur / part
            if cur.is_symlink():
                raise MediaError('linked workspace path rejected')
        dest = safe_relative(self.workspace, dest_rel)
        if dest.exists() or dest.is_symlink():
            raise MediaError('retrieve destination already exists')
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        return {'ok': True, 'status': 'retrieved', 'path': dest_rel,
                'sha256': sha256_file(dest), 'size': dest.stat().st_size}

    def _tts(self, request: dict) -> dict:
        started = time.monotonic()
        if not Path(SPEECH).is_file():
            raise MediaError('speech tool unavailable')
        text = request.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 500:
            raise MediaError('invalid narration text')
        voice = request.get('voice', 'ryan')
        if not isinstance(voice, str) or not VOICE_RE.match(voice):
            raise MediaError('invalid voice')
        rel, target = self._dest(request.get('dest_rel'))
        if not rel.lower().endswith('.wav'):
            raise MediaError('tts destination must be .wav')
        paths = self.paths
        paths.runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmpdir = tempfile.mkdtemp(prefix='tts-', dir=str(paths.runtime))
        raw = Path(tmpdir) / 'raw.wav'
        try:
            done = _run([SPEECH, 'tts', 'qwen3-tts-0.6b', '--device', 'cpu',
                         '--voice', voice, '-o', str(raw), '--', text.strip()], timeout=180)
            if done.returncode != 0 or not raw.is_file() or raw.stat().st_size == 0:
                reason = (done.stderr or done.stdout)[-400:]
                return self._record(request, rel, target, {}, status='failed',
                                    elapsed=time.monotonic() - started,
                                    reason='tts failed: ' + reason)
            conv = _run([FFMPEG, '-v', 'error', '-y', '-i', str(raw),
                         '-ar', '48000', '-ac', '2', '-c:a', 'pcm_s16le', str(target)], timeout=120)
            if conv.returncode != 0 or not target.is_file():
                return self._record(request, rel, target, {}, status='failed',
                                    elapsed=time.monotonic() - started,
                                    reason='tts conversion failed: ' + conv.stderr[-300:])
        finally:
            try:
                import shutil as _shutil
                _shutil.rmtree(tmpdir, ignore_errors=True)
            except Exception:
                pass
        info = verify_media(target, 'audio')
        status = 'verified' if info.get('ok') else 'partial'
        reason = '' if info.get('ok') else info.get('reason', 'verification failed')
        return self._record(request, rel, target, info, status=status,
                            elapsed=time.monotonic() - started, reason=reason)

    def _dest(self, rel: str) -> tuple[str, Path]:
        rel = _safe_rel(rel)
        target = self.outdir / rel
        if not is_within(target.parent, self.outdir):
            raise MediaError('destination escapes output directory')
        if target.exists() or target.is_symlink():
            raise MediaError('destination already exists; use a new take')
        target.parent.mkdir(parents=True, exist_ok=True)
        return rel, target

    def _record(self, request: dict, rel: str, target: Path, info: dict, *,
                status: str, elapsed: float, reason: str = '') -> dict:
        kind = request.get('kind') or 'video'
        result = {
            'ok': status == 'verified',
            'status': status,
            'path': rel,
            'sha256': info.get('sha256') if target.is_file() else None,
            'size': info.get('size') if target.is_file() else None,
            'media': info,
            'reason': reason,
            'elapsed_s': round(elapsed, 3),
        }
        fields = {
            'status': status, 'reason': reason, 'path': rel,
            'sha256': result['sha256'], 'size': result['size'],
            'kind': kind, 'media': info, 'elapsed_s': round(elapsed, 3),
            'meta': request.get('meta') or {},
        }
        if request.get('title') is not None:
            fields['title'] = str(request['title'])[:300]
        if request.get('question') is not None:
            fields['question'] = str(request['question'])[:500]
        if request.get('prompt_source') is not None:
            fields['prompt_source'] = str(request['prompt_source'])[:500]
        self.ledger.update(request.get('id'), request.get('take'), **fields)
        self._refresh_gallery()
        return result

    def _publish(self, request: dict) -> dict:
        started = time.monotonic()
        source_rel = _safe_rel(request.get('source_rel'))
        # No symlinked path component may be followed.
        cur = self.workspace
        for part in Path(source_rel).parts:
            cur = cur / part
            if cur.is_symlink():
                raise MediaError('source must be a regular file in the run workspace')
        src = safe_relative(self.workspace, source_rel)
        if src.is_symlink() or not src.is_file():
            raise MediaError('source must be a regular file in the run workspace')
        rel, target = self._dest(request.get('dest_rel'))
        shutil.copy2(src, target)
        if str(request.get('kind') or '') == 'source':
            return {'ok': True, 'status': 'stored', 'path': rel,
                    'sha256': sha256_file(target), 'size': target.stat().st_size,
                    'elapsed_s': round(time.monotonic() - started, 3)}
        raw_kind = str(request.get('kind') or 'video')
        if raw_kind not in set(KINDS) | {'source'}:
            raise MediaError('invalid media kind')
        kind = KINDS.get(raw_kind, 'video')
        info = verify_media(target, kind)
        status = 'verified' if info.get('ok') else 'partial'
        reason = '' if info.get('ok') else info.get('reason', 'media check failed')
        return self._record(request, rel, target, info, status=status,
                            elapsed=started and time.monotonic() - started, reason=reason)

    def _synthetic(self, request: dict) -> dict:
        started = time.monotonic()
        rel, target = self._dest(request.get('dest_rel'))
        kind = KINDS.get(str(request.get('kind') or 'video'), 'video')
        if kind == 'still':
            width = _bounded_int(request.get('width', 320), 16, 4096, 'width')
            height = _bounded_int(request.get('height', 320), 16, 4096, 'height')
            argv = [FFMPEG, '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    f'color=c=navy:s={width}x{height}:d=1', '-frames:v', '1', str(target)]
        elif kind == 'video':
            width = _bounded_int(request.get('width', 320), 16, 3840, 'width')
            height = _bounded_int(request.get('height', 180), 16, 2160, 'height')
            seconds = request.get('seconds', 2)
            if type(seconds) not in (int, float) or not 0.2 <= seconds <= 120:
                raise MediaError('invalid seconds')
            fps = _bounded_int(request.get('fps', 24), 1, 60, 'fps')
            argv = [FFMPEG, '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', f'testsrc2=size={width}x{height}:rate={fps}:duration={seconds}',
                    '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={seconds}',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-r', str(fps),
                    '-c:a', 'aac', '-ar', '48000', '-shortest', str(target)]
        else:
            seconds = request.get('seconds', 1)
            if type(seconds) not in (int, float) or not 0.1 <= seconds <= 600:
                raise MediaError('invalid seconds')
            argv = [FFMPEG, '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    f'sine=frequency=440:sample_rate=48000:duration={seconds}',
                    '-c:a', 'pcm_s16le', str(target)]
        done = _run(argv, timeout=120)
        elapsed = time.monotonic() - started
        if done.returncode != 0 or not target.is_file():
            ok = self._record(request, rel, target, {}, status='failed', elapsed=elapsed,
                              reason='synthetic generation failed: ' + done.stderr[-300:])
            raise MediaError(ok['reason'])
        info = verify_media(target, kind)
        status = 'verified' if info.get('ok') else 'partial'
        reason = '' if info.get('ok') else info.get('reason', 'verification failed')
        return self._record(request, rel, target, info, status=status, elapsed=elapsed, reason=reason)

    def _plate(self, request: dict) -> dict:
        started = time.monotonic()
        if not Path(STUDIO_PLATE).is_file():
            raise MediaError('plate tool unavailable')
        prompt = request.get('prompt')
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
            raise MediaError('invalid prompt')
        name = request.get('reference')
        refs = {item['name']: item for item in self.approval.get('references') or []}
        if name not in refs:
            raise MediaError('reference not approved for this run')
        rel, target = self._dest(request.get('dest_rel'))
        if not rel.lower().endswith('.png'):
            raise MediaError('plate destination must be a png')
        mode = 'product' if request.get('mode', 'product') == 'product' else 'image'
        argv = [STUDIO_PLATE, '--prompt', prompt, '--out', str(target),
                '--' + mode, refs[name]['path']]
        if request.get('seed') is not None:
            argv += ['--seed', str(_bounded_int(request['seed'], 0, 2**31 - 1, 'seed'))]
        if request.get('steps') is not None:
            argv += ['--steps', str(_bounded_int(request['steps'], 1, 100, 'steps'))]
        try:
            with self._gpu_window('plate'):
                done = _run(argv, timeout=1800)
        except Exception as error:
            elapsed = time.monotonic() - started
            self._record(request, rel, target, {}, status='failed', elapsed=elapsed, reason=str(error))
            raise MediaError(str(error)) from error
        elapsed = time.monotonic() - started
        if done.returncode != 0 or not target.is_file():
            reason = (done.stderr or done.stdout)[-400:]
            self._record(request, rel, target, {}, status='failed', elapsed=elapsed,
                         reason='plate failed: ' + reason)
            raise MediaError('plate failed')
        info = verify_media(target, 'still')
        status = 'verified' if info.get('ok') else 'partial'
        reason = '' if info.get('ok') else info.get('reason', 'verification failed')
        meta = dict(request.get('meta') or {})
        meta.setdefault('reference', name)
        meta.setdefault('reference_sha256', refs[name]['sha256'])
        request = {**request, 'meta': meta}
        return self._record(request, rel, target, info, status=status, elapsed=elapsed, reason=reason)

    def _generative(self, request: dict, op: str, binary: str) -> dict:
        started = time.monotonic()
        if not Path(binary).is_file():
            raise MediaError(f'{op} tool unavailable')
        prompt = request.get('prompt')
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
            raise MediaError('invalid prompt')
        rel, target = self._dest(request.get('dest_rel'))
        if op == 'image':
            preset = request.get('preset', 'sd15')
            if preset not in IMAGE_PRESETS:
                raise MediaError('image preset not approved')
            argv = [binary, '--prompt', prompt, '--out', str(target), '--preset', preset]
            if request.get('style') is not None:
                if not isinstance(request['style'], str) or not re.match(r'^[A-Za-z0-9_-]{1,40}$', request['style']):
                    raise MediaError('invalid style')
                argv += ['--style', request['style']]
            if request.get('width') is not None:
                argv += ['--width', str(_bounded_int(request['width'], 16, 4096, 'width'))]
            if request.get('height') is not None:
                argv += ['--height', str(_bounded_int(request['height'], 16, 4096, 'height'))]
            if request.get('seed') is not None:
                argv += ['--seed', str(_bounded_int(request['seed'], 0, 2**31 - 1, 'seed'))]
            kind = 'still'
        elif op == 'video':
            argv = [binary, '--prompt', prompt, '--out', str(target)]
            if request.get('width') is not None:
                argv += ['--width', str(_bounded_int(request['width'], 16, 3840, 'width'))]
            if request.get('height') is not None:
                argv += ['--height', str(_bounded_int(request['height'], 16, 2160, 'height'))]
            if request.get('frames') is not None:
                argv += ['--frames', str(_bounded_int(request['frames'], 1, 2400, 'frames'))]
            if request.get('fps') is not None:
                argv += ['--fps', str(_bounded_int(request['fps'], 1, 60, 'fps'))]
            if request.get('seed') is not None:
                argv += ['--seed', str(_bounded_int(request['seed'], 0, 2**31 - 1, 'seed'))]
            kind = 'video'
        else:
            seconds = request.get('seconds', 2)
            if type(seconds) not in (int, float) or not 0.5 <= seconds <= 600:
                raise MediaError('invalid seconds')
            argv = [binary, '--seconds', str(seconds), '--out', str(target)]
            if request.get('seed') is not None:
                argv += ['--seed', str(_bounded_int(request['seed'], 0, 2**31 - 1, 'seed'))]
            kind = 'audio'
        try:
            if op in ('image', 'video'):
                with self._gpu_window(op):
                    done = _run(argv, timeout=1800)
            else:
                done = _run(argv, timeout=1800)
        except Exception as error:
            elapsed = time.monotonic() - started
            self._record(request, rel, target, {}, status='failed', elapsed=elapsed,
                         reason=str(error))
            raise MediaError(str(error)) from error
        elapsed = time.monotonic() - started
        if done.returncode != 0 or not target.is_file():
            reason = (done.stderr or done.stdout)[-400:]
            self._record(request, rel, target, {}, status='failed', elapsed=elapsed,
                         reason=f'{op} failed: {reason}')
            raise MediaError(f'{op} failed')
        info = verify_media(target, kind)
        status = 'verified' if info.get('ok') else 'partial'
        reason = '' if info.get('ok') else info.get('reason', 'verification failed')
        meta = dict(request.get('meta') or {})
        for line in reversed((done.stdout or '').splitlines()):
            try:
                summary = json.loads(line)
            except ValueError:
                continue
            if isinstance(summary, dict) and summary.get('ok'):
                for key in ('prompt_id', 'workflow', 'settings', 'device', 'seconds'):
                    if key in summary:
                        meta.setdefault(key, summary[key])
                meta.setdefault('model', request.get('preset') if op == 'image' else op)
                break
        request = {**request, 'meta': meta}
        return self._record(request, rel, target, info, status=status, elapsed=elapsed, reason=reason)


def _recv_exact(conn, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise MediaError('short read')
        data.extend(chunk)
    return bytes(data)


class _MediaHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        broker: MediaBroker = self.server.broker
        self.request.settimeout(1900)
        try:
            header = _recv_exact(self.request, 4)
            length, = struct.unpack('>I', header)
            if length > MAX_MESSAGE:
                raise MediaError('request too large')
            request = json.loads(_recv_exact(self.request, length).decode('utf-8'))
            reply = broker.handle(request)
        except Exception as error:  # noqa: BLE001 - narrow refusal to the worker
            reply = {'ok': False, 'status': 'blocked', 'reason': str(error)[:500]}
        payload = json.dumps(reply, sort_keys=True).encode('utf-8')
        self.request.sendall(struct.pack('>I', len(payload)) + payload)
