// Screenshot an HTML file at a fixed size: node shot.js <page.html> <out.png> [width] [height]
const puppeteer = require('puppeteer-core');
const path = require('path');
(async () => {
  const [file, out, w, h] = process.argv.slice(2);
  const b = await puppeteer.launch({ executablePath: 'C:/Program Files/Google/Chrome/Application/chrome.exe', headless: true });
  const p = await b.newPage();
  await p.setViewport({ width: +(w || 1200), height: +(h || 1080) });
  await p.goto('file:///' + path.resolve(file).replace(/\\/g, '/'));
  await p.screenshot({ path: out });
  await b.close();
})();
