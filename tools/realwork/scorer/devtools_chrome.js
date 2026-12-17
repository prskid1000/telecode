// A headless Chrome for one session's Chrome DevTools MCP, with the fake pointer lock in every page:
//   node devtools_chrome.js <endpoint-file> [profile-dir]
// Starts Chrome (own temporary profile, debugging port picked by Chrome), writes its WebSocket endpoint to
// <endpoint-file> and stays up until killed. Stop it with `taskkill /T` (its Chrome is its child; a plain kill from
// Git Bash ends node without running any cleanup) and delete [profile-dir] afterwards. The MCP connects with --wsEndpoint instead of
// launching its own browser; chrome-devtools-mcp has no way to add a script to its pages, and a real pointer lock in
// headless Chrome on Windows grabs the desktop cursor.
// Race-free: a second CDP client auto-attaches to every new target with waitForDebuggerOnStart, so a page cannot run
// any script before the stub is registered, then lets it go.
const { spawn } = require('child_process');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { source } = require('./fake_pointer_lock');

const CHROME = 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const out = process.argv[2];
if (!out) { console.error('usage: node devtools_chrome.js <endpoint-file> [profile-dir]'); process.exit(2); }
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const prof = process.argv[3] ? path.resolve(process.argv[3]) : fs.mkdtempSync(path.join(os.tmpdir(), 'tc-devtools-'));
fs.mkdirSync(prof, { recursive: true });
try { fs.rmSync(path.join(prof, 'DevToolsActivePort')); } catch (e) {}
const chrome = spawn(CHROME, ['--headless', '--remote-debugging-port=0', `--user-data-dir=${prof}`, '--no-first-run',
  '--no-default-browser-check', '--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader',
  'about:blank'], { stdio: 'ignore' });

let done = false;
function quit(code) {
  if (done) return; done = true;
  try { chrome.kill(); } catch (e) {}
  setTimeout(() => { try { fs.rmSync(prof, { recursive: true, force: true }); } catch (e) {} process.exit(code); }, 1500);
}
process.on('SIGTERM', () => quit(0));
process.on('SIGINT', () => quit(0));
chrome.on('exit', () => quit(1));

(async () => {
  let port = 0, wsPath = '';
  for (let i = 0; i < 100 && !port; i++) {
    try { [port, wsPath] = fs.readFileSync(path.join(prof, 'DevToolsActivePort'), 'utf8').trim().split('\n'); } catch (e) {}
    if (!port) await sleep(100);
  }
  if (!port) { console.error('Chrome did not open a debugging port'); return quit(1); }
  const endpoint = `ws://127.0.0.1:${port}${wsPath}`;
  const ws = new WebSocket(endpoint);
  let id = 0;
  const send = (method, params = {}, sessionId) => ws.send(JSON.stringify({ id: ++id, method, params, ...(sessionId ? { sessionId } : {}) }));
  const autoAttach = { autoAttach: true, waitForDebuggerOnStart: true, flatten: true };
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (process.env.DT_DEBUG && (m.method || m.error)) console.error(JSON.stringify(m).slice(0, 600));
    if (m.method !== 'Target.attachedToTarget') return;
    const { sessionId, targetInfo, waitingForDebugger } = m.params;
    if (targetInfo.type === 'page' || targetInfo.type === 'iframe') {
      send('Page.enable', {}, sessionId);  // without it the registration does not survive a navigation
      send('Page.addScriptToEvaluateOnNewDocument', { source }, sessionId);
      send('Runtime.evaluate', { expression: source }, sessionId);  // the document already there (about:blank)
    }
    send('Target.setAutoAttach', autoAttach, sessionId);  // iframes / popups of this target
    if (waitingForDebugger) send('Runtime.runIfWaitingForDebugger', {}, sessionId);
  };
  ws.onclose = () => quit(1);
  await new Promise((r) => { ws.onopen = r; });
  send('Target.setAutoAttach', autoAttach);
  fs.writeFileSync(out, endpoint);
  console.log(endpoint);
})();
