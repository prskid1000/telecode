// Score one generated page in headless Chrome: node score_page.js <index.html> <task>
// 0-10: 2 no page errors (input included), 2 something drawn, 2 alive (moves on its own, or runs a frame loop (sand / voxel / particles),
// or a turn-based game keeps responding turn after turn (dungeon)), 2 reacts to input, 2 task-specific check.
const puppeteer = require('puppeteer-core');
const { fakePointerLock } = require('./fake_pointer_lock');
const path = require('path');
const fs = require('fs');

const CHROME = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const [file, taskArg] = process.argv.slice(2);
const task = taskArg === 'voxelworld' ? 'voxel' : taskArg;   // the big voxel task gets the same automatic checks; its features are graded by hand
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const SCORER = 2;       // written into every result; 1 (no field) = before 2026-12-24, its scores do not compare with these
const MIN_PX = 40;      // fewer changed pixels than this count as no change

const shot = (page) => page.screenshot({ type: 'png', encoding: 'base64' });

// Compare two screenshots by their pixels, decoded in a blank page of the same browser. px: how many differ visibly;
// grid: mean change (0-255) of the averages of 40x40 blocks. On a page that is always in motion px saturates, while the
// block averages still tell a reaction from the usual movement.
async function diff(tool, a, b) {
  return await tool.evaluate(async (pngs) => {
    const read = async (png) => {
      const img = new Image(); img.src = 'data:image/png;base64,' + png; await img.decode();
      const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
      const x = c.getContext('2d', { willReadFrequently: true }); x.drawImage(img, 0, 0);
      return x.getImageData(0, 0, c.width, c.height);
    };
    const [p, q] = [await read(pngs[0]), await read(pngs[1])];
    const w = p.width, cols = Math.ceil(w / 40), rows = Math.ceil(p.height / 40);
    const sum = new Float64Array(cols * rows * 3), cnt = new Float64Array(cols * rows);
    let px = 0;
    for (let i = 0, n = 0; i < p.data.length; i += 4, n++) {
      const k = Math.floor(Math.floor(n / w) / 40) * cols + Math.floor((n % w) / 40);
      let big = false;
      for (let ch = 0; ch < 3; ch++) { const d = q.data[i + ch] - p.data[i + ch]; sum[k * 3 + ch] += d; if (Math.abs(d) > 16) big = true; }
      cnt[k]++; if (big) px++;
    }
    let grid = 0;
    for (let k = 0; k < cnt.length; k++) for (let ch = 0; ch < 3; ch++) grid += Math.abs(sum[k * 3 + ch] / cnt[k]);
    return { px, grid: grid / (cnt.length * 3) };
  }, [a, b]);
}
const most = (ds) => ({ px: Math.max(...ds.map((d) => d.px)), grid: Math.max(...ds.map((d) => d.grid)) });
// how clearly `d` is more than the page does on its own (`idle`): 2 clearly, 1 weakly, 0 not
function beyond(d, idle) {
  if (d.px > idle.px * 1.3 + MIN_PX || d.grid > idle.grid * 1.5 + 0.3) return 2;
  return d.px > MIN_PX && d.grid > idle.grid * 1.25 + 0.15 ? 1 : 0;
}

// The largest canvas as it is on screen (a WebGL canvas cannot be read back after its frame), everything else hidden:
// the share of pixels that are not the most common colour, and the number of colours.
async function drawn(page, tool) {
  const box = await page.evaluate(() => {
    const cs = [...document.querySelectorAll('canvas')].map((c) => c.getBoundingClientRect())
      .map((r) => ({ x: Math.max(0, r.left), y: Math.max(0, r.top), r: Math.min(innerWidth, r.right), b: Math.min(innerHeight, r.bottom) }))
      .filter((r) => r.r - r.x >= 50 && r.b - r.y >= 50).sort((a, b) => (b.r - b.x) * (b.b - b.y) - (a.r - a.x) * (a.b - a.y));
    const n = document.querySelectorAll('canvas').length;
    if (!cs.length) return { n };
    const st = document.createElement('style'); st.id = '__only_canvas';
    st.textContent = 'body *:not(canvas) { visibility: hidden !important } canvas { visibility: visible !important }';
    document.head.appendChild(st);
    return { n, clip: { x: cs[0].x, y: cs[0].y, width: cs[0].r - cs[0].x, height: cs[0].b - cs[0].y } };
  });
  if (!box.clip) return { canvases: box.n, frac: 0 };
  const png = await page.screenshot({ type: 'png', encoding: 'base64', clip: box.clip });
  await page.evaluate(() => document.getElementById('__only_canvas').remove());
  const frac = await tool.evaluate(async (b64) => {
    const img = new Image(); img.src = 'data:image/png;base64,' + b64; await img.decode();
    const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
    const x = c.getContext('2d'); x.drawImage(img, 0, 0);
    const d = x.getImageData(0, 0, c.width, c.height).data, seen = new Map();
    for (let i = 0; i < d.length; i += 4) { const k = (d[i] >> 4) << 8 | (d[i + 1] >> 4) << 4 | (d[i + 2] >> 4); seen.set(k, (seen.get(k) || 0) + 1); }
    return seen.size > 3 ? 1 - Math.max(...seen.values()) / (d.length / 4) : 0;
  }, png);
  return { canvases: box.n, frac };
}

const url = 'file:///' + path.resolve(file || '').replace(/\\/g, '/');
const local = (r) => /^(file|data|blob):/.test(r.url());

async function drag(page) {
  await page.mouse.move(500, 300); await page.mouse.down();
  for (let i = 0; i < 15; i++) { await page.mouse.move(450 + i * 8, 250 + i * 4); await sleep(30); }
}
async function keys(page, list) { for (const k of list) { await page.keyboard.press(k); await sleep(80); } }
const KEYS = ['ArrowRight', 'ArrowRight', 'ArrowDown', 'KeyD', 'KeyD', 'KeyW', 'Space'];

// Runs in the page: the same random numbers every time, and a clock that is the frame count; frames stop at __limit.
function repeatable() {
  let seed = 1, frame = 0, next = 0, queue = [];
  Math.random = () => { seed = (seed + 0x6D2B79F5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
  const now = () => frame * 1000 / 60;
  performance.now = now; Date.now = () => 1.7e12 + now();
  const raf = window.requestAnimationFrame.bind(window);
  window.__limit = 60; window.__frame = () => frame;
  window.requestAnimationFrame = (cb) => { queue.push([++next, cb]); return next; };
  window.cancelAnimationFrame = (id) => { queue = queue.filter((q) => q[0] !== id); };
  const tick = () => {
    if (frame < window.__limit) { frame++; const q = queue; queue = []; for (const [, cb] of q) try { cb(now()); } catch (e) { setTimeout(() => { throw e; }); } }
    raf(tick);
  };
  raf(tick);
}
// The picture of the page at its 220th frame in a repeatable run, with or without input; null when it does not get there.
async function frame220(browser, input) {
  const page = await browser.newPage();
  try {
    await page.setViewport({ width: 1000, height: 700 });
    await page.setRequestInterception(true);
    page.on('request', (r) => (local(r) ? r.continue() : r.abort()));
    await page.evaluateOnNewDocument(fakePointerLock);
    await page.evaluateOnNewDocument(repeatable);
    await page.goto(url, { waitUntil: 'load', timeout: 20000 });
    await page.waitForFunction(() => window.__frame() >= 60, { timeout: 15000, polling: 50 });
    await page.evaluate(() => { window.__limit = 220; });
    if (input) { await drag(page); await page.mouse.up(); await keys(page, KEYS); }
    await page.waitForFunction(() => window.__frame() >= 220, { timeout: 25000, polling: 50 });
    await sleep(100);
    return await shot(page);
  } catch (e) { return null; } finally { await page.close(); }
}
// Whether input changes the picture of a page that is always in motion: two runs without input must be equal, one with it not.
async function reacts(browser, tool) {
  const a = await frame220(browser, false), b = a && await frame220(browser, false);
  if (!b || (await diff(tool, a, b)).px > MIN_PX) return false;   // not repeatable (timers): no verdict
  const c = await frame220(browser, true);
  return !!c && (await diff(tool, a, c)).px > MIN_PX;
}

(async () => {
  const res = { file, task, scorer: SCORER, score: 0, checks: {}, errors: [] };
  if (!fs.existsSync(file)) { res.errors.push('missing file'); console.log(JSON.stringify(res)); return; }
  const browser = await puppeteer.launch({ executablePath: CHROME, headless: true,
    args: ['--no-sandbox', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-gpu-sandbox'] });
  try {
    const tool = await browser.newPage();   // decodes the screenshots; opened first, so the page under test stays in front
    const page = await browser.newPage();
    await page.setViewport({ width: 1000, height: 700 });
    await page.setRequestInterception(true);
    page.on('request', (r) => local(r) ? r.continue() : (res.errors.push('network: ' + r.url().slice(0, 80)), r.abort()));
    // count animation frames: a falling-sand or voxel page runs its loop even when the picture is still
    await page.evaluateOnNewDocument(fakePointerLock);  // a real pointer lock grabs the desktop cursor
    await page.evaluateOnNewDocument(() => {
      window.__raf = 0;
      // which contexts the page made, and the text it draws on a canvas (a HUD is often drawn, not HTML)
      window.__webgl = false; window.__drawnText = new Set();
      const get = HTMLCanvasElement.prototype.getContext;
      HTMLCanvasElement.prototype.getContext = function (type, ...a) {
        const c = get.call(this, type, ...a);
        if (c && /webgl/.test(type)) window.__webgl = true;
        return c;
      };
      for (const fn of ['fillText', 'strokeText']) {
        const f = CanvasRenderingContext2D.prototype[fn];
        CanvasRenderingContext2D.prototype[fn] = function (t, ...a) {
          if (window.__drawnText.size < 5000) window.__drawnText.add(String(t));
          return f.call(this, t, ...a);
        };
      }
      const r = window.requestAnimationFrame.bind(window);
      window.requestAnimationFrame = (cb) => r((t) => { window.__raf++; cb(t); });
    });
    page.on('pageerror', (e) => res.errors.push('pageerror: ' + String(e.message).slice(0, 160)));
    page.on('console', (m) => { if (m.type() === 'error') res.errors.push('console: ' + m.text().slice(0, 160)); });
    await page.goto(url, { waitUntil: 'load', timeout: 20000 });
    await sleep(1500);

    const rate = (d) => (d.frac > 0.02 ? 2 : (d.canvases > 0 ? 1 : 0));
    res.checks.drawn = rate(await drawn(page, tool));
    res.webgl = await page.evaluate(() => window.__webgl);

    // what the page does on its own, over about as long as the input below takes
    const raf0 = await page.evaluate(() => window.__raf), t0 = Date.now();
    const still = [await shot(page)];
    for (let i = 0; i < 2; i++) { await sleep(1200); still.push(await shot(page)); }
    res.raf_per_s = Math.round(((await page.evaluate(() => window.__raf)) - raf0) / ((Date.now() - t0) / 1000));
    const idle = most([await diff(tool, still[0], still[1]), await diff(tool, still[1], still[2]), await diff(tool, still[0], still[2])]);
    const moves = idle.px > MIN_PX;
    let alive = moves;
    if (!alive && ['sand', 'voxel', 'particles'].includes(task)) alive = res.raf_per_s >= 20;

    // input: click + drag in the middle, keys
    const before = await shot(page);
    await drag(page);
    const held = await shot(page);
    await page.mouse.up();
    await keys(page, KEYS);
    await sleep(400);
    const after = await shot(page);
    const moved = most([await diff(tool, before, held), await diff(tool, before, after)]);
    if (!alive && task === 'dungeon') {
      // turn-based: a second set of moves must change the screen again
      await keys(page, ['ArrowLeft', 'ArrowUp', 'ArrowLeft', 'ArrowUp']);
      await sleep(300);
      alive = (await diff(tool, after, await shot(page))).px > MIN_PX;
    }
    res.checks.animates = alive ? 2 : 0;
    res.checks.input = beyond(moved, idle);

    if (res.checks.drawn < 2) res.checks.drawn = rate(await drawn(page, tool));   // a game may draw only after the first click

    // task-specific
    let ts = 0;
    if (task === 'sand') {
      // after the drag, material keeps moving (falls) for a while
      const a = await shot(page); await sleep(800); const b = await shot(page);
      ts = (await diff(tool, a, b)).px > MIN_PX ? 2 : 0;
    } else if (task === 'voxel') {
      ts = (res.webgl ? 1 : 0) + (res.checks.input > 0 ? 1 : 0);
    } else if (task === 'dungeon') {
      const txt = (await page.evaluate(() => (document.body.innerText || '') + '\n' + [...window.__drawnText].join('\n'))).toLowerCase();
      ts = (/(hp|health|life)/.test(txt) ? 1 : 0) + (/(level|floor|depth|score|gold)/.test(txt) ? 1 : 0);
    } else if (task === 'particles') {
      const a = await shot(page); await page.mouse.click(300, 300); await sleep(500); const b = await shot(page);
      ts = (moves ? 1 : 0) + (beyond(await diff(tool, a, b), idle) > 0 ? 1 : 0);
    }
    res.checks.task = ts;
    // all-over motion can hide a reaction from both measures: compare repeatable runs with and without the input
    if (moves && res.checks.input < 2 && await reacts(browser, tool)) {
      res.checks.input = 2;
      if (task === 'voxel' || task === 'particles') res.checks.task = (task === 'voxel' ? res.webgl : moves) ? 2 : 1;
    }
    // last, so an error thrown by the input counts too
    res.checks.no_errors = res.errors.some((e) => e.startsWith('pageerror')) ? 0 : 2;
    res.score = Object.values(res.checks).reduce((x, y) => x + y, 0);
    res.idle_diff = idle; res.input_diff = moved;   // {px, grid}
  } catch (e) {
    res.errors.push('scorer: ' + String(e.message).slice(0, 200));
  } finally {
    await browser.close();
  }
  res.errors = res.errors.slice(0, 8);
  console.log(JSON.stringify(res));
})();
