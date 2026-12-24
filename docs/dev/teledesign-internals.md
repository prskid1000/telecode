# TeleDesign internals (`services/design/`, `proxy/api_design*.py`, `/design`)

Moved out of CLAUDE.md on 2026-12-08 to keep the per-turn context small; CLAUDE.md keeps a summary.
Keep this file current when the code changes.

Claude Design + pen.dev on **one canvas**, driven by the existing CLIs. Tray → **Open Web UI** (lands here) →
`http://127.0.0.1:<proxy.port>/design`. Architecture: [docs/teledesign.md](teledesign.md); the
interface every module codes against: [docs/teledesign-contract.md](teledesign-contract.md); scope:
[docs/teledesign-parity.md](teledesign-parity.md).

- **Boards.** Layer boards = native open-pencil frames in a canvas document (`docs/<id>.fig`). HTML boards = frames registered in
  `boards.json`, keyed by a **board key** stored inside the frame (open-pencil renumbers node ids on every
  reopen), with the generated page overlaid live in a sandboxed iframe.
- **Turns are direct task sessions, not Team Mode.** One session per project chat (namespace `design`),
  `DESIGN_TURN` task type, cwd = project folder, resumed per engine. `prompt_builder.py` stacks
  `prompts/` in README order; the brief (~55 KB) is split into sections and each is sent only when the
  CLI conversation hasn't seen that exact text (`plan_delivery`: first turn of a chat, or the section
  changed); otherwise the turn points at `.td/brief.md`. Post-turn: done gate (console errors → one fix
  turn) → verifier (`render.verify`) → thumbnail → auto-title. Events: in-process pub/sub → SSE `…/events`.
- **Turn cost (Claude Code, `services/design/engine_opts.py`).** Every API call of a turn re-sends the
  CLI's own context, and a design project sits in `data/design/projects/<id>` *inside this checkout*, so by
  default the CLI walks up and loads this 93 KB CLAUDE.md. Measured on 2.1.282 (trivial first turn, first
  API call): **~99k tokens before, ~37k after** — the rest was this CLAUDE.md + global CLAUDE.md + memory
  (~95k chars), 33 built-in tool schemas (~85k), a 155-skill listing (~30k), user MCP servers and 30–60
  claude.ai connector tools. Defaults: `--strict-mcp-config --mcp-config <only telecode's server>` (also
  drops claude.ai connectors — verified in the init event), `--tools Read,Write,Edit,Glob,Grep,Bash`,
  `--disallowedTools` for the telecode MCP tools meant for outside clients (`design_send_message`, file
  CRUD, speak…; `--disallowedTools` does remove them from the request), `--setting-sources user`,
  `--disable-slash-commands`, `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`.
  All under `design.claude.*` (tray → TeleDesign → Turn cost); flags reach the CLI through
  `EngineRequest.extra_args` (Claude adapter only). `TodoWrite` does not exist in 2.1.282 `-p` at all.
- **Brief delivery.** `design.brief_mode: system` (Claude only): a fresh conversation gets its sections in
  `.td/system-<chat>.md` → `--append-system-prompt-file`, and **the same file is passed on every later
  launch** (the CLI records the system prompt on the first request; identical bytes also keep the cache);
  sections added or changed later go in the message as `## Brief update`. `design.brief_select`
  (`classify_turn`): comment / mention / auto-fix turns and short change requests on a project with
  content are `edit` turns and skip `kind`, `tweaks`, `code_export` and `craft_*` (the deck contract
  stays for slides); unclear → `build`. Licence `<!-- … -->` headers are stripped at load.
- **Per-turn cost.** Claude's `total_cost_usd` (and `modelUsage`) on a resumed session is **cumulative**
  over every invocation of that session, while `usage` is per invocation (verified: turn 2 reported
  $1.04 = $0.92 turn 1 + $0.12). The correction is the Engine Runner's, shared with every caller (see
  "Task engines" → **Per-run cost**), so `turn.usage.cost_usd` is the turn's own. The old per-chat
  `session.data.design_cost[slot]` is only read as the runner's fallback base for chats that predate it.
- **Permission mode & effort.** Per chat (`PATCH …/chats/{cid}` `{permission_mode, effort}`) or per turn
  (turn body, wins), default `design.permission_mode` = **`acceptEdits`** (a turn only edits files in its
  project folder; verified with a real `claude --model haiku --effort low` design launch: the page was
  written, init reported `permissionMode: acceptEdits`). Vocabulary `auto | acceptEdits | dontAsk | plan |
  ask | skip` (null = the setting), mapped per engine by the adapters (table under "Task engines"); it rides
  in the task metadata (`generate._submit`) → `task_bridge` → `EngineRequest.permission_mode` / `effort`.
  In `acceptEdits` Claude's Bash calls that are not simple file operations are denied (nobody is asked).
  `ask` = `approve_tool` via the approvals inbox + Telegram (needs `mcp_server.enabled`, else `auto` + a
  warning); the approve server's config joins the design `--strict-mcp-config` file in **one** variadic
  `--mcp-config a b`. UI: `chat.js` effort menu + phone sheet carry a "Permissions" group.
- **Two origins.** The API/UI on `proxy.port`; generated pages on `design.preview_port` (1237) —
  `preview.py`, CSP `connect-src 'self'`, bridge injected. Every mutating `/api/design/*` route requires a
  JSON/octet-stream/multipart content type and rejects a foreign `Origin` (middleware in `api_design.py`),
  so a preview page can never write. Preflights only pass for `proxy.cors_origins` — never add `*`.
- **Canvas editor** = patched open-pencil static build (`python tools/build_open_pencil.py`, patches in
  `patches/open-pencil/`, vendored at `proxy/static/design/editor/`). Agent tool calls reach the live page
  over `editor_bridge.py`'s WebSocket — no Node at runtime. Rebuild after bumping the tag; `--check` tells
  you whether the series still applies. Never hand-edit the vendored output or the disposable source dir.
- **Canvas documents** (patch 0013): `docs/<id>.fig` + `docs/canvases.json` (`store.list_docs /
  create_doc / update_doc / delete_doc`, `get_canvas / save_canvas(pid, data, doc_id)`); a legacy
  `doc.fig` moves to `docs/main.fig` on first access (`_migrate_docs`; a restored one migrates again).
  The editor opens `?doc=` (absent = default), its bridge socket carries `doc` (`editor_bridge.open_doc`);
  `telecode_doc_list` / `_create` are answered by the proxy, `telecode_doc_open` reloads the page and
  waits for it to register again. REST `…/docs[/{doc}[/canvas|/canvas.json]]`; never delete the open
  or last one (409 / 400). `GET …/editor?doc=` → `doc_id` = the one asked about, `open_doc` = the one
  open. `.fig`, mirrors and `canvases.json` are refused by the Files API (`files._canvas_owned`) and
  left out of share snapshots — they change only through their routes.
- **JSON mirror** (0014): the editor PUTs `docs/<id>.fig.json` after every save; `save_canvas_mirror`
  re-serializes it canonically (sorted keys, LF) and skips identical writes. Read-only, never loaded.
- **Script nodes** (0015): frame + `telecode/script` plugin data → a project `.js` (`@input` header)
  run in a sandboxed iframe + Worker, returns Design JSX; `GET …/editor/scripts?path=` is what the page
  polls. Controls / badges in `app/canvas_nodes.js`.
- **Theme axes** (0016): every variable collection is an axis; a cross-collection alias resolves in the
  node's mode for *that* collection. `telecode_theme_*`, canvas bar **Theme** menu.
- **Slots** (0017, reworked by 0020–0021): a slot is a frame inside a component marked `telecode/slot`
  (its children = default content; `telecode/slot-preferred` = preferred component *names*, ids don't
  survive a reopen). An instance fills it with **real layers of its own** inside its clone of that frame
  and lists it in `telecode/slots {filled}`. Scene-graph sync and fig's override propagation skip filled
  clones (`isFilledSlotClone`); the .fig writer stores a filled slot's layers **under the instance** with
  the schema's `isSlotContent` flag + `telecode/in-slot`; the reader (`attachImportedSlotContent`)
  attaches them after population, populating the instance itself when the first-page lazy import skipped
  its page (the worker's import does the same, so ids agree). Content is edited in place on the canvas;
  a layer drawn / dropped into an unfilled slot of an instance fills it (`extras-host.ts`
  `adoptSlotContent`, queued by `slot-adoption.ts`, which adds the adoption to the undo entry of the edit that
  caused it). Empty slots → `td-editor:slots` → hatched in the shell. Tools
  `telecode_slot_create/list/fill/reset/suggest/prefer/remove`. The 0017 instance-swap slots are gone
  (old documents keep them as plain instance-swap properties).
- **Shader / mesh fills** (0018, extended by 0019–0021): a paint whose `customEffectId` links to
  `telecode/fill:<id>` plugin data — CUSTOM in the graph, written to .fig as **SOLID** (the fallback
  other readers paint) keeping the link. Shaders are SkSL or GLSL (`gradients/glsl.ts`: Shadertoy
  `mainImage` / `void main()`, `#define`, iResolution/iTime/iMouse/iChannel0, samplers; `discard`,
  derivatives, `#if`… refused with the author's line). Inputs: annotations `@color @label @min @max
  @step @range @default` (→ Layer-panel controls: sliders, colour pickers, vec2 pads), `@time`,
  `@mouse`, `@backdrop` (picture of what is painted behind: earlier siblings + ancestors' fills, no
  ancestor rotation) and `sdf(p)` (exact EDT of the rasterised outline). Animation: `extras-host.ts`
  runs a rAF loop only while an animated fill is on the page, in the viewport and the tab visible, and
  **repaints** (`requestRepaint` + node-picture invalidation) — `requestRender` bumps `sceneVersion`,
  which autosave watches. A shader that only reads the mouse is redrawn on pointer movement, not every frame.
  Theme / variable / active-mode changes call the editor's `invalidateAllPictures()` (a descendant's cached
  picture holds resolved colours), and `graph-events.ts` refreshes `@backdrop` fills when a layer changes
  (not per frame of an animated shader behind them). Mesh points get on-canvas handles (`telecode_fill_mesh_edit` begin/move/end =
  one undo step). Exports: PNG = renderer; SVG/PDF ask the registered rasteriser (`setProceduralRasterizer`)
  → PNG pattern; raster export of a backdrop shader renders the whole scene (`nodeNeedsSceneBackdrop`);
  HTML export keeps a PNG background and `data-td-fx` + an inline WebGL runtime (`fx-export.ts`: GLSL as
  written or SkSL → GLSL ES 1.0, textures for backdrop/sdf frozen at export, meshes tessellated), animated
  only while on screen. `window.__tdFxFrames` / `__tdFxState()` expose the loop for tests.
- **Build notes.** `--check` applies each patch after checking it (0008+ extend files 0007 adds). Clone a
  build dir with `core.autocrlf=false` or `git apply` fails on CRLF; keep the series LF. The upstream
  headless-CanvasKit loader breaks on Windows paths (`URL.pathname` → `/C:/…`), so render tests load
  CanvasKit themselves (`tests/engine/render/canvas/procedural-fills.test.ts`).
- **Canvas parity commands** (patches 0008–0011, `telecode_*` bridge commands; REST in
  `api_design_editor.py` under `…/editor/`). **HTML → layers** is *not* open-pencil's dom-css importer on
  the source (TeleDesign pages are React/Babel, and that importer lays out in a 1000px sandbox, only
  positions flex children, reads only data-URL images): `canvas_convert.layout_snapshot` renders the page
  in headless Edge and sends measured boxes/text/images/SVG to `telecode_import_html`, which builds them
  flat (absolute) in a new frame beside the board, one undo step. `{html, css}` still runs the dom-css
  importer. An agent's `telecode_import_html {src}` takes the snapshot server-side too
  (`editor_bridge.call`). **Layers → HTML** = dom-css `exportHTMLBundle` (standalone) via
  `telecode_export_html`; `…/convert {direction:"to-html"}` writes the file + registers a new board.
  **Layer-board Preview** writes that export to `.layers/<slug>-<id>.html` (dot dir: hidden from Files,
  served by the preview origin), re-exported on `td-editor:saved`. **Tokens** (`canvas_tokens.py`):
  tokens.json → collections `Color` (mode per theme) / `Spacing` / `Radius` / `Typography`, upserted by
  name; Pull writes changed values back into the tokens.json it came from (project root, else the staged
  `_ds/<slug>/` copy — replaced on restage) and the matching `--var` in tokens.css. **Slides** = a page's
  top-level frames in layer order; Present renders each via `export_image`, PDF via `export_pdf`.
  **"working…"** marks are plugin data `telecode/placeholder`; the host draws the hatch and clears all
  marks when a turn ends (and on canvas open with no turn running); marks older than 2 h show as stalled.
- **Patch 0012 fixes autosave** of a reopened canvas: the first autosave awaited the .fig population
  worker's original archive, which the worker never answers on failure, and autosave serialises saves —
  so nothing after a reopen (agent or user) was saved until an explicit Save. The wait is now bounded.
  Bridge `select_nodes` / `switch_page` only move the plugin-API selection/page, not the editor's; the
  host's `td-editor:focus` does both. Building from a deep path (e.g. a scratch copy) fails on MAX_PATH
  (sharp's DLL): use a short `--src`; `build_open_pencil.py` keeps the path as given (`absolute()`).
- **Patch 0023** (review fixes): a script run renders into a hidden staging frame and swaps it in only on success; its
  result is dropped when the binding changed or went away meanwhile. An undo step on another page uses
  `undo-step.ts` (snapshots name their page). Failed autosaves retry after 5 / 15 / 30 / 60 s and keep the bytes
  in the editor's recovery store (`unsaved-copy.ts`). Tests: `tests/engine/app/telecode/`.
- **Patch 0024:** `drawStage` / `go` in the shell await `leaveStage()` (the canvas cleanup carries `leave` and `current`;
  10 s limit, then the user is asked); `nav.js` keeps overlapping navigations in order (only the newest is carried out). Variables raise no node events: `variablesFingerprint(graph)` decides whether they
  count as unsaved and whether the original archive may still be exported. `project-store.ts` = the project's tab: use
  it, not the active tab, for saving. `config.docId` is never null after start (`pinTelecodeDocument`). Copies are keyed
  `telecode:<pid>/<doc>:<page>`; a Web Lock marks those of open pages (no locks on plain http over a LAN: there a copy
  of another open tab can be offered). A copy that only reached the in-memory fallback does not
  count as kept. `versions.restore` takes `store._lock` only while it replaces the files the store writes.
- **Render/export** share one headless Edge (`render.py`, CDP, idle-closed, Job-bound); `render.stop()` on
  proxy cleanup. Exports are background jobs under `data/design/exports/` (24 h).
- **Verifier checks.** `render.verify` = console, blank, overflow, small text, hit targets, **WCAG contrast**
  (text vs the background composited from its ancestors' `background-color`; anything with a
  background-image / gradient / media behind the text is *unknown and skipped*, never guessed; `<3:1` major,
  else minor), broken resources, deck checks — plus **layer boards** (`design.verifier.layer_boards`, default
  on): `editor_bridge.inspect_layers` runs open-pencil's own `analyze_overlaps` / `analyze_typography` per page
  and `export_image` of top-level frames, and returns `pen_problems`. It needs the editor page (a .fig is
  only parsed in the browser — no Node at runtime), so with no page attached it **skips with a logged
  reason**. Severity is deliberately conservative: only a node >25% outside its parent is `major` (can wake a
  fix turn); sibling overlaps are minor (a label on a rectangle is a "sibling overlap"). **Directed checks**:
  `verifier.run_check(task=…)` (`POST …/verify`, MCP `design_verify`, CLI `verify --task`) always reports;
  its model pass runs only under `design.local_helpers`, otherwise the report hands the evidence to the
  calling agent (`model.ran: false` + `note`).
- **Live preview console.** `preview.js` relays every `td:console` line to `POST …/console/live` (in memory,
  500/file, `seq` cursor); `design_get_console(source="live"|"headless"|"auto")` reads the user's own view.
- **`design_browser`** (`POST /api/design/browser` → `render.browse`) is the one renderer path that opens a
  caller-supplied URL: a throwaway browser context, `Network.setBlockedURLs` for `ws(s)://*`, and CDP `Fetch`
  pausing **every** request so the host fetches it under `proxy/media_fetch.py`'s rules (http(s), every
  resolved address public) and fulfils it; a 3xx goes back to Edge so each redirect hop is re-checked.
  Blocked requests are listed. Loopback/LAN URLs are refused by design — test with a patched
  `_GuardedFetcher.check`.
- **File ops.** `POST …/file-ops {op: copy|move}` (MCP `design_copy_file` / `design_move_file`): a copy
  inherits the source's assets.json entry as a fresh needs-review registration; a move keeps the entry's id
  and status and repoints boards.json.
- **MCP registration** (`mcp_registration.py`): CLI `mcp add` for Claude Code / Codex / Antigravity / Gemini;
  JSON edit (parse-or-refuse, only our key, one `.telecode-bak`, atomic) for OpenCode / Kiro / Claude Desktop
  (stdio `npx -y mcp-remote <url>` — its config file takes stdio servers only). **Never writes for a client
  that is not installed** (binary / install path, not a leftover config folder — `~/.gemini` exists wherever
  agy does). Tray card: MCP server reachability + "Re-check connection".
- **Headless CLI**: `python -m services.design.cli [--base URL] [--json] projects|create|get|files|send|run|
  export|screenshot|verify|console` over REST only (stdlib urllib; `send` streams the SSE events; `run` is
  the batch form: `--prompt/--tasks/--in x.pen/--engine/--model/--effort/--export/--out`).
- **Share links are snapshots** (`share.py`). Create = the tree (sources, uploads, staged `_ds/`) frozen as
  blobs in the project's `.versions/objects` (shared with history); recipients load it from the **preview
  origin** at `/s/{token}/…` (bridge injected, blobs only — a revoked/expired token 404s there too) and can
  download it as a ZIP (`/api/design/s/{token}/download`). The owner's list shows "N changes since shared";
  `PATCH …/share/{token}` `{resnapshot|role|expires_in}` updates in place (same URL). Create/update return a
  missing-dependency list (relative refs the snapshot lacks). Records from before snapshots (no `snapshot`)
  stay live. Expiry 60 s – 365 d or never; still gated by `design.share.enabled`.
- **Undo on HTML boards = version steps** (`versions.step`, `POST …/versions/undo {path, direction}`): the
  file's distinct states in history order; each step writes the older/newer content and records a `restore`
  version marked `undo` (never destructive). Cursor in `.versions/undo.json`; when the file on disk no
  longer matches the cursor's head (a user/agent edit), redo is dropped and the line rebuilt. Ctrl+Z inside
  the page reaches the host because `td-bridge.js` forwards it as `td:key` (page inputs keep native undo).
- **Chat context + download cards** (`chat.js`). The current preview selection and the editor's selected
  layers ride along with the next turn as removable chips (`selection:{file, board_id, elements:[…]}`,
  Preferences switch `autoContext`). `<download-card path="…" label="…" kind="file|folder|project"/>` in a
  reply becomes a card → `GET …/download?path=&kind=` (folder/project zipped in memory, 512 MB cap); export
  jobs render as cards under the turn they ran in (UI-started ones under "Your exports").
- **Export extras.** PPTX: `googleFontImports` (fonts.googleapis.com only), `resetTransformSelector`,
  `slides:[{index, selector, showJs, delay}]`, `save_to_project_path` (`pptx_export.py`). Standalone HTML
  carries a `<noscript>` full-page picture (`export._noscript_fallback`; `options.noscript:false` to skip).
  **Send to Google Slides** (`gslides.py`): `shutil.which("gws")`, npm shim unwrapped (no shell), `gws auth
  status` checked first and **never** a login — signed out → 412 + "run `gws auth login`"; else PPTX →
  `gws drive files create --upload` with the Slides MIME type. **Figma import** (`figma_import.py`): user
  token at `design.figma.token` (`config.set_nested`), frames → `imports/figma/*.png` + `figma-*.html`
  boards, image URLs through `media_fetch`.
- **Handoff to a coding session** (`handoff.start_session`, `POST …/handoff/session`): new Task-Mode
  workspace session `handoff-<slug>-<hex>` (root namespace, no expiry) with the bundle in `handoff/`, one
  CLAUDE_CODE/CODEX/ANTIGRAVITY task whose prompt names the repo by absolute path (Task Mode owns the CLI's
  cwd, so the agent is told to `cd` there). Repo picker: `GET /api/design/fs/dirs?path=` (dir names only).
- **Sketches** are `scraps/<name>.napkin` (`{type:"td-napkin", image: PNG data URL, board, bbox}`) +
  `scraps/.<name>.thumbnail.png`; draw mode saves one, opening a .napkin reopens it (`app/napkin.js`).
  **Welcome sample**: an empty gallery calls `POST /api/design/welcome` → `templates.ensure_welcome` (once
  per install via `data/design/.welcome.json`; `design.welcome_project: false` disables).
- **Design systems**: seeds in `services/design/seeds/` auto-install on first listing (stable uuid5 ids;
  deleted seeds stay deleted). `systems.py` stages a selective copy into `_ds/`, `lint.py` enforces
  `adherence.json`, `ds_bundle.py` precompiles components (node → Edge → in-browser fallback). Manifest
  `brandFonts` (provided / substituted / missing, list or Claude-Design object form) → `systems.brand_fonts`.
- **MCP tools** live in `mcp_server/tools/design.py` (the normal drop-in framework, auto-bridged to local
  models) and call the proxy over HTTP; canvas tools go through one tool, `design_canvas_call`.
- **Prompts are original.** Claude Design's leaked prompt and pen.dev's skill docs were read for behaviour
  only; never paste their text. open-design adaptations are listed in `prompts/NOTICE`. Every
  `{{placeholder}}` a prompt uses must be supplied by `prompt_builder._stable_values` or the turn — an
  unknown one raises `PromptError` and fails the turn (build every kind once after editing prompts).
- **Babel pitfall in generated/seed JSX:** no object-rest destructuring across `text/babel` files (Babel
  standalone's `_excluded` helper collides globally); wrap files in IIFEs, export via `Object.assign(window, …)`.
