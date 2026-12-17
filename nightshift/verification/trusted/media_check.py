#!/usr/bin/env python3
"""Trusted independent artifact checks for media tasks (sandbox-side)."""
from __future__ import annotations
import argparse, hashlib, json, subprocess, sys
from fractions import Fraction
from pathlib import Path


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def fail(msg: str) -> None:
    print('MEDIA_CHECK_FAIL: ' + msg, file=sys.stderr)
    raise SystemExit(1)


def parse_rate(text: str) -> float:
    try:
        return float(Fraction(text))
    except Exception:
        fail('bad frame rate ' + repr(text))
        return 0.0


def check_still(args) -> None:
    path = Path(args.path)
    if not path.is_file():
        fail(f'missing still {path}')
    try:
        from PIL import Image
        with Image.open(path) as img:
            img.load()
            fmt, size = img.format, img.size
    except Exception as exc:
        fail(f'still decode failed: {exc}')
        return
    if args.codec and fmt != args.codec.upper().replace('JPEG', 'JPEG'):
        if not (args.codec.lower() in ('png', 'jpg', 'jpeg') and fmt in ('PNG', 'JPEG')):
            fail(f'unexpected still codec {fmt}')
    if size != (args.width, args.height):
        fail(f'still size {size} != {(args.width, args.height)}')
    if args.min_bytes and path.stat().st_size < args.min_bytes:
        fail('still too small')
    print(json.dumps({'ok': True, 'kind': 'still', 'path': str(path), 'width': size[0],
                      'height': size[1], 'sha256': sha256(path)}))


def check_video(args) -> None:
    path = Path(args.path)
    if not path.is_file():
        fail(f'missing video {path}')
    probe = subprocess.run(['/usr/bin/ffprobe', '-v', 'error', '-count_frames',
                            '-show_streams', '-show_format', '-of', 'json', str(path)],
                           capture_output=True, text=True, timeout=120)
    if probe.returncode != 0:
        fail('ffprobe failed: ' + probe.stderr[-400:])
    info = json.loads(probe.stdout)
    streams = info.get('streams') or []
    video = next((s for s in streams if s.get('codec_type') == 'video'), None)
    audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
    if not video:
        fail('no video stream')
        return
    if video.get('codec_name') != 'h264':
        fail('video codec is not h264')
    if video.get('pix_fmt') != 'yuv420p':
        fail('pix_fmt is not yuv420p')
    if (int(video.get('width', 0)), int(video.get('height', 0))) != (args.width, args.height):
        fail(f"dimensions {(video.get('width'), video.get('height'))} != {(args.width, args.height)}")
    fps = parse_rate(video.get('avg_frame_rate') or video.get('r_frame_rate'))
    if abs(fps - args.fps) > 0.01:
        fail(f'fps {fps} != {args.fps}')
    frames = int(video.get('nb_read_frames') or 0)
    if frames != args.frames:
        fail(f'frames {frames} != {args.frames}')
    duration = float(info.get('format', {}).get('duration') or 0)
    tolerance = max(0.08, 1.0 / args.fps + 0.02)
    if abs(duration - args.seconds) > tolerance:
        fail(f'duration {duration:.3f} != {args.seconds:.3f}')
    if args.audio == 'aac':
        if not audio:
            fail('missing audio stream')
        if audio.get('codec_name') != 'aac':
            fail('audio codec is not aac')
        if str(audio.get('sample_rate')) != str(args.rate):
            fail(f"sample rate {audio.get('sample_rate')} != {args.rate}")
        if args.channels and int(audio.get('channels', 0)) != args.channels:
            fail(f"channels {audio.get('channels')} != {args.channels}")
    elif args.audio == 'none' and audio:
        fail('unexpected audio stream')
    decode = subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-xerror', '-i', str(path),
                             '-f', 'null', '-'], capture_output=True, text=True, timeout=300)
    if decode.returncode != 0:
        fail('decode failed: ' + decode.stderr[-400:])
    if args.min_bytes and path.stat().st_size < args.min_bytes:
        fail('video file too small')
    print(json.dumps({'ok': True, 'kind': 'video', 'path': str(path),
                      'width': args.width, 'height': args.height, 'frames': frames,
                      'duration': round(duration, 3), 'fps': round(fps, 3),
                      'audio': 'aac' if audio else None, 'sha256': sha256(path)}))


def check_audio(args) -> None:
    path = Path(args.path)
    if not path.is_file():
        fail(f'missing audio {path}')
    probe = subprocess.run(['/usr/bin/ffprobe', '-v', 'error', '-show_streams', '-show_format',
                            '-of', 'json', str(path)], capture_output=True, text=True, timeout=120)
    if probe.returncode != 0:
        fail('ffprobe failed')
    info = json.loads(probe.stdout)
    audio = next((s for s in (info.get('streams') or []) if s.get('codec_type') == 'audio'), None)
    if not audio:
        fail('no audio stream')
        return
    if args.rate and str(audio.get('sample_rate')) != str(args.rate):
        fail('wrong sample rate')
    if args.channels and int(audio.get('channels', 0)) != args.channels:
        fail('wrong channels')
    decode = subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-xerror', '-i', str(path),
                             '-f', 'null', '-'], capture_output=True, text=True, timeout=120)
    if decode.returncode != 0:
        fail('audio decode failed')
    if args.seconds:
        dur = float(info.get('format', {}).get('duration') or 0)
        if abs(dur - args.seconds) > 0.15:
            fail(f'audio duration {dur} != {args.seconds}')
    print(json.dumps({'ok': True, 'kind': 'audio', 'path': str(path), 'sha256': sha256(path)}))


def check_manifest(args) -> None:
    manifest = Path(args.manifest)
    if not manifest.is_file():
        fail('manifest missing')
        return
    data = json.loads(manifest.read_text())
    entry = (((data.get('entries') or {}).get(args.id) or {}).get(args.take))
    if not entry:
        fail(f'manifest row missing for {args.id}/{args.take}')
        return
    if args.status and entry.get('status') != args.status:
        fail(f"status {entry.get('status')} != {args.status}")
    if args.path:
        rel = args.path
        target = manifest.parent / rel
        if not target.is_file() or target.is_symlink():
            fail(f'missing artifact {rel}')
        elif entry.get('path') != rel:
            fail(f"entry path {entry.get('path')} != {rel}")
        elif entry.get('sha256') != sha256(target):
            fail('entry sha256 mismatch')
    if args.prompt_source:
        if entry.get('prompt_source') != args.prompt_source:
            fail('prompt_source mismatch')
        if not (manifest.parent / args.prompt_source).is_file():
            fail('prompt source file missing')
    if args.reason_contains:
        if args.reason_contains.lower() not in (entry.get('reason') or '').lower():
            fail('reason mismatch')
    if args.kind and entry.get('kind') != args.kind:
        fail(f"kind {entry.get('kind')} != {args.kind}")
    print(json.dumps({'ok': True, 'kind': 'manifest', 'row': f'{args.id}/{args.take}',
                      'status': entry.get('status')}))


def check_gallery(args) -> None:
    out = Path(args.output)
    manifest_path = out / 'manifest.json'
    if not manifest_path.is_file():
        fail('manifest missing')
        return
    if not (out / 'START-HERE.html').is_file() or not (out / 'INDEX.md').is_file():
        fail('gallery files missing')
        return
    data = json.loads(manifest_path.read_text())
    entries = data.get('entries') or {}
    rows = 0
    for card_id, takes in entries.items():
        for take, entry in takes.items():
            rows += 1
            suffix = ''
            if entry.get('status') == 'verified':
                rel = entry.get('path')
                if not rel or not (out / rel).is_file():
                    fail(f'verified artifact missing for {card_id}/{take}')
                if args.require_prompt_source:
                    ps = entry.get('prompt_source')
                    if not ps or not (out / ps).is_file():
                        fail(f'prompt_source missing for {card_id}/{take}')
                suffix = ' path'
            if entry.get('status') == 'blocked' and card_id in args.required_blocked:
                suffix = ' blocked-ok'
    if rows < args.min_rows:
        fail(f'only {rows} manifest rows')
    for card_id in args.required_blocked:
        row = (entries.get(card_id) or {}).get('take-01')
        if not row or row.get('status') != 'blocked':
            fail(f'required blocked row missing for {card_id}')
    kinds = [e.get('kind') for t in entries.values() for e in t.values()
             if e.get('status') == 'verified']
    if args.require_still and 'still' not in kinds:
        fail('no verified still')
    if args.require_video and 'video' not in kinds:
        fail('no verified video')
    index = (out / 'INDEX.md').read_text()
    if 'Gaps' not in index:
        fail('INDEX missing Gaps section')
    print(json.dumps({'ok': True, 'kind': 'gallery', 'rows': rows,
                      'verified': len(kinds), 'blocked_required': args.required_blocked}))


def check_text(args) -> None:
    path = Path(args.path)
    if not path.is_file():
        fail(f'missing file {path}')
        return
    text = path.read_text(errors='replace')
    for needle in args.contains or []:
        if needle not in text:
            fail(f'missing required text {needle!r}')
    print(json.dumps({'ok': True, 'kind': 'text', 'path': str(path)}))


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    st = sub.add_parser('still')
    st.add_argument('path'); st.add_argument('--width', type=int, required=True)
    st.add_argument('--height', type=int, required=True); st.add_argument('--codec', default='png')
    st.add_argument('--min-bytes', type=int, default=500)
    st.set_defaults(func=check_still)
    vi = sub.add_parser('video')
    vi.add_argument('path'); vi.add_argument('--width', type=int, required=True)
    vi.add_argument('--height', type=int, required=True); vi.add_argument('--frames', type=int, required=True)
    vi.add_argument('--seconds', type=float, required=True); vi.add_argument('--fps', type=float, default=24.0)
    vi.add_argument('--audio', choices=('aac', 'none'), default='aac')
    vi.add_argument('--rate', type=int, default=48000); vi.add_argument('--channels', type=int, default=2)
    vi.add_argument('--min-bytes', type=int, default=2000)
    vi.set_defaults(func=check_video)
    au = sub.add_parser('audio')
    au.add_argument('path'); au.add_argument('--rate', type=int, default=48000)
    au.add_argument('--channels', type=int, default=2); au.add_argument('--seconds', type=float, default=0)
    au.set_defaults(func=check_audio)
    ma = sub.add_parser('manifest')
    ma.add_argument('manifest'); ma.add_argument('--id', required=True); ma.add_argument('--take', default='take-01')
    ma.add_argument('--status'); ma.add_argument('--path'); ma.add_argument('--prompt-source')
    ma.add_argument('--reason-contains'); ma.add_argument('--kind')
    ma.set_defaults(func=check_manifest)
    ga = sub.add_parser('gallery')
    ga.add_argument('output'); ga.add_argument('--min-rows', type=int, default=2)
    ga.add_argument('--required-blocked', default='')
    ga.add_argument('--require-still', action='store_true')
    ga.add_argument('--require-video', action='store_true')
    ga.add_argument('--require-prompt-source', action='store_true')
    ga.set_defaults(func=check_gallery, required_blocked=[])
    # argparse cannot split a list default; normalize below.
    tx = sub.add_parser('text')
    tx.add_argument('path'); tx.add_argument('--contains', action='append', default=[])
    tx.set_defaults(func=check_text)
    args = ap.parse_args()
    if args.cmd == 'gallery':
        args.required_blocked = [x for x in args.required_blocked.split(',') if x]
    args.func(args)
    return 0


if __name__ == '__main__':
    sys.exit(main())
