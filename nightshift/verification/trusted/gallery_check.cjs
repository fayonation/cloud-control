'use strict';
/* Trusted offline gallery browser check. Never disables the browser sandbox. */
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const os = require('os');


function playwrightCandidates() {
  const out = [];
  function scan(root, depth) {
    if (depth < 0) return;
    const candidate = path.join(root, 'node_modules', '.pnpm',
      'playwright-core@1.62.1', 'node_modules', 'playwright-core');
    if (fs.existsSync(path.join(candidate, 'package.json'))) out.push(candidate);
    if (depth === 0) return;
    try {
      for (const name of fs.readdirSync(root, { withFileTypes: true })) {
        if (!name.isDirectory() || name.name === 'node_modules' || name.name.startsWith('.')) continue;
        scan(path.join(root, name.name), depth - 1);
      }
    } catch {}
  }
  scan(path.join(os.homedir(), 'ai-workspace', 'workspaces'), 2);
  return out;
}

function loadPlaywright() {
  const candidates = [
    process.env.PLAYWRIGHT_CORE,
    path.join(__dirname, '..', 'vendor', 'playwright-core'),
    ...playwrightCandidates(),
  ].filter(Boolean);
  for (const base of candidates) {
    const pkgPath = path.join(base, 'package.json');
    if (!fs.existsSync(pkgPath)) continue;
    const pkg = JSON.parse(fs.readFileSync(pkgPath, 'utf8'));
    if (pkg.version !== '1.62.1') throw new Error('unexpected playwright-core version ' + pkg.version);
    return require(base);
  }
  throw new Error('pinned playwright-core 1.62.1 not found');
}

async function main() {
  const gallery = process.argv[2];
  const picksOut = process.argv[3];
  if (!gallery || !picksOut) throw new Error('usage: gallery_check.cjs START-HERE.html picks.json');
  const outDir = path.dirname(path.resolve(gallery));
  const manifest = JSON.parse(fs.readFileSync(path.join(outDir, 'manifest.json'), 'utf8'));
  const rows = [];
  for (const id of Object.keys(manifest.entries)) {
    for (const take of Object.keys(manifest.entries[id])) rows.push(id + '/' + take);
  }
  if (new Set(rows).size !== rows.length) throw new Error('duplicate manifest rows');
  const { chromium } = loadPlaywright();
  const executablePath = process.env.BROWSER_PATH || '/opt/brave.com/brave/brave-browser';
  const browser = await chromium.launch({
    executablePath, headless: true,
    args: ['--autoplay-policy=no-user-gesture-required'],
  });
  const errors = [];
  try {
    const context = await browser.newContext({
      viewport: { width: 390, height: 844 }, acceptDownloads: true,
    });
    const page = await context.newPage();
    page.on('console', msg => { if (msg.type() === 'error') errors.push('console: ' + msg.text()); });
    page.on('pageerror', err => errors.push('pageerror: ' + err.message));
    await page.goto('file://' + path.resolve(gallery), { waitUntil: 'load' });
    const cards = await page.locator('.card').count();
    if (!cards || cards !== rows.length) throw new Error('missing gallery rows');
    const cardKeys = await page.locator('.card').evaluateAll(els => els.map(e => e.dataset.id + '/' + e.dataset.take));
    if (new Set(cardKeys).size !== cardKeys.length) throw new Error('duplicate card keys');
    for (const key of cardKeys) if (!rows.includes(key)) throw new Error('card not in manifest: ' + key);
    // All local links resolve to real files.
    const hrefs = await page.locator('a[href]').evaluateAll(els => els.map(e => e.getAttribute('href')));
    if (!hrefs.length) throw new Error('no detail/prompt links');
    for (const href of hrefs) {
      const target = path.resolve(outDir, decodeURIComponent(href));
      if (!target.startsWith(outDir + path.sep) || !fs.existsSync(target)) throw new Error('broken link: ' + href);
    }
    // Still image decodes; full-size still link opens a loaded image.
    const img = page.locator('img.media').first();
    if (await img.count()) {
      await img.scrollIntoViewIfNeeded();
      await page.waitForFunction(() => {
        const el = document.querySelector('img.media');
        return el && el.complete && el.naturalWidth > 0;
      }, null, { timeout: 8000 }).catch(() => {});
      const ok = await img.evaluate(el => el.complete && el.naturalWidth > 0);
      if (!ok) throw new Error('still did not decode');
      const stillHref = await img.evaluate(el => el.closest('a').getAttribute('href'));
      const p2 = await context.newPage();
      await p2.goto('file://' + path.resolve(outDir, decodeURIComponent(stillHref)), { waitUntil: 'load' });
      const decoded = await p2.evaluate(() => {
        const i = document.querySelector('img');
        return i ? i.complete && i.naturalWidth > 0 : null;
      });
      const isImageDoc = await p2.evaluate(() => document.contentType.startsWith('image/'));
      if (isImageDoc && decoded === false) throw new Error('full-size still failed to decode');
      await p2.close();
    }
    // Full mechanical playback of every take. This does not certify sound or craft.
    if (await page.locator('video[autoplay], audio[autoplay]').count()) throw new Error('autoplay present');
    const playback = [];
    for (const video of await page.locator('video.media').all()) {
      await video.scrollIntoViewIfNeeded();
      playback.push(await video.evaluate(async v => {
        const wait = (event, ms) => new Promise((resolve, reject) => {
          const timer = setTimeout(() => reject(new Error(event + ' timeout: ' + v.src)), ms);
          v.addEventListener(event, () => {clearTimeout(timer); resolve();}, {once:true});
        });
        v.muted = false;
        v.playbackRate = 1;
        const started = wait('playing', 8000);
        await Promise.all([v.play(), started]);
        if (!(Number.isFinite(v.duration) && v.duration > 0)) throw new Error('bad duration');
        if (!v.ended) await wait('ended', v.duration * 1500 + 5000);
        if (v.error || Math.abs(v.currentTime - v.duration) > 0.05) throw new Error('incomplete playback');
        const seek = wait('seeked', 5000);
        v.currentTime = v.duration / 2;
        await seek;
        if (Math.abs(v.currentTime - v.duration / 2) > 0.05) throw new Error('seek failed');
        return {file:v.getAttribute('src'), seconds:v.duration, ended:true, seek:true};
      }));
    }
    // Exercise picks even for a single pilot or multiple takes of one ID.
    const first = page.locator('.card').nth(0);
    const second = cards > 1 ? page.locator('.card').nth(1) : null;
    await first.locator('input[value=keep]').check();
    await first.locator('textarea').fill('keep this take, change the ending');
    if (second) {
      await second.locator('input[value=maybe]').check();
      await second.locator('textarea').fill('borderline lighting');
    }
    const [download] = await Promise.all([
      page.waitForEvent('download', { timeout: 8000 }),
      page.locator('#export').click(),
    ]);
    await download.saveAs(picksOut);
    const picks = JSON.parse(fs.readFileSync(picksOut, 'utf8'));
    const pickIds = Object.keys(picks);

    const firstId = await first.getAttribute('data-id');
    const secondId = second ? await second.getAttribute('data-id') : firstId;
    if (pickIds.length !== new Set([firstId,secondId]).size) throw new Error('wrong pick count');
    if (!picks[firstId] || !picks[secondId]) throw new Error('picks keyed wrong');
    const firstTake = await first.getAttribute('data-take');
    if (picks[firstId][firstTake].verdict !== 'keep' || !picks[firstId][firstTake].note.includes('ending')) throw new Error('picks content wrong');
    if (second && picks[secondId][await second.getAttribute('data-take')].verdict !== 'maybe') throw new Error('second verdict wrong');
    const textarea = await page.locator('#picks-output').inputValue();
    JSON.parse(textarea);
    if (errors.length) throw new Error(errors.join('; '));
    const result = {
      ok: true, cards, manifest_rows: rows.length, links: hrefs.length,
      video_played: playback.length > 0, playback, creative_review: 'not assessed', viewport: '390x844', picks: pickIds,
      playwright: '1.62.1', browser: executablePath,
    };
    console.log(JSON.stringify(result));
  } finally {
    await browser.close();
  }
}

main().catch(err => { console.error(JSON.stringify({ ok: false, error: err.message })); process.exit(1); });
