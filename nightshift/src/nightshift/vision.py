"""Controller-side local vision review with a known-image positive control."""

from __future__ import annotations

import base64
import json
import os
import secrets
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from . import admission
from .config import load_models, resolve_endpoint
from .paths import LabPaths, sha256_file


class VisionUnavailable(RuntimeError):
    pass


def _chat(paths: LabPaths, alias: str, content: list[dict], max_tokens: int, expected=None) -> dict:
    resident = admission.current_resident()
    if expected and resident['id'] != expected:
        raise VisionUnavailable('reviewer changed; owner handoff required')
    endpoint = resolve_endpoint(paths, alias)
    models = load_models(paths)
    entry = (models.get('models') or {}).get(alias) or {}
    model_id = str(entry.get('model_id') or '')
    key_path = os.path.expanduser(str(entry.get('key_path') or ''))
    if not model_id or not os.path.isfile(key_path):
        raise VisionUnavailable('model alias or key missing')
    key = Path(key_path).read_text(encoding='utf-8').strip()
    request_id = 'vision-' + secrets.token_hex(6)
    outcome = 'failed'
    lease = admission.acquire(request_id, str(resident['id']), max_tokens,
                              deadline_s=180, wait_s=10.0, priority='fast')
    try:
        body = json.dumps({
            'model': model_id,
            'messages': [{'role': 'user', 'content': content}],
            'max_tokens': max_tokens, 'stream': False,
        }).encode()
        request = urllib.request.Request(endpoint.rstrip('/') + '/chat/completions',
                                         data=body, headers={
                                             'Content-Type': 'application/json',
                                             'x-bf-vk': key})
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                data = json.loads(response.read().decode('utf-8'))
                outcome = 'completed'
        except Exception as error:  # noqa: BLE001
            raise VisionUnavailable(f'vision request failed: {error}') from error
    finally:
        lease.release(outcome)
    message = ((data.get('choices') or [{}])[0].get('message') or {})
    text = (message.get('content') or '').strip()
    if not text:
        raise VisionUnavailable('vision model returned no content')
    return {'text': text, 'usage': data.get('usage'), 'model': resident.get('id'),
            'served_by_bifrost': model_id, 'request_id': request_id}


def positive_control(paths: LabPaths, alias: str = 'deepseek') -> dict:
    """Generate labeled colors/positions and prove pixels arrive (not text-only)."""
    with tempfile.TemporaryDirectory(prefix='nightshift-vision-') as tmp:
        image = Path(tmp) / 'control.png'
        subprocess.run([
            '/usr/bin/ffmpeg', '-v', 'error', '-y', '-f', 'lavfi',
            '-i', 'color=c=white:s=512x512:d=1', '-vf',
            'drawbox=x=40:y=40:w=160:h=160:color=red:t=fill,'
            'drawbox=x=320:y=320:w=160:h=160:color=blue:t=fill,'
            'drawbox=x=180:y=190:w=150:h=150:color=yellow:t=fill',
            '-frames:v', '1', str(image)], check=True, timeout=60)
        digest = sha256_file(image)
        b64 = base64.b64encode(image.read_bytes()).decode('ascii')
        started = time.monotonic()
        result = _chat(paths, alias, [
            {'type': 'text', 'text': 'Look at the attached image. Name the colors and rough '
                                     'positions of the three squares in one short sentence.'},
            {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + b64}},
        ], 300)
        elapsed = round(time.monotonic() - started, 2)
    text = result['text'].lower()
    required = ['red', 'blue', 'yellow']
    if not all(word in text for word in required):
        raise VisionUnavailable(f'positive control failed: {result["text"]}')
    return {'ok': True, 'control_sha256': digest, 'response': result['text'],
            'model': result['model'], 'usage': result['usage'], 'elapsed_s': elapsed,
            'request_id': result['request_id']}


def review_image(paths: LabPaths, image: str | Path, brief: str, question: str,
                 alias: str = 'deepseek') -> dict:
    "Send screenshot pixels to the verified local vision model in a separate context."""
    target = Path(image)
    if not target.is_file() or target.is_symlink():
        raise VisionUnavailable('image missing or linked')
    if len(target.read_bytes()) > 8 * 1024 * 1024:
        raise VisionUnavailable('image too large')
    suffix = target.suffix.lower().lstrip('.')
    mime = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
            'webp': 'image/webp'}.get(suffix)
    if not mime:
        raise VisionUnavailable('unsupported image type')
    b64 = base64.b64encode(target.read_bytes()).decode('ascii')
    result = _chat(paths, alias, [
        {'type': 'text', 'text': f'Design brief: {brief}\n\nTask: {question}\n'
                                 'Return specific findings with severity and region. '
                                 'Do not assume anything not visible.'},
        {'type': 'image_url', 'image_url': {'url': f'data:{mime};base64,{b64}'}},
    ], 500)
    return {'reviewed': True, 'image_sha256': sha256_file(target),
            'model': result['model'], 'findings': result['text'],
            'usage': result['usage'], 'request_id': result['request_id']}
