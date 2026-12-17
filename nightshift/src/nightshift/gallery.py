"""Offline, mobile-friendly gallery generated from the durable artifact manifest."""

from __future__ import annotations

import html
import json
from pathlib import Path

from .quality import disposition
from .media import ArtifactLedger, MediaError, load_approval
from .paths import LabPaths, atomic_write


def _duration(entry: dict) -> str:
    value = (entry.get('media') or {}).get('duration')
    if entry.get('kind') == 'still':
        return 'still'
    if isinstance(value, (int, float)):
        return f'{value:.2f}s'
    return '?'


def render_gallery(manifest: dict, output_dir: Path) -> str:
    entries = manifest.get('entries') or {}
    groups = {'video': [], 'still': [], 'audio': []}
    for card_id in sorted(entries, key=lambda x: int(x) if x.isdigit() else 999):
        for take in sorted(entries[card_id]):
            entry = dict(entries[card_id][take])
            entry['id'] = card_id
            entry['take'] = take
            kind = entry.get('kind') if entry.get('kind') in groups else 'video'
            groups[kind].append(entry)
    parts = []
    for kind in ('video', 'still', 'audio'):
        items = groups[kind]
        if not items:
            continue
        label = {'video': 'Video', 'still': 'Still', 'audio': 'Audio'}[kind]
        parts.append(f'<section><h2>{label} <span class="count">({len(items)})</span></h2>')
        for item in items:
            eid = f"{item['id']}-{item['take']}"
            path = item.get('path') or ''
            exists = bool(path) and (output_dir / path).is_file()
            title = html.escape(str(item.get('title') or item['id']))
            status = html.escape(str(item.get('status') or 'unstarted'))
            screen = item.get('screen') or {}
            review = html.escape(disposition(item))
            gates = html.escape(f"Sample: {screen.get('decision','pending')} · Playback/full size: {screen.get('playback','pending')} · Owner: {screen.get('owner','pending')}")
            if screen.get('pair'):
                votes = 'consistent' if screen['pair'].get('winner') else 'split or inconclusive'
                gates += html.escape(f" · Blind pair: {votes} · Retained comparison: {screen['retained'][:12]}")
            finding = html.escape(str((item.get('screen') or {}).get('reason',''))[:700])
            question = html.escape(str(item.get('question') or item.get('reason') or ''))
            rel = html.escape(path)
            if exists and kind == 'still':
                media = (f'<a href="{rel}" target="_blank" rel="noopener">'
                         f'<img class="media" src="{rel}" alt="{title}"></a>')
            elif exists and kind == 'video':
                media = (f'<video class="media" controls preload="metadata" '
                         f'playsinline src="{rel}"></video>')
            elif exists and kind == 'audio':
                media = f'<audio class="media" controls preload="metadata" src="{rel}"></audio>'
            else:
                media = f'<div class="gap">Missing or unproduced media (status: {status})</div>'
            links = []
            if exists:
                links.append(f'<a class="detail" href="{rel}" target="_blank" rel="noopener">Full-size file</a>')
            prompt_source = item.get('prompt_source')
            if prompt_source and (output_dir / str(prompt_source)).exists():
                links.append(f'<a class="detail" href="{html.escape(str(prompt_source))}" target="_blank" rel="noopener">Prompt / source</a>')
            meta = item.get('meta') or {}
            meta_text = html.escape(', '.join(f'{k}={v}' for k, v in sorted(meta.items()))[:300])
            parts.append(f'''
<article class="card" data-id="{item['id']}" data-take="{item['take']}" data-kind="{kind}">
  <div class="head"><span class="num">{item['id']}</span> <span class="take">{item['take']}</span>
    <span class="badge {status}">Technical: {status}</span></div>
  <h3>{title}</h3>
  <div class="meta">{label} · {_duration(item)} · Visual: {review}</div>
  <p>{gates}</p><p>{finding}</p>
  {media}
  <p class="question">{question}</p>
  {('<div class="links">' + ' · '.join(links) + '</div>') if links else ''}
  {f'<div class="meta">{meta_text}</div>' if meta_text else ''}
  <fieldset class="pick"><legend>Verdict</legend>
    <label><input type="radio" name="choice-{eid}" value="keep"> Keep</label>
    <label><input type="radio" name="choice-{eid}" value="maybe"> Maybe</label>
    <label><input type="radio" name="choice-{eid}" value="pass"> Pass</label>
  </fieldset>
  <label class="notes">Notes <textarea id="note-{eid}" rows="2" placeholder="What to keep or change"></textarea></label>
</article>''')
        parts.append('</section>')
    body = '\n'.join(parts) if parts else '<p class="gap">No prompts have produced media yet.</p>'
    embedded = json.dumps(manifest.get('entries') or {}, sort_keys=True).replace('</', '<\\/')
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Night Reel — review</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin:0; font:16px/1.45 system-ui, sans-serif; background:#11161d; color:#eef2f7; }}
header {{ padding:20px 16px; border-bottom:1px solid #2a3442; position:sticky; top:0; background:#11161d; z-index:5; }}
h1 {{ margin:0 0 6px; font-size:1.3rem; }}
main {{ padding:16px; max-width:1100px; margin:auto; }}
section {{ margin:22px 0; }}
h2 {{ font-size:1.1rem; border-bottom:1px solid #2a3442; padding-bottom:6px; }}
.count {{ color:#94a3b8; font-weight:400; }}
.card {{ background:#18202a; border:1px solid #2a3442; border-radius:12px; padding:14px; margin:14px 0; }}
.head {{ display:flex; gap:8px; align-items:center; }}
.num {{ font-weight:700; font-size:1.2rem; }}
.take {{ color:#94a3b8; }}
.badge {{ margin-left:auto; padding:2px 8px; border-radius:999px; font-size:.78rem; background:#334155; }}
.badge.verified {{ background:#34465b; }} .badge.failed,.badge.blocked {{ background:#7f1d1d; }}
.badge.partial {{ background:#78350f; }}
.media {{ width:100%; max-height:70vh; border-radius:8px; background:#000; display:block; margin:10px 0; }}
.gap {{ padding:26px; text-align:center; background:#11161d; border:1px dashed #475569; border-radius:8px; color:#94a3b8; margin:10px 0; }}
.question {{ color:#cbd5e1; }}
.meta {{ color:#94a3b8; font-size:.85rem; }}
.links a {{ color:#7dd3fc; margin-right:8px; }}
.pick {{ border:0; padding:0; margin:8px 0; display:flex; gap:12px; flex-wrap:wrap; }}
.pick label {{ display:flex; gap:4px; align-items:center; }}
.notes {{ display:block; font-size:.85rem; color:#94a3b8; }}
textarea {{ width:100%; box-sizing:border-box; background:#0f141a; color:#eef2f7; border:1px solid #334155; border-radius:6px; padding:8px; font:inherit; margin-top:4px; }}
button {{ background:#2563eb; color:#fff; border:0; border-radius:8px; padding:10px 14px; font:inherit; cursor:pointer; }}
#picks-output {{ width:100%; min-height:90px; margin-top:8px; font:12px/1.4 monospace; }}
@media (min-width:700px) {{ main {{ padding:24px; }} .card {{ padding:18px; }} }}
</style>
</head>
<body>
<header>
  <h1>Night Reel — review gallery</h1>
  <div class="meta">Offline. No autoplay. Choose Keep / Maybe / Pass, add notes, then export picks.json.</div>
  <button id="export" type="button">Export picks.json</button>
  <textarea id="picks-output" readonly aria-label="Exported picks"></textarea>
</header>
<main id="main">
{body}
</main>
<script id="manifest-data" type="application/json">{embedded}</script>
<script>
const manifest = JSON.parse(document.getElementById('manifest-data').textContent);
function collectPicks() {{
  const picks = {{}};
  document.querySelectorAll('.card').forEach(card => {{
    const id = card.dataset.id, take = card.dataset.take;
    const checked = card.querySelector('input[type=radio]:checked');
    const note = card.querySelector('textarea').value.trim();
    if (!checked && !note) return;
    picks[id] = picks[id] || {{}};
    picks[id][take] = {{ verdict: checked ? checked.value : null, note }};
  }});
  return picks;
}}
function exportPicks() {{
  const picks = collectPicks();
  const text = JSON.stringify(picks, null, 2) + '\\n';
  const out = document.getElementById('picks-output');
  out.value = text;
  const blob = new Blob([text], {{ type: 'application/json' }});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url; a.download = 'picks.json';
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  window.__nightReelPicks = picks;
  return picks;
}}
document.getElementById('export').addEventListener('click', exportPicks);
</script>
</body>
</html>
'''


def build_gallery(paths: LabPaths, run_id: str) -> Path:
    approval = load_approval(paths, run_id)
    out = Path(approval['output_dir'])
    out.mkdir(parents=True, exist_ok=True)
    ledger = ArtifactLedger(approval)
    manifest = ledger._load()
    page = render_gallery(manifest, out)
    target = out / 'START-HERE.html'
    atomic_write(target, page)
    lines = [f'# Night Reel index — {run_id}', '', f'Review gallery: {target}', '']
    number = 1
    for card_id in sorted((manifest.get('entries') or {}), key=lambda x: int(x) if x.isdigit() else 999):
        for take in sorted(manifest['entries'][card_id]):
            entry = manifest['entries'][card_id][take]
            status = entry.get('status', 'unstarted')
            path = entry.get('path') or '(no file)'
            reason = entry.get('reason') or ''
            lines.append(f"{number}. **{card_id}/{take}** — Technical: {status}; visual: {disposition(entry)} — `{path}`"
                         + (f" — {reason}" if reason else ''))
            screen = entry.get('screen') or {}
            lines.append(f"   - Sample: {screen.get('decision','pending')}; playback/full size: {screen.get('playback','pending')}; owner: {screen.get('owner','pending')}; SHA-256: {entry.get('sha256','missing')}")
            number += 1
    missing = [f'{n:02d}' for n in range(1, 25)
               if f'{n:02d}' not in (manifest.get('entries') or {})]
    lines += ['', 'Gaps (unstarted/unproduced): ' + (', '.join(missing) if missing else 'none')]
    gaps = []
    for card_id in sorted((manifest.get('entries') or {}), key=lambda x: int(x) if x.isdigit() else 999):
        for take in sorted(manifest['entries'][card_id]):
            entry = manifest['entries'][card_id][take]
            if entry.get('status') not in ('verified',):
                reason = entry.get('reason') or ''
                gaps.append(f"{card_id}/{take} ({entry.get('status')})" + (f": {reason}" if reason else ''))
    lines += ['', 'Visible gaps:', *(['- ' + item for item in gaps] if gaps else ['- none'])]
    lines += ['', 'Nothing is approved automatically; picks are saved only by the reviewer.']
    atomic_write(out / 'INDEX.md', '\n'.join(lines) + '\n')
    return target
