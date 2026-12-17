// Fake pointer lock, installed in every page the harness opens (check_page.js, score_page.js, devtools_chrome.js).
// Real pointer lock in headless Chrome on Windows moves the desktop's cursor to the hidden window (2026-12-17). The
// page sees itself locked; mouse moves still carry movementX / movementY.
function fakePointerLock() {
  let __locked = null;
  Object.defineProperty(Document.prototype, 'pointerLockElement', { configurable: true, get: () => __locked });
  const __fire = () => setTimeout(() => document.dispatchEvent(new Event('pointerlockchange')), 0);
  Element.prototype.requestPointerLock = function () { __locked = this; __fire(); return Promise.resolve(); };
  Document.prototype.exitPointerLock = function () { __locked = null; __fire(); };
}

module.exports = { fakePointerLock, source: `(${fakePointerLock.toString()})();` };
