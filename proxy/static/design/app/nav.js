// TeleDesign — the order of things when the user navigates. No DOM and no imports: main.js and
// canvas.js supply what happens (tested from tests/test_design_canvas_docs.py with node).

// Navigations can overlap: leaving a project first waits for its canvas to be saved. Only the
// newest one is carried out.
//   stage()              -> { openedProject(), leaveStage(), stageSettled(), drawStage() }
//   stay(here, push)     the user stays because the canvas could not be saved; `push`: the
//                        address was not changed yet, by this navigation or one it replaced
//   open(nav, push, replaced)   show `nav`; `replaced()` turns true when a newer navigation came
export function createNavigator({ stage, stay, open }) {
  let newest = 0;
  let moved = false;   // Back / Forward changed the address and nothing has settled since
  return async function go(nav, push = false) {
    const mine = ++newest;
    if (!push) moved = true;
    const replaced = () => mine !== newest;
    const ws = await stage();
    const here = nav.route === "project" && ws.openedProject() === nav.id;
    // Back to the project an earlier navigation is still leaving: wait for how that ends.
    const left = here ? await ws.stageSettled() : await ws.leaveStage();
    if (replaced()) return;
    const unmoved = push && !moved;
    moved = false;
    if (left === false) { stay(here, unmoved); return; }
    if (here) { if (left) ws.drawStage(); return; }   // its canvas has just been taken down
    await open(nav, push, replaced);
  };
}

// One answer of the editor. Ends without one when its page is gone (nothing left to save) or
// after `ms`.
export function waitForAnswer({ gone, ms, every = 100 }) {
  const request_id = Math.random().toString(36).slice(2);
  let answer;
  const promise = new Promise((resolve) => {
    const end = Date.now() + ms;
    const timer = setInterval(() => {
      if (gone()) answer({ ok: true });
      else if (Date.now() >= end) answer({ ok: false, message: "the canvas did not answer in time" });
    }, every);
    answer = (r) => { clearInterval(timer); resolve(r); };
  });
  return { request_id, promise, answer };
}
