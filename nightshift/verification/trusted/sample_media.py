"""Read only the broker's output, inside the verifier sandbox. No files written."""
import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys

from PIL import Image, ImageChops, ImageDraw, ImageStat


def sample(path, frames, fps, checkpoints=(), rois=()):
    if not 1 <= frames <= 1800 or not 0 < fps <= 120:
        raise ValueError('unsupported sampling budget')
    if not isinstance(rois, (list, tuple)) or len(rois) > 3:
        raise ValueError('expected up to three ROIs')
    for roi in rois:
        if (not isinstance(roi, list) or len(roi) != 4 or
                any(type(v) not in (int, float) or not 0 <= v <= 1 for v in roi)):
            raise ValueError('invalid normalized ROI')
        x, y, w, h = roi
        if not (x < 1 and y < 1 and w > 0 and h > 0 and x+w <= 1 and y+h <= 1):
            raise ValueError('ROI outside frame')
    # Inspect every transition at reduced resolution; include the largest change
    # and its neighbours as well as a chronological grid covering both ends.
    args = ['/usr/bin/ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-i', str(path)]
    raw = subprocess.check_output(args + ['-vf', 'scale=96:96,format=gray', '-frames:v',
        str(frames), '-f', 'rawvideo', '-'], timeout=60)
    if len(raw) != frames * 9216:
        raise ValueError('unexpected decoded length')
    changes = []
    for i in range(frames):
        frame = Image.frombytes('L', (96, 96), raw[i*9216:(i+1)*9216])
        if i:
            changes.append(round(ImageStat.Stat(ImageChops.difference(frame, prev)).mean[0], 4))
        prev = frame
    peak = changes.index(max(changes))+1 if changes else 0
    indices = sorted({round(i*(frames-1)/11) for i in range(12)} |
                     {i for i in (peak-1, peak, peak+1) if 0 <= i < frames})
    indices = sorted(set(indices) | {i for i in checkpoints[:12] if 0 <= i < frames})
    size = 960 if frames == 1 else 352
    result = _sheet(args, indices, fps, size)
    result.update(peak_frame=peak, peak_delta=max(changes, default=0), groups=[], crops=[])
    if len(checkpoints)>12 or any(not 0<=i<frames for i in checkpoints):
        raise ValueError('invalid or excessive checkpoints')
    coverage = list(range(frames)) if 1<frames<=48 else sorted({i for point in checkpoints
        for i in (point-1,point,point+1) if 0<=i<frames})
    for start in range(0,len(coverage),12):
        result['groups'].append(_sheet(args,coverage[start:start+12],fps,size))
    result['checkpoints'] = [{'frame':i, 'seconds':round(i/fps,4),
        'local_delta':max(changes[max(0,i-1):i+1],default=0)} for i in checkpoints]
    anchors = sorted({0, frames//2, frames-1})
    for roi in rois:
        result['crops'].append(dict(_sheet(args, anchors, fps, 512, roi), roi=roi))
    return result


def _sheet(args, indices, fps, size, roi=None):
    # Crop before scaling; only fixed-size tiles cross the pipe into Python.
    crop = ''
    if roi is not None:
        x, y, w, h = roi
        crop = (f"crop=w='ceil(iw*{x+w})-floor(iw*{x})':h='ceil(ih*{y+h})-floor(ih*{y})':"
                f"x=floor(iw*{x}):y=floor(ih*{y}):exact=1,")
    select = '+'.join(f'eq(n\\,{i})' for i in indices)
    vf = (f'select={select},{crop}scale={size}:{size}:force_original_aspect_ratio=decrease,'
          f'pad={size}:{size}:(ow-iw)/2:(oh-ih)/2,format=rgb24')
    pixels = subprocess.check_output(args + ['-vf', vf, '-vsync', '0', '-frames:v',
        str(len(indices)), '-f', 'rawvideo', '-'], timeout=60)
    stride = size*size*3
    if len(pixels) != stride*len(indices):
        raise ValueError('incomplete sample')
    cols = min(4, len(indices))
    sheet = Image.new('RGB', (cols*size, ((len(indices)+cols-1)//cols)*(size+20)))
    draw = ImageDraw.Draw(sheet)
    for j, i in enumerate(indices):
        x, y = j%cols*size, j//cols*(size+20)
        sheet.paste(Image.frombytes('RGB', (size,size), pixels[j*stride:(j+1)*stride]), (x,y))
        draw.text((x+4,y+size), f'frame {i} / {i/fps:.2f}s', fill='white')
    buffer = io.BytesIO()
    sheet.save(buffer, 'JPEG', quality=92)
    data = buffer.getvalue()
    return dict(indices=indices,
                sample_sha256=hashlib.sha256(data).hexdigest(), jpeg=base64.b64encode(data).decode())


def _options(args):
    if '--rois' not in args:
        return list(map(int, args)), []
    pos = args.index('--rois')
    if len(args) != pos+2 or len(args[-1]) > 4096:
        raise ValueError('expected one bounded JSON list after --rois')
    return list(map(int, args[:pos])), json.loads(args[-1])


if __name__ == '__main__':
    path = Path(sys.argv[1])
    if path.resolve() != path or Path('/output/cards') not in path.parents:
        raise ValueError('unapproved sample path')
    frames, fps = int(sys.argv[2]), float(sys.argv[3])
    if sys.argv[4:5]==['--detail']:
        i = int(sys.argv[5])
        if not (0 <= i < frames <= 1800 and 0 < fps <= 120):
            raise ValueError('invalid evidence index')
        indices = sorted({max(0,i-1), i, min(frames-1,i+1)})
        args = ['/usr/bin/ffmpeg','-v','error','-nostdin','-xerror','-i',str(path)]
        print(json.dumps(_sheet(args,indices,fps,768)))
    else:
        print(json.dumps(sample(path,frames,fps,*_options(sys.argv[4:]))))
