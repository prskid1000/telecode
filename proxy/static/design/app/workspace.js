// TeleDesign — project workspace: top bar, files rail, stage, side panel, SSE.
import {
  h, icon, btn, mount, clear, api, tryApi, toast, toastError, menu, confirmDialog, promptDialog, bus, P_, encPath, modal,
  fileKind, isHtml, kindLabel, prefs, features, relTime, emptyState, skeleton, fmtBytes,
} from "./core.js";
import {
  S, writeUrl, loadFiles, loadComments, loadVersions, loadAssets, loadBoards, detectEditor, htmlFiles, assetFor, previewUrl,
} from "./state.js";
import { broadcast } from "./bridge.js";
import { currentTheme, toggleTheme } from "./theme.js";

let root = null, es = null, pollTimer = null;
const els = {};

// ── Responsive layout ────────────────────────────────────────────────────
// desktop ≥ 1100 px: rail | stage | side, unchanged.
// tablet 901–1099 px: the rail and the side panel become drawers over the stage.
// tabs ≤ 900 px: one pane at a time behind a bottom tab bar (Chat · Preview ·
// Canvas · Files · More); "phone" (≤ 600 px) is the narrow end of that.
const MQ = {
  tabs: matchMedia("(max-width: 900px)"),
  phone: matchMedia("(max-width: 600px)"),
  tablet: matchMedia("(min-width: 901px) and (max-width: 1099.98px)"),
};
export const isTabs = () => MQ.tabs.matches;
export const isPhone = () => MQ.phone.matches;
const isTablet = () => MQ.tablet.matches;
export const MTABS = [
  { id: "chat", icon: "chat", label: "Chat" },
  { id: "preview", icon: "eye", label: "Preview" },
  { id: "canvas", icon: "canvas", label: "Canvas" },
  { id: "files", icon: "folder", label: "Files" },
  { id: "more", icon: "more", label: "More" },
];
// Deep link → the tab that shows it: a side panel other than chat lives under
// More; an explicit view picks Preview / Canvas; otherwise the chat.
function initialMTab(opts) {
  if (opts.panel && opts.panel !== "chat") return "more";
  if (opts.view === "preview" || opts.view === "code") return "preview";
  if (opts.view === "canvas") return "canvas";
  return "chat";
}
function applyMTab() {
  if (!els.ws) return;
  els.ws.dataset.mtab = S.mtab;
  if (S.mtab !== "canvas") els.ws.classList.remove("m-side");
  if (els.mtabs) for (const b of els.mtabs.querySelectorAll("[data-mtab]")) {
    const on = b.dataset.mtab === S.mtab;
    b.classList.toggle("on", on); b.setAttribute("aria-selected", on ? "true" : "false");
  }
  bus.emit("mtab", S.mtab);
}
// Switch the visible pane on small screens. Keeps S.view / S.panel in step so
// the URL and every other module see the same state as on desktop.
export function setMTab(t) {
  if (t === "more") { moreSheet(); return; }
  S.mtab = t;
  if (t === "chat" && S.panel !== "chat") { S.panel = "chat"; writeUrl(); drawSideTabs(); drawSide(); }
  if (t === "preview" && S.view === "canvas") { S.view = "preview"; writeUrl(); drawViewSwitch(); drawStage(); }
  if (t === "canvas" && S.view !== "canvas") { S.view = "canvas"; writeUrl(); drawViewSwitch(); drawStage(); }
  applyMTab();
}
function drawMTabs() {
  if (!els.mtabs) return;
  const badge = S.comments.filter((c) => c.status !== "resolved").length + S.assets.filter((a) => a.status === "needs-review").length;
  mount(els.mtabs, MTABS.map((t) => h("button", { class: "mtab" + (S.mtab === t.id ? " on" : ""), role: "tab", "aria-selected": S.mtab === t.id ? "true" : "false", dataset: { mtab: t.id },
    onclick: () => setMTab(t.id) }, icon(t.icon), h("span", { class: "mtab-lbl" }, t.label), t.id === "more" && badge ? h("span", { class: "count" }, badge) : null)));
}
function moreSheet() {
  const anchor = els.mtabs?.querySelector('[data-mtab="more"]') || els.title;
  const panelItem = (t) => ({ label: t.label, icon: t.icon, data: { panel: t.id }, checked: S.mtab === "more" && S.panel === t.id,
    hint: t.count && t.count() ? `${t.count()} open` : null, onClick: () => { S.mtab = "more"; setPanel(t.id); } });
  menu(anchor, [
    { heading: "Review and edit" },
    ...SIDE.filter((t) => t.id !== "chat" && (!t.feature || features[t.feature] !== false)).map(panelItem),
    "-",
    { label: S.view === "code" ? "Show the preview" : "Show the code", icon: S.view === "code" ? "eye" : "code", data: { action: "code" }, onClick: () => { S.mtab = "preview"; setView(S.view === "code" ? "preview" : "code"); } },
    features.agents === false ? null : { label: "Agents", icon: "agents", hint: "Run several agents in parallel", onClick: () => import("./exporter.js").then((m) => (m.runs.list.length ? m.runsDialog() : m.agentsDialog())) },
    { label: "Export", icon: "download", onClick: () => import("./exporter.js").then((m) => m.exportMenu(anchor)) },
    { label: "Share", icon: "share", onClick: () => import("./exporter.js").then((m) => m.shareDialog()) },
  ], { width: "260px", cls: "msheet" });
}
// Layout changes (rotation, window resize): the tablet drawers start closed
// for the rail; leaving tablet width restores the saved desktop state.
function applyLayout() {
  if (!els.ws) return;
  const tablet = isTablet();
  els.ws.classList.toggle("tablet", tablet);
  if (tablet) els.rail.classList.add("collapsed");
  else els.rail.classList.toggle("collapsed", !!prefs.get("railHidden", false));
  els.ws.classList.remove("m-side");
  applyMTab();
}
for (const q of Object.values(MQ)) q.addEventListener("change", () => { if (S.route === "project" && els.ws?.isConnected) applyLayout(); });

export const MODES = [
  { id: "view", icon: "cursor", label: "Interact", key: "V" },
  { id: "comment", icon: "comment", label: "Comment", key: "C" },
  { id: "edit", icon: "inspect", label: "Select and inspect", key: "E" },
  { id: "text", icon: "text", label: "Edit text", key: "T" },
  { id: "knobs", icon: "knobs", label: "Move, resize and knobs", key: "K" },
  { id: "draw", icon: "draw", label: "Draw on the design", key: "D" },
];

export function setMode(m) {
  S.mode = m;
  broadcast({ type: "td:set-mode", mode: m });
  bus.emit("mode", m);
}
export function setView(v) {
  if (!["canvas", "code", "preview"].includes(v)) return;
  S.view = v; writeUrl(); drawViewSwitch(); drawStage();
  if (S.mtab) { S.mtab = v === "canvas" ? "canvas" : "preview"; applyMTab(); }
}
export function setPanel(p) {
  S.panel = p; writeUrl(); drawSideTabs(); drawSide();
  if (S.mtab) { S.mtab = p === "chat" ? "chat" : "more"; applyMTab(); }
  if (isTabs()) return;
  if (els.side?.classList.contains("collapsed")) toggleSide(true);
}
export function openFile(path, { view, background = false, agent = false } = {}) {
  if (!path) return;
  // A saved sketch opens in the sketch editor (draw on, save, send to chat).
  if (/\.napkin$/i.test(path) && view !== "code" && !background) { import("./napkin.js").then((m) => m.openNapkin(path)); return; }
  if (!S.tabs.includes(path)) S.tabs.push(path);
  if (!background) {
    S.activeFile = path;
    const v = view || (isHtml(path) ? (S.view === "code" ? "code" : "preview") : "code");
    if (v !== S.view) { S.view = v; drawViewSwitch(); }
    writeUrl();
    drawStage();
    // Small screens: a file the user picked shows at once; one the agent opened
    // waits behind a "Show" action instead of pulling them out of the chat.
    if (S.mtab && !agent) { S.mtab = S.view === "canvas" ? "canvas" : "preview"; applyMTab(); }
  } else bus.emit("tabs");
  drawRail();
  const showLater = background || (agent && isTabs() && S.mtab !== "preview");
  if (agent) toast(`The agent opened ${path}`, { action: showLater ? { label: "Show", run: () => { if (background) openFile(path); else if (S.mtab) setMTab("preview"); } } : null });
}
export function closeTab(path) {
  const i = S.tabs.indexOf(path);
  if (i < 0) return;
  S.tabs.splice(i, 1);
  if (S.activeFile === path) S.activeFile = S.tabs[Math.max(0, i - 1)] || null;
  writeUrl(); drawStage();
}

// ── Open ─────────────────────────────────────────────────────────────────
// Resolves to true once it is open; not when it failed or `replaced()` (a newer navigation) said stop.
export async function openProject(host, pid, opts = {}, replaced = () => false) {
  root = host;
  disconnect();
  mount(root, h("div", { class: "ws" }, h("div", { class: "stage" }, h("div", { class: "stage-body" },
    h("div", { style: { padding: "40px", maxWidth: "520px" } }, skeleton(6))))));
  let project;
  try { project = (await api("GET", P_(pid))).project; }
  catch (e) {
    if (replaced()) return false;
    mount(root, h("div", { class: "ws", style: { display: "grid", placeItems: "center" } },
      emptyState("alert", e.status === 404 ? "Project not found" : "Couldn't open the project", e.status === 404 ? "It may have been deleted." : e.message,
        btn("Back to projects", { icon: "back", onClick: () => bus.emit("navigate", { route: "home" }) }))));
    return false;
  }
  if (replaced()) return false;
  Object.assign(S, {
    route: "project", project, chats: [], chatId: opts.chat || null, files: [], comments: [], versions: [], assets: [], boards: {},
    tabs: [], activeFile: opts.file || null, view: opts.view || "canvas", panel: opts.panel || "chat", mode: "view", selection: null,
    deepBoard: opts.board || null, deepNode: opts.node || null, mtab: initialMTab(opts),
  });
  S.turns = new Map();
  document.title = `${project.title} — TeleDesign`;
  build();
  await Promise.all([loadFiles(), loadComments(), loadVersions(), loadAssets(), loadBoards(), detectEditor()]);
  if (replaced()) return false;
  if (S.activeFile) S.tabs = [S.activeFile];
  else {
    const first = htmlFiles()[0];
    if (first) { S.tabs = [first.path]; S.activeFile = first.path; }
  }
  if (!opts.view && S.activeFile && !htmlFiles().length) S.view = "code";
  writeUrl();
  drawRail(); drawViewSwitch(); drawStage(); drawSideTabs(); drawSide(); drawMTabs(); applyLayout();
  // chat.js listens for project-opened (first prompt) — make sure it is loaded.
  await import("./chat.js");
  if (replaced()) return false;
  connect(pid);
  opened = pid;
  bus.emit("project-opened", { firstPrompt: opts.firstPrompt, styleId: opts.styleId });
  return true;
}
let opened = null;
/** The project on screen, once it is completely open. */
export const openedProject = () => opened;

function build() {
  const title = h("input", { class: "proj-title", value: S.project.title, "aria-label": "Project name", size: Math.max(8, S.project.title.length) });
  title.addEventListener("input", () => { title.size = Math.max(8, title.value.length); });
  title.addEventListener("keydown", (e) => { if (e.key === "Enter") title.blur(); if (e.key === "Escape") { title.value = S.project.title; title.blur(); } });
  title.addEventListener("change", async () => {
    const t = title.value.trim();
    if (!t || t === S.project.title) { title.value = S.project.title; return; }
    try { S.project = (await api("PATCH", P_(S.project.id), { title: t, title_locked: true })).project || { ...S.project, title: t }; document.title = `${t} — TeleDesign`; toast("Renamed", { kind: "success" }); }
    catch (e) { toastError(e); title.value = S.project.title; }
  });
  els.title = title;
  els.viewSwitch = h("div", { class: "seg", role: "tablist", "aria-label": "View" });
  els.saveState = h("span", { class: "save-state" });
  const exportBtn = btn("Export", { icon: "download", onClick: (e) => { const a = e.currentTarget; import("./exporter.js").then((m) => m.exportMenu(a)); } });
  const shareBtn = btn("Share", { icon: "share", onClick: () => import("./exporter.js").then((m) => m.shareDialog()) });
  const agentsBtn = btn("Agents", { icon: "agents", kind: "ghost", title: "Run several agents in parallel", onClick: () => import("./exporter.js").then((m) => (m.runs.list.length ? m.runsDialog() : m.agentsDialog())) });
  els.agentsBtn = agentsBtn;
  const topbar = h("header", { class: "topbar" },
    h("a", { class: "brand", href: "/design", onclick: (e) => { e.preventDefault(); bus.emit("navigate", { route: "home" }); }, title: "All projects" },
      h("span", { class: "brand-mark" }, icon("edit")), "TeleDesign"),
    h("span", { class: "crumb-sep" }, "/"), title,
    h("span", { class: "pill" }, kindLabel(S.project.kind)),
    els.saveState,
    h("div", { class: "center" }, els.viewSwitch),
    h("div", { class: "right" },
      btn("", { kind: "quiet", icon: "panelLeft", cls: "ws-rail-toggle", title: "Toggle files  (Ctrl+Alt+B)", onClick: () => toggleRail() }),
      btn("", { kind: "quiet", icon: "panel", cls: "ws-side-toggle", title: "Toggle side panel  (Ctrl+\\)", onClick: () => toggleSide() }),
      h("span", { class: "divider-v" }),
      agentsBtn, shareBtn, exportBtn,
      btn("", { kind: "quiet", icon: "more", cls: "ws-overflow", title: "More", onClick: (e) => projectMore(e.currentTarget) })));
  els.rail = h("aside", { class: "rail" + (prefs.get("railHidden", false) ? " collapsed" : ""), "aria-label": "Files" });
  els.stagebar = h("div", { class: "stagebar" });
  els.stageBody = h("div", { class: "stage-body" });
  els.stage = h("section", { class: "stage", "aria-label": "Design" }, els.stagebar, els.stageBody);
  els.sideTabs = h("div", { class: "side-tabs", role: "tablist" });
  els.sideBody = h("div", { class: "side-body" });
  const resize = h("div", { class: "side-resize", title: "Drag to resize" });
  els.side = h("aside", { class: "side" + (prefs.get("sideHidden", false) ? " collapsed" : ""), "aria-label": "Assistant and review" }, resize, els.sideTabs, els.sideBody);
  const w = prefs.get("sideW", null); if (w) document.documentElement.style.setProperty("--panel-w", w + "px");
  resize.addEventListener("pointerdown", (e) => {
    resize.setPointerCapture(e.pointerId); resize.classList.add("drag");
    const move = (ev) => { const nw = Math.max(320, Math.min(720, innerWidth - ev.clientX)); document.documentElement.style.setProperty("--panel-w", nw + "px"); prefs.set("sideW", nw); };
    const up = () => { resize.classList.remove("drag"); resize.removeEventListener("pointermove", move); resize.removeEventListener("pointerup", up); };
    resize.addEventListener("pointermove", move); resize.addEventListener("pointerup", up);
  });
  // Tablet drawers close when the stage behind them is tapped.
  const scrim = h("div", { class: "ws-scrim", onclick: () => { if (isTablet()) toggleRail(false); } });
  els.ws = h("div", { class: "ws", dataset: { mtab: S.mtab || "chat" } }, els.rail, els.stage, els.side, scrim);
  els.mtabs = h("nav", { class: "mtabs", role: "tablist", "aria-label": "Workspace" });
  mount(root, topbar, els.ws, els.mtabs);
  // Agents API present? Probe lazily and hide the button when it's missing.
  import("./exporter.js").then((m) => m.loadRuns()).then(() => { if (features.agents === false) agentsBtn.classList.add("hidden"); else drawAgentsBtn(); });
}

export function toggleRail(force) {
  if (isTabs()) { setMTab(force === false || S.mtab === "files" ? "chat" : "files"); return; }
  const hide = force === undefined ? !els.rail.classList.contains("collapsed") : !force;
  els.rail.classList.toggle("collapsed", hide);
  // Tablet drawers are transient; only the desktop layout is remembered.
  if (!isTablet()) prefs.set("railHidden", hide);
}
export function toggleSide(force) {
  if (isTabs()) {
    // Tablet-width canvas: the side panel slides over the editor. Elsewhere the
    // side panel is its own tab.
    if (S.mtab === "canvas" && !isPhone()) { els.ws.classList.toggle("m-side", force === undefined ? !els.ws.classList.contains("m-side") : !!force); return; }
    setMTab(S.mtab === "chat" && force !== true ? "preview" : "chat");
    return;
  }
  const hide = force === undefined ? !els.side.classList.contains("collapsed") : !force;
  els.side.classList.toggle("collapsed", hide); prefs.set("sideHidden", hide);
}

function projectMore(anchor) {
  const p = S.project;
  // On small screens the top bar keeps only this menu, so it also carries the
  // actions the bar would otherwise show.
  const small = isTabs() ? [
    features.agents === false ? null : { label: "Agents", icon: "agents", hint: "Run several agents in parallel", onClick: () => import("./exporter.js").then((m) => (m.runs.list.length ? m.runsDialog() : m.agentsDialog())) },
    { label: "Share", icon: "share", onClick: () => import("./exporter.js").then((m) => m.shareDialog()) },
    { label: "Export", icon: "download", onClick: () => import("./exporter.js").then((m) => m.exportMenu(anchor)) },
    { label: currentTheme() === "dark" ? "Light theme" : "Dark theme", icon: currentTheme() === "dark" ? "sun" : "moon", onClick: () => toggleTheme() },
    { label: "Team Mode", icon: "agents", hint: "Switch app", onClick: () => { location.href = "/team"; } },
    { label: "Task Mode", icon: "list", hint: "Switch app", onClick: () => { location.href = "/tasks"; } },
    "-",
  ] : [];
  menu(anchor, [
    ...small,
    { label: "Rename", icon: "edit", onClick: () => { els.title.focus(); els.title.select(); } },
    { label: "Design system", icon: "palette", hint: S.systems.find((s) => s.id === p.design_system_id)?.name || "None", onClick: () => pickSystem() },
    { label: "Check design-system adherence", icon: "checkCircle", hint: "Hard-coded colours, fonts, off-system components", onClick: () => lintDialog() },
    { label: "Import a .pen file", icon: "upload", hint: "Lossy: no gradients, image fills or prompt nodes", onClick: () => importPen() },
    features.figma === false ? null : { label: "Import from a Figma link", icon: "figma", hint: "Frames come in as pictures on boards", onClick: () => import("./exporter.js").then((m) => m.figmaDialog()) },
    { label: "Save as template", icon: "template", onClick: () => import("./gallery.js").then((m) => m.saveAsTemplate(p)) },
    { label: "Preferences", icon: "settings", onClick: () => import("./exporter.js").then((m) => m.settingsDialog()) },
    { label: "Copy link to this view", icon: "link", onClick: () => navigator.clipboard?.writeText(location.href).then(() => toast("Link copied", { kind: "success" })) },
    "-",
    { label: "Archive project", icon: "archive", onClick: async () => { await api("PATCH", P_(p.id), { archived: true }).catch(toastError); bus.emit("navigate", { route: "home" }); toast("Archived", { kind: "success" }); } },
    { label: "Delete project", icon: "trash", danger: true, onClick: async () => {
      if (!await confirmDialog("Delete project", `Delete "${p.title}" and all its files? This can't be undone.`, { confirm: "Delete", danger: true })) return;
      try { await api("DELETE", P_(p.id)); } catch (e) { toastError(e); return; }
      dropStage(); bus.emit("navigate", { route: "home" });
    } },
  ], { align: "right", width: "240px" });
}

async function lintDialog() {
  const body = h("div", null, skeleton(4));
  modal({ title: "Design-system adherence", subtitle: "Checks every source file against the attached system's rules.", width: "760px", body,
    actions: [{ label: "Close", kind: "ghost" }, { label: "Ask the agent to fix these", kind: "primary", icon: "sparkle", onClick: () => {
      bus.emit("chat-prefill", "Fix the design-system adherence findings: replace hard-coded values with the system's tokens and off-system elements with its components. Change nothing else.");
      setPanel("chat");
    } }] });
  let r;
  try { r = await api("POST", "/api/design/lint", { project_id: S.project.id }, { feature: "lint" }); }
  catch (e) { mount(body, emptyState("alert", e.status === 404 ? "No design system to check against" : "Couldn't run the check", e.status === 404 ? "Attach a design system to this project first." : e.message)); return; }
  const f = r.findings || [];
  const c = r.counts || {};
  if (!f.length) { mount(body, emptyState("checkCircle", "No findings", `${r.files ?? 0} files checked — everything uses the system.`)); return; }
  const sev = { error: "err", warn: "warn", info: "" };
  mount(body, h("div", { class: "row", style: { marginBottom: "10px" } }, h("span", { class: "pill err" }, `${c.error || 0} errors`), h("span", { class: "pill warn" }, `${c.warn || 0} warnings`), h("span", { class: "pill" }, `${c.info || 0} notes`), h("span", { class: "faint" }, `${r.files ?? "?"} files`)),
    h("div", { class: "list-view" }, h("table", { class: "tok-table" }, h("tr", null, h("th", null, ""), h("th", null, "Where"), h("th", null, "Rule"), h("th", null, "Finding")),
      f.slice(0, 300).map((x) => h("tr", { style: { cursor: x.file ? "pointer" : "default" }, onclick: () => x.file && openFile(x.file, { view: "code" }) },
        h("td", null, h("span", { class: "pill " + (sev[x.severity] ?? "") }, x.severity)), h("td", { class: "mono" }, `${x.file || ""}${x.line ? ":" + x.line : ""}`),
        h("td", { class: "mono" }, x.rule || ""), h("td", null, x.message || ""))))));
}
async function importPen() {
  const inp = h("input", { type: "file", accept: ".pen,application/json", class: "hidden" });
  document.body.appendChild(inp);
  inp.addEventListener("change", async () => {
    const f = inp.files[0]; inp.remove();
    if (!f) return;
    const fd = new FormData(); fd.append("file", f, f.name);
    try { const r = await api("POST", P_(S.project.id) + "/import/pen", fd); toast(`Imported ${r.path}. Open it from the canvas editor's File menu.`, { kind: "success" }); loadFiles(); }
    catch (e) { toastError(e, "Import failed"); }
  });
  inp.click();
}
async function pickSystem() {
  const { loadSystems } = await import("./state.js");
  if (!S.systems.length) await loadSystems();
  const anchor = els.title;
  menu(anchor, [{ heading: "Attach a design system" },
    { label: "None", checked: !S.project.design_system_id, icon: !S.project.design_system_id ? "check" : null, onClick: () => setSystem(null) },
    ...S.systems.map((s) => ({ label: s.name, hint: s.status, checked: S.project.design_system_id === s.id, icon: S.project.design_system_id === s.id ? "check" : null, onClick: () => setSystem(s.id) }))]);
}
async function setSystem(id) {
  try { S.project = (await api("PATCH", P_(S.project.id), { design_system_id: id })).project; toast(id ? "Design system attached. The next turn uses it." : "Design system removed", { kind: "success" }); }
  catch (e) { toastError(e); }
}

// ── View switch ──────────────────────────────────────────────────────────
function drawViewSwitch() {
  if (!els.viewSwitch) return;
  mount(els.viewSwitch, [["canvas", "canvas", "Canvas", "1"], ["code", "code", "Code", "2"], ["preview", "eye", "Preview", "3"]].map(([v, ic, l, k]) =>
    h("button", { class: S.view === v ? "on" : "", role: "tab", "aria-selected": S.view === v ? "true" : "false", title: `${l}  (Alt+${k})`, onclick: () => setView(v) }, icon(ic), l)));
}

// ── Stage ────────────────────────────────────────────────────────────────
let stageCleanup = null;
let stageLeaving = null;   // promise while the canvas saves before it is removed
let stageDraw = 0;
let stageDown = false;     // the canvas was taken down and nothing is drawn in its place yet
// The canvas editor saves before its page goes; the stage follows when it has. While it saves,
// further calls only change what is shown next. Everything else is redrawn at once.
export function drawStage() {
  if (!els.stageBody || stageLeaving) return;
  if (!stageCleanup?.leave) { renderStage(); return; }
  if (stageCleanup.current()) return;
  leaveStage().then((left) => { if (left) renderStage(); });
}
// The user stays on the canvas, whichever view was asked for meanwhile.
function backToCanvas() {
  if (!stageCleanup) return;
  prefs.set("canvasEngine", "editor");
  if (S.view !== "canvas") { S.view = "canvas"; writeUrl(); }
  drawViewSwitch();
  if (S.mtab) { S.mtab = "canvas"; applyMTab(); }
}
// Resolves to false when the user stays because the canvas could not be saved.
export function leaveStage() {
  if (stageLeaving) return stageLeaving;
  const leave = stageCleanup?.leave;
  if (!leave) return Promise.resolve(true);
  stageLeaving = leave().catch((e) => { console.error(e); return true; }).then((left) => {
    stageLeaving = null;
    if (left) { endStage(); stageDown = true; } else backToCanvas();
    return left;
  });
  return stageLeaving;
}
// How a leave that is under way ends (true / false), or true when one has just taken the canvas down; else null.
export const stageSettled = () => stageLeaving || Promise.resolve(stageDown || null);
function endStage() {
  stageDraw++;   // a view still being loaded is not drawn any more
  if (stageCleanup) { try { stageCleanup(); } catch {} stageCleanup = null; }
}
// The project is gone: its canvas must not try to save, or ask about edits, any more.
function dropStage() { endStage(); clear(els.stagebar); clear(els.stageBody); }
function renderStage() {
  endStage();
  stageDown = false;
  const draw = stageDraw;
  clear(els.stagebar); clear(els.stageBody);
  const mod = S.view === "code" ? import("./code.js") : S.view === "preview" ? import("./preview.js") : import("./canvas.js");
  mod.then((m) => { if (draw === stageDraw) stageCleanup = m.render(els.stageBody, els.stagebar) || null; }).catch((e) => { console.error(e); toastError(e); });
}
export function modeToolbar() {
  const seg = h("div", { class: "seg icons modes-seg", role: "toolbar", "aria-label": "Interaction mode" });
  // Phones: the same modes behind one button (CSS picks which one shows).
  const compact = h("button", { class: "pick modes-compact", title: "Interaction mode", "aria-label": "Interaction mode", onclick: (e) => menu(e.currentTarget, [{ heading: "Mode" },
    ...MODES.map((m) => ({ label: m.label, icon: m.icon, checked: S.mode === m.id, hint: S.mode === m.id ? "Current" : null, onClick: () => setMode(m.id) }))]) });
  const draw = () => {
    mount(seg, MODES.map((m) => h("button", { class: S.mode === m.id ? "on" : "", title: `${m.label}  (${m.key})`, "aria-pressed": S.mode === m.id ? "true" : "false", onclick: () => setMode(m.id) }, icon(m.icon))));
    const cur = MODES.find((m) => m.id === S.mode) || MODES[0];
    mount(compact, icon(cur.icon), h("span", { class: "lbl" }, cur.id === "view" ? "Interact" : cur.label.split(" ")[0]), icon("chevronDown"));
    compact.classList.toggle("on", cur.id !== "view");
  };
  draw();
  const off = bus.on("mode", draw);
  const wrap = h("span", { class: "modes" }, seg, compact);
  wrap._cleanup = off;
  return wrap;
}

// ── Files rail ───────────────────────────────────────────────────────────
export function drawRail() {
  if (!els.rail) return;
  const up = h("input", { type: "file", multiple: true, class: "hidden" });
  up.addEventListener("change", () => { uploadFiles([...up.files]); up.value = ""; });
  const head = h("div", { class: "rail-head" }, h("span", { class: "t" }, "Files"),
    btn("", { kind: "quiet", icon: "upload", cls: "sm", title: "Upload files", onClick: () => up.click() }),
    btn("", { kind: "quiet", icon: "plus", cls: "sm", title: "New file or sketch", onClick: (e) => menu(e.currentTarget, [
      { label: "New file", icon: "file", onClick: () => newFile() },
      { label: "New sketch", icon: "draw", hint: "Saved to scraps/ as a .napkin", onClick: () => import("./napkin.js").then((m) => m.newNapkin()) },
    ]) }),
    btn("", { kind: "quiet", icon: "refresh", cls: "sm", title: "Refresh", onClick: () => loadFiles().then(drawRail) }), up);
  const body = h("div", { class: "rail-body" });
  if (features.files === false) body.appendChild(emptyState("folder", "File list unavailable", "This server doesn't expose project files yet."));
  else {
    const boards = htmlFiles();
    body.append(h("div", { class: "rail-group" }, icon("canvas"), "Boards", h("span", { class: "faint", style: { marginLeft: "auto", fontWeight: 400 } }, boards.length || "")));
    if (!boards.length) body.appendChild(h("div", { class: "faint", style: { padding: "4px 8px 8px", fontSize: "12px" } }, "Pages the agent writes appear here."));
    boards.forEach((f) => body.appendChild(fileItem(f, true)));
    // Dot-files (sketch thumbnails like scraps/.x.thumbnail.png) are support files, not listed.
    const rest = S.files.filter((f) => !boards.includes(f) && !isInternal(f.path) && !f.path.split("/").pop().startsWith("."));
    if (rest.length) {
      body.append(h("div", { class: "rail-group" }, icon("folder"), "All files"));
      body.append(tree(rest));
    }
  }
  const dz = h("div", { class: "dropzone" }, "Drop files to upload");
  wireDrop(els.rail, dz);
  mount(els.rail, head, body, dz);
}
function wireDrop(target, dz) {
  if (target._dropWired) return;
  target._dropWired = true;
  target.addEventListener("dragover", (e) => { if ([...(e.dataTransfer?.types || [])].includes("Files")) { e.preventDefault(); target.querySelector(".dropzone")?.classList.add("over"); } });
  target.addEventListener("dragleave", () => target.querySelector(".dropzone")?.classList.remove("over"));
  target.addEventListener("drop", (e) => { e.preventDefault(); target.querySelector(".dropzone")?.classList.remove("over"); if (e.dataTransfer.files.length) uploadFiles([...e.dataTransfer.files]); });
}
function tree(files) {
  const rootNode = { dirs: new Map(), files: [] };
  for (const f of files) {
    const parts = f.path.split("/");
    let n = rootNode;
    for (const d of parts.slice(0, -1)) { if (!n.dirs.has(d)) n.dirs.set(d, { dirs: new Map(), files: [] }); n = n.dirs.get(d); }
    n.files.push(f);
  }
  const openDirs = new Set(prefs.get("openDirs:" + S.project.id, []));
  const drawNode = (n, prefix) => {
    const out = [];
    for (const [name, sub] of [...n.dirs].sort()) {
      const key = prefix + name;
      const d = h("div", { class: "tree-dir" + (openDirs.has(key) ? " open" : "") });
      d.append(h("div", { class: "tree-item", onclick: () => { d.classList.toggle("open"); d.classList.contains("open") ? openDirs.add(key) : openDirs.delete(key); prefs.set("openDirs:" + S.project.id, [...openDirs]); } },
        icon("chevronRight", "chev"), h("span", { class: "nm" }, name)), h("div", { class: "tree-kids" }, drawNode(sub, key + "/")));
      out.push(d);
    }
    n.files.sort((a, b) => a.path.localeCompare(b.path)).forEach((f) => out.push(fileItem(f, false)));
    return out;
  };
  return h("div", null, drawNode(rootNode, ""));
}
// Store bookkeeping files: not design sources, so not listed.
const INTERNAL = new Set(["boards.json", "comments.json", "assets.json", "thumbnail.webp", "doc.fig", "docs/canvases.json"]);
// Canvas documents (docs/<id>.fig) open in the canvas, not as files; their read-only
// JSON mirrors (docs/<id>.fig.json) stay listed for review and diffs.
const isInternal = (path) => INTERNAL.has(path) || /^docs\/[^/]+\.fig$/.test(path);
const KIND_ICON = { html: "canvas", script: "code", style: "palette", image: "image", text: "notes", json: "code", napkin: "draw", other: "file" };
function fileItem(f, asBoard) {
  const a = assetFor(f.path);
  const st = a?.status;
  const name = asBoard ? f.path : f.path.split("/").pop();
  return h("div", { class: "tree-item" + (S.activeFile === f.path ? " on" : ""), title: `${f.path} · ${fmtBytes(f.size)}${f.mtime ? " · " + relTime(typeof f.mtime === "number" ? new Date(f.mtime * 1000).toISOString() : f.mtime) : ""}`,
    onclick: () => openFile(f.path), ondblclick: () => openFile(f.path, { view: "code" }),
    oncontextmenu: (e) => { e.preventDefault(); fileMenu(e.currentTarget, f); } },
    icon(KIND_ICON[fileKind(f.path)] || "file"), h("span", { class: "nm" }, name),
    st ? h("span", { class: "dot " + (st === "approved" ? "ok" : st === "changes-requested" ? "err" : "warn"), title: st.replace("-", " ") }) : null,
    btn("", { kind: "quiet", icon: "more", cls: "sm act", title: "File actions", onClick: (e) => { e.stopPropagation(); fileMenu(e.currentTarget, f); } }));
}
function fileMenu(anchor, f) {
  menu(anchor, [
    isHtml(f.path) ? { label: "Open preview", icon: "eye", onClick: () => openFile(f.path, { view: "preview" }) } : null,
    { label: "Open in code", icon: "code", onClick: () => openFile(f.path, { view: "code" }) },
    isHtml(f.path) ? { label: "Open in new tab", icon: "external", onClick: () => window.open(previewUrl(S.project.id, f.path), "_blank", "noopener") } : null,
    { label: "Download", icon: "download", onClick: () => { const a = h("a", { href: `${P_(S.project.id)}/download?path=${encodeURIComponent(f.path)}`, download: "" }); document.body.appendChild(a); a.click(); a.remove(); } },
    { label: "Add to chat", icon: "paperclip", onClick: () => bus.emit("attach", [f.path]) },
    { label: "Copy path", icon: "copy", onClick: () => navigator.clipboard?.writeText(f.path) },
    "-",
    { label: "Delete", icon: "trash", danger: true, onClick: async () => {
      if (!await confirmDialog("Delete file", `Delete ${f.path}? You can restore it from Versions.`, { confirm: "Delete", danger: true })) return;
      try { await api("DELETE", P_(S.project.id) + "/files/" + encPath(f.path)); closeTab(f.path); await loadFiles(); drawRail(); toast("Deleted", { kind: "success" }); }
      catch (e) { toastError(e); }
    } },
  ]);
}
async function newFile() {
  const name = await promptDialog("New file", { label: "Path inside the project", placeholder: "about.html", confirm: "Create" });
  if (!name) return;
  if (!/^[\w./ -]+$/.test(name) || name.includes("..")) { toast("Use letters, numbers, dots, dashes and slashes only.", { kind: "error" }); return; }
  const starter = isHtml(name) ? `<!doctype html>\n<html lang="en">\n<head>\n  <meta charset="utf-8">\n  <meta name="viewport" content="width=device-width, initial-scale=1">\n  <title>${name.replace(/\.html?$/, "")}</title>\n</head>\n<body>\n\n</body>\n</html>\n` : "";
  try { await api("PUT", P_(S.project.id) + "/files/" + encPath(name), new Blob([starter])); await loadFiles(); drawRail(); openFile(name, { view: "code" }); }
  catch (e) { toastError(e, "Couldn't create the file"); }
}
export async function uploadFiles(files) {
  if (!files.length) return [];
  const fd = new FormData();
  files.forEach((f) => fd.append("file", f, f.name));
  try {
    const r = await api("POST", P_(S.project.id) + "/uploads", fd, { feature: "uploads" });
    toast(`Uploaded ${files.length} file${files.length > 1 ? "s" : ""}`, { kind: "success" });
    await loadFiles(); drawRail();
    return r.paths || [];
  } catch (e) { toastError(e, "Upload failed"); return []; }
}

// ── Side panel ───────────────────────────────────────────────────────────
const SIDE = [
  { id: "chat", icon: "chat", label: "Chat" },
  { id: "comments", icon: "comment", label: "Comments", count: () => S.comments.filter((c) => c.status !== "resolved").length, feature: "comments" },
  { id: "versions", icon: "history", label: "Versions", feature: "versions" },
  { id: "review", icon: "checkCircle", label: "Review", count: () => S.assets.filter((a) => a.status === "needs-review").length, feature: "assets" },
  { id: "tweaks", icon: "sliders", label: "Tweaks" },
  { id: "inspect", icon: "inspect", label: "Inspect" },
];
export function drawSideTabs() {
  if (!els.sideTabs) return;
  mount(els.sideTabs, SIDE.filter((t) => !t.feature || features[t.feature] !== false || S.panel === t.id).map((t) => {
    const n = t.count ? t.count() : 0;
    return h("button", { class: "side-tab" + (S.panel === t.id ? " on" : ""), role: "tab", title: t.label, dataset: { p: t.id }, "aria-selected": S.panel === t.id ? "true" : "false", onclick: () => setPanel(t.id) },
      icon(t.icon), h("span", { class: "lbl" }, t.label), n ? h("span", { class: "count" }, n) : null);
  }));
}
let sideCleanup = null;
export function drawSide() {
  if (!els.sideBody) return;
  if (sideCleanup) { try { sideCleanup(); } catch {} sideCleanup = null; }
  clear(els.sideBody);
  const mod = S.panel === "chat" ? import("./chat.js") : import("./panels.js");
  mod.then((m) => { sideCleanup = (S.panel === "chat" ? m.render(els.sideBody) : m.render(S.panel, els.sideBody)) || null; })
    .catch((e) => { console.error(e); toastError(e); });
}
bus.on("comments", () => { drawSideTabs(); drawMTabs(); });
bus.on("assets", () => { drawSideTabs(); drawRail(); drawMTabs(); });
bus.on("files", () => drawRail());

// ── Events (SSE, with a polling fallback) ────────────────────────────────
const EVENT_TYPES = ["turn", "delta", "tool", "todo", "files", "form", "check", "title", "thumbnail", "comments", "assets", "error", "show", "agents", "chat", "docs"];
function connect(pid) {
  closeEvents();   // clears `opened` too: openProject sets it afterwards
  let opened = false;
  try { es = new EventSource(P_(pid) + "/events"); }
  catch { startPolling(); return; }
  es.onopen = () => { opened = true; setLive(true); };
  es.onerror = () => {
    setLive(false);
    if (!opened && es && es.readyState === EventSource.CLOSED) { es = null; startPolling(); }
  };
  for (const t of EVENT_TYPES) {
    es.addEventListener(t, (e) => {
      let data = null;
      try { data = JSON.parse(e.data); } catch { return; }
      handleEvent(t, data);
    });
  }
}
function setLive(on) {
  if (!els.saveState) return;
  mount(els.saveState, h("span", { class: "dot " + (on ? "ok" : "warn") }), on ? "Live" : "Reconnecting…");
  els.saveState.title = on ? "Receiving live updates from the agent" : "Lost the live connection; retrying";
}
function startPolling() {
  if (pollTimer) return;
  mount(els.saveState || h("span"), h("span", { class: "dot" }), "Polling");
  pollTimer = setInterval(() => bus.emit("poll"), 2500);
}
// The project is left: a view still being loaded is not drawn any more.
export function disconnect() { stageDraw++; closeEvents(); }
// Only the event stream: connect() runs right after the first drawStage(), whose view may still be loading.
function closeEvents() {
  opened = null;
  if (es) { es.close(); es = null; }
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}

const refreshFiles = (() => { let t; return () => { clearTimeout(t); t = setTimeout(async () => { await loadFiles(); ensureActiveFile(); bus.emit("files-changed"); }, 250); }; })();
// A project opened before its first page existed: adopt the first page once it lands.
function ensureActiveFile() {
  if (S.activeFile && S.files.some((f) => f.path === S.activeFile)) return;
  const first = htmlFiles()[0];
  if (!first) return;
  S.activeFile = first.path;
  if (!S.tabs.includes(first.path)) S.tabs.unshift(first.path);
  writeUrl();
  bus.emit("tabs");
}

function handleEvent(type, d) {
  if (!S.project) return;
  bus.emit("ev:" + type, d);
  switch (type) {
    case "files":
      refreshFiles();
      loadVersions();
      bus.emit("reload-previews", d.changed || []);
      break;
    case "title":
      if (d.title) { S.project.title = d.title; if (els.title && document.activeElement !== els.title) { els.title.value = d.title; els.title.size = Math.max(8, d.title.length); } document.title = `${d.title} — TeleDesign`; }
      break;
    case "comments": loadComments(); break;
    case "assets": loadAssets(); break;
    case "show":
      if (d.path) openFile(d.path, { background: d.target === "agent", agent: true });
      break;
    case "error":
      if (d.message) toast(d.message, { kind: "error" });
      break;
  }
}

// Clicking on a changed file chip anywhere opens it.
bus.on("open-file", (p) => openFile(p));
bus.on("reload-previews", () => { if (S.view === "canvas") bus.emit("canvas-refresh"); });


// Agents button shows a live dot while a parallel run is active.
async function drawAgentsBtn() {
  const b = els.agentsBtn;
  if (!b) return;
  const m = await import("./exporter.js");
  const active = m.runs.list.filter((r) => m.ACTIVE(r.status)).length;
  mount(b, icon("agents"), h("span", null, "Agents"), active ? h("span", { class: "count" }, active) : null);
}
bus.on("runs", drawAgentsBtn);

// ── App state for agents (PUT …/app-state, read by design_get_app_state) ─
const pushAppState = (() => {
  let t = null, last = "";
  return () => {
    clearTimeout(t);
    t = setTimeout(async () => {
      if (!S.project || features.appState === false) return;
      const sel = S.selection ? { file: S.selection.file, td_id: S.selection.td_id || null, selector: S.selection.selector || null, source_loc: S.selection.source_loc || null,
        node_id: S.selection.node_id || null, text: S.selection.text ? String(S.selection.text).slice(0, 300) : null, mentioned_element: S.selection.mentioned_element ? String(S.selection.mentioned_element).slice(0, 4000) : null } : null;
      const { live } = await import("./interact.js");
      const slide = S.activeFile ? live.slides.get(S.activeFile) || null : null;
      const state = { active_file: S.activeFile, active_board: S.deepBoard || (S.view === "canvas" ? S.activeFile : null), active_chat_id: S.chatId, view: S.view, mode: S.mode,
        selection: sel, slide, open_files: S.tabs.slice(0, 30) };
      const key = JSON.stringify(state);
      if (key === last) return;
      last = key;
      tryApi("PUT", P_(S.project.id) + "/app-state", state, { feature: "appState" }).catch(() => {});
    }, 300);
  };
})();
for (const ev of ["url", "selection", "mode", "slide", "tabs", "chat-switched", "editor-selection"]) bus.on(ev, pushAppState);
bus.on("project-opened", pushAppState);
