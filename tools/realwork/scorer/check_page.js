// Developer check of a page in headless Chrome, for the model under test to run on its own work:
//   node check_page.js <index.html> [screenshot.png]
// Prints page errors, console output, whether the canvas draws, runs a frame loop, and changes on mouse / key input,
// and saves a screenshot (default check.png next to the page). No score: score_page.js stays the judge.
const puppeteer = require('puppeteer-core');
const path = require('path');
const fs = require('fs');

const CHROME = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const file = process.argv[2];
const out = process.argv[3] || path.join(path.dirname(path.resolve(file || '.')), 'check.png');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const diff = (a, b) => { let d = Math.abs(a.length - b.length); const n = Math.min(a.length, b.length); for (let i = 0; i < n; i += 7) if (a[i] !== b[i]) d++; return d; };

(async () => {
  if (!file || !fs.existsSync(file)) { console.log('no such file: ' + file); process.exit(1); }
  const browser = await puppeteer.launch({ executablePath: CHROME, headless: true,
    args: ['--no-sandbox', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--disable-gpu-sandbox'] });
  const log = [];
  try {
    const page = await browser.newPage();
    await page.setViewport({ width: 1000, height: 700 });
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
    page.on('pageerror', (e) => log.push('PAGE ERROR: ' + String(e.stack || e.message).slice(0, 600)));
    page.on('console', (m) => log.push(`console.${m.type()}: ${m.text().slice(0, 300)}`));
    page.on('requestfailed', (r) => log.push('request failed: ' + r.url().slice(0, 120)));
    await page.goto('file:///' + path.resolve(file).replace(/\\/g, '/'), { waitUntil: 'load', timeout: 20000 });
    await sleep(1500);
    const info = await page.evaluate(() => {
      const cs = [...document.querySelectorAll('canvas')].map((c) => {
        let ctx = 'none';
        try { if (c.getContext('webgl2')) ctx = 'webgl2'; else if (c.getContext('webgl')) ctx = 'webgl'; else if (c.getContext('2d')) ctx = '2d'; } catch (e) {}
        return `${c.width}x${c.height} ${ctx}`;
      });
      return { canvases: cs, text: (document.body.innerText || '').slice(0, 300) };
    });
    const raf0 = await page.evaluate(() => window.__raf);
    const s1 = await page.screenshot(); await sleep(1000); const s2 = await page.screenshot();
    const fps = (await page.evaluate(() => window.__raf)) - raf0;
    const before = s2;
    await page.mouse.move(500, 350); await page.mouse.down(); await page.mouse.move(560, 380, { steps: 8 }); await page.mouse.up();
    for (const k of ['KeyW', 'KeyW', 'KeyD', 'Space', 'ArrowRight']) { await page.keyboard.press(k); await sleep(80); }
    await sleep(400);
    const after = await page.screenshot({ path: out });
    console.log(`canvases: ${info.canvases.join(', ') || 'none'}`);
    console.log(`frame loop: ${fps} requestAnimationFrame calls per second`);
    console.log(`picture changes on its own: ${diff(s1, s2) > 50 ? 'yes' : 'no'}; changes after mouse + keys: ${diff(before, after) > 50 ? 'yes' : 'no'}`);
    console.log(`visible text: ${JSON.stringify(info.text)}`);
    console.log(`screenshot: ${out}`);
  } catch (e) {
    log.push('check failed: ' + String(e.message).slice(0, 300));
  } finally {
    await browser.close();
  }
  console.log(log.length ? log.slice(0, 40).join('\n') : 'no errors, no console output');
})();
