// Score one generated page in headless Chrome: node score_page.js <index.html> <task>
// 0-10: 2 no page errors, 2 something drawn, 2 alive (moves on its own, or runs a frame loop (sand / voxel / particles),
// or a turn-based game keeps responding turn after turn (dungeon)), 2 reacts to input, 2 task-specific check.
const puppeteer = require('puppeteer-core');
const path = require('path');
const fs = require('fs');

const CHROME = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const [file, taskArg] = process.argv.slice(2);
const task = taskArg === 'voxelworld' ? 'voxel' : taskArg;   // the big voxel task gets the same automatic checks; its features are graded by hand
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function shot(page) {
  // hash-free comparison: raw screenshot bytes of the viewport
  return await page.screenshot({ type: 'png', encoding: 'binary' });
}
function diff(a, b) {
  if (!a || !b) return 0;
  const n = Math.min(a.length, b.length);
  let d = Math.abs(a.length - b.length);
  for (let i = 0; i < n; i += 7) if (a[i] !== b[i]) d++;
  return d;
}
async function drawnFraction(page) {
  return await page.evaluate(() => {
    const cs = [...document.querySelectorAll('canvas')];
    if (!cs.length) return { canvases: 0, frac: 0, webgl: false };
    let best = 0, webgl = false;
    for (const c of cs) {
      if (c.width < 50 || c.height < 50) continue;
      // read pixels through a 2D copy (works for 2D and preserveDrawingBuffer-less WebGL via drawImage of the last frame)
      const t = document.createElement('canvas');
      t.width = Math.min(c.width, 400); t.height = Math.min(c.height, 300);
      const x = t.getContext('2d');
      try { x.drawImage(c, 0, 0, t.width, t.height); } catch (e) { continue; }
      const d = x.getImageData(0, 0, t.width, t.height).data;
      const seen = new Set(); let non = 0;
      for (let i = 0; i < d.length; i += 4 * 13) { const k = (d[i] >> 4) << 8 | (d[i + 1] >> 4) << 4 | (d[i + 2] >> 4); seen.add(k); if (d[i] + d[i + 1] + d[i + 2] > 30) non++; }
      best = Math.max(best, seen.size > 3 ? non / (d.length / (4 * 13)) : 0);
      try { if (c.getContext('webgl2') || c.getContext('webgl')) webgl = true; } catch (e) {}
    }
    return { canvases: cs.length, frac: best, webgl };
  });
}

(async () => {
  const res = { file, task, score: 0, checks: {}, errors: [] };
  if (!fs.existsSync(file)) { res.errors.push('missing file'); console.log(JSON.stringify(res)); return; }
  const browser = await puppeteer.launch({ executablePath: CHROME, headless: true,
    args: ['--no-sandbox', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-gpu-sandbox'] });
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1000, height: 700 });
    await page.setRequestInterception(true);
    page.on('request', (r) => (r.url().startsWith('file:') || r.url().startsWith('data:') || r.url().startsWith('blob:')) ? r.continue() : (res.errors.push('network: ' + r.url().slice(0, 80)), r.abort()));
    // count animation frames: a falling-sand or voxel page runs its loop even when the picture is still
    await page.evaluateOnNewDocument(() => {
      window.__raf = 0;
      const r = window.requestAnimationFrame.bind(window);
      window.requestAnimationFrame = (cb) => r((t) => { window.__raf++; cb(t); });
      // Fake pointer lock: real pointer lock in headless Chrome on Windows moves the desktop's cursor to the hidden
      // window (2026-12-17). The page sees itself locked; mouse moves still carry movementX / movementY.
      let __locked = null;
      Object.defineProperty(Document.prototype, 'pointerLockElement', { configurable: true, get: () => __locked });
      const __fire = () => setTimeout(() => document.dispatchEvent(new Event('pointerlockchange')), 0);
      Element.prototype.requestPointerLock = function () { __locked = this; __fire(); return Promise.resolve(); };
      Document.prototype.exitPointerLock = function () { __locked = null; __fire(); };
    });
    page.on('pageerror', (e) => res.errors.push('pageerror: ' + String(e.message).slice(0, 160)));
    page.on('console', (m) => { if (m.type() === 'error') res.errors.push('console: ' + m.text().slice(0, 160)); });
    await page.goto('file:///' + path.resolve(file).replace(/\\/g, '/'), { waitUntil: 'load', timeout: 20000 });
    await sleep(1500);

    const pageErrors = res.errors.filter((e) => e.startsWith('pageerror')).length;
    res.checks.no_errors = pageErrors === 0 ? 2 : 0;

    const d0 = await drawnFraction(page);
    res.checks.drawn = d0.frac > 0.02 ? 2 : (d0.canvases > 0 ? 1 : 0);
    res.webgl = d0.webgl;

    const raf0 = await page.evaluate(() => window.__raf);
    const s1 = await shot(page); await sleep(1200); const s2 = await shot(page);
    const idle = diff(s1, s2);
    res.raf_per_s = Math.round(((await page.evaluate(() => window.__raf)) - raf0) / 1.2);
    let alive = idle > 50;
    if (!alive && ['sand', 'voxel', 'particles'].includes(task)) alive = res.raf_per_s >= 20;

    // input: click + drag in the middle, keys
    const before = await shot(page);
    await page.mouse.move(500, 300); await page.mouse.down();
    for (let i = 0; i < 15; i++) { await page.mouse.move(450 + i * 8, 250 + i * 4); await sleep(30); }
    await page.mouse.up();
    for (const k of ['ArrowRight', 'ArrowRight', 'ArrowDown', 'KeyD', 'KeyD', 'KeyW', 'Space']) { await page.keyboard.press(k); await sleep(80); }
    await sleep(400);
    const after = await shot(page);
    const moved = diff(before, after);
    if (!alive && task === 'dungeon') {
      // turn-based: a second set of moves must change the screen again
      for (const k of ['ArrowLeft', 'ArrowUp', 'ArrowLeft', 'ArrowUp']) { await page.keyboard.press(k); await sleep(80); }
      await sleep(300);
      alive = diff(after, await shot(page)) > 50;
    }
    res.checks.animates = alive ? 2 : 0;
    res.checks.input = moved > idle * 1.3 + 50 ? 2 : (moved > 50 ? 1 : 0);

    // task-specific
    let ts = 0;
    if (task === 'sand') {
      // after the drag, material keeps moving (falls) for a while
      const a = await shot(page); await sleep(800); const b = await shot(page);
      ts = diff(a, b) > 50 ? 2 : 0;
    } else if (task === 'voxel') {
      ts = (d0.webgl ? 1 : 0) + (moved > 50 ? 1 : 0);
    } else if (task === 'dungeon') {
      const txt = (await page.evaluate(() => document.body.innerText || '')).toLowerCase();
      ts = (/(hp|health|life)/.test(txt) ? 1 : 0) + (/(level|floor|depth|score|gold)/.test(txt) ? 1 : 0);
    } else if (task === 'particles') {
      const a = await shot(page); await page.mouse.click(300, 300); await sleep(500); const b = await shot(page);
      ts = (idle > 50 ? 1 : 0) + (diff(a, b) > 50 ? 1 : 0);
    }
    res.checks.task = ts;
    res.score = Object.values(res.checks).reduce((x, y) => x + y, 0);
    res.idle_diff = idle; res.input_diff = moved;
  } catch (e) {
    res.errors.push('scorer: ' + String(e.message).slice(0, 200));
  } finally {
    await browser.close();
  }
  res.errors = res.errors.slice(0, 8);
  console.log(JSON.stringify(res));
})();
