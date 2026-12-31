# Telecode

Local-first AI engineering, design, and model studio pairing a unified **Anthropic/OpenAI API proxy** (`:1235`), **Streamable HTTP MCP server** (`:1236`), **custom `llama.cpp` + `open-pencil` patch series**, **PySide6 system tray controller**, **Telegram group bot**, and **four web HTML UIs**:

| Web UI | Route | Purpose |
|---|---|---|
| **Team Mode** | [`/team`](http://127.0.0.1:1235/team) | Persistent agents (`SOUL.md`/`USER.md`/`AGENT.md`/`MEMORY.md`/`HEARTBEAT.md`), multi-step job pipelines (`agent`/`map`/`loop`/`gate`/`reduce`), approvals inbox, and triggers ([`telecode.html`](proxy/static/telecode.html)) |
| **Task Mode** | [`/tasks`](http://127.0.0.1:1235/tasks) | Session-based background tasks, live tool/diff streams, and scheduled/webhook triggers ([`index.html`](proxy/static/index.html)) |
| **TeleDesign** | [`/design`](http://127.0.0.1:1235/design) | Unified HTML prototype + embedded vector layer canvas powered by custom-patched `open-pencil`, multi-agent critique/variations, linting, and exports ([`teledesign.html`](proxy/static/teledesign.html)) |
| **TeleLab** | [`/lab`](http://127.0.0.1:1235/lab) | Live weight surgery, RAM/VRAM/hybrid runtime loader, behavior Stacks (LoRAs + Control Vectors), contrast datasets & CSV test suites, zero-GPU GGUF patching, McNemar checks, and DGM prompt evolution ([`lab.html`](proxy/static/lab.html)) |

Developer docs (architecture, internals, patch details) are in [CLAUDE.md](CLAUDE.md) and [`docs/`](docs/).

## Setup

### Requirements

- Python 3.11+
- Node.js 18+ (for Claude Code, Codex)
- ffmpeg (for video recording)

### 1. Install CLI tools

```bash
npm install -g @anthropic-ai/claude-code
npm install -g @openai/codex
```

### 2. Create a Telegram bot

1. Message @BotFather on Telegram, send `/newbot`
2. Copy the bot token

### 3. Create a Telegram group with Topics

1. Create a new group, add your bot
2. Enable Topics in group settings
3. Make the bot admin with: Manage Topics, Send Messages, Edit Messages
4. Get the group ID: add @userinfobot to the group, copy the chat ID, remove it
5. Get your user ID: DM @userinfobot

### 4. Install

```bash
cd telecode
python3 -m venv .venv
source .venv/bin/activate    # or .venv\Scripts\activate on Windows
pip install -r requirements.txt
```

### 5. Configure

Copy the example and fill in your values:

```bash
cp settings.example.json settings.json
```

Edit `settings.json` — at minimum set these three fields:

```json
{
  "telegram": {
    "bot_token": "your-token-from-botfather",
    "group_id": -100your-group-id,
    "allowed_user_ids": [your-user-id]
  }
}
```

See `settings.example.json` for all available options. `settings.json` is gitignored — never commit it.

API keys can be set from Telegram:

```
/settings tool claude env ANTHROPIC_API_KEY sk-ant-...
/settings tool codex  env OPENAI_API_KEY   sk-...
```

### 6. Run

```bash
python main.py
```

To run in the background without a console window (Windows):

```bash
pythonw main.py
```

### Session & Task Management

Telecode includes a fully-featured stateful **Session and Task Management** system, with persistent **Agents**, multi-step **Job pipelines** (agents, map fan-outs, loops with checks, approval gates, reduces), an **approvals inbox** (web + Telegram buttons) and one **Trigger scheduler** (cron / interval / one-off, webhooks, GitHub, file watch) for self-running work.

- **Stateful Workspaces**: Isolated filesystem directories for each session, with persistent metadata and `data` carrying state across multiple tasks/turns.
- **Persistent Agents** with five OpenClaw-style internal files:
  - **SOUL.md** — identity, tone, values
  - **USER.md** — who the user is, address conventions
  - **AGENT.md** — operating rules / behavioural guidance (auto-renamed to `CLAUDE.md` in the workspace so the underlying CLI auto-loads it)
  - **MEMORY.md** — long-term memory the agent self-curates
  - **HEARTBEAT.md** — YAML-fenced schedule entries that compile to triggers on save (never staged into the workspace)
  - All five files live under `data/agents/<id>/internal/`. SOUL/USER/AGENT/MEMORY are **staged** into the workspace for the run, then **written back** verbatim on exit.
- **Multi-agent Job Pipelines**: a Job's pipeline can be `single`, `sequential` (output of step N → context for step N+1), `parallel` (fan-out to ephemeral sessions), or `custom` (phase-grouped — mix sequential and parallel, e.g. `A → [B ∥ C] → D`). Each step has an optional prompt override and "feed previous phase's output" toggle, and a **kind**: `agent`, `map` (one worker per item of the previous step's handoff, `max_parallel` at a time), `loop` (run → check with a command / a grader agent in a fresh session / a JSON Schema → feed the findings back, up to `max_iterations`), `gate` (the run waits — `awaiting input` — until someone approves in the inbox or on Telegram; edited text on approval becomes the next step's handoff) or `reduce` (merge every handoff of the previous phase).
- **Run + per-step monitor**: each ▶ Run creates a Run record with one task per step, status pills per step, stacked execution monitors with cost/duration/token stats and event streams.
- **Triggers**: one scheduler for everything recurring or event-driven (see below). HEARTBEAT.md entries compile to agent triggers; they fire on schedule while `heartbeat.enabled` is on.
- **Background Task Queue**: Submit jobs (like `CLAUDE_CODE`) that run asynchronously. The model can poll for status and rich tool-use events.
- **Web Interface**: Dual-mode UI for monitoring tasks and managing files:
  - **Team Mode** (`/team`): Workspaces / Agents (with the 5-tab internal-file editor + YAML-validated HEARTBEAT.md) / Jobs (pipeline builder with step kinds, run monitor with map lanes, loop iterations and gate cards) / Triggers.
  - **Task Mode** (`/tasks`): Simplified session-based task submission and monitoring, plus a **Triggers** tab and a **By trigger** history panel.
  - An **approvals** button in the top bar shows how many gates are waiting and opens the inbox.
  - Browser titles ("Telecode-Team" / "Telecode-Task") and icons match the active mode for easy navigation.

#### Triggers

A trigger fires a **target** — a Task-mode prompt, an agent prompt, or a Team job run — from a **schedule** (`cron` in an IANA time zone, `every` N seconds / `15m` / `2h`, or a one-off `at`), from an **event** (a webhook with a per-trigger bearer token, a GitHub webhook with an HMAC secret and event / branch / author / label filters, a file-watch glob with debounce) or by hand ("Fire now"). Every trigger gets the same guarantees: skip-if-running under a lock, catch-up policy (skip or fire once for slots missed while telecode was down), active hours, skip-if-empty (a file or a HEARTBEAT.md section), OK-reply suppression (`HEARTBEAT_OK` / `NO_REPLY` → recorded as ok, no notification), a cheap-model override, a goal (a check command, a `features.json` that must be all passing, max fires, max cost) and auto-pause after K consecutive failures — both notify on Telegram. Pinned constraints are appended at the tail of every fire; event payloads always reach the agent wrapped as `<trigger-payload untrusted="true">`. Claude runs started by triggers use `--permission-mode auto --permission-prompts none` (per-trigger setting) instead of skipping permissions. Sessions are `shared` (one conversation continues across fires) or `fresh`.

The first start after upgrading migrates `data/routines/*.json` into task triggers and HEARTBEAT.md into agent triggers (keeping their counters and last fire times).

REST surface (open like `/api/tasks`, except the two webhook routes, which authenticate per trigger):

| Method | Path | Purpose |
|---|---|---|
| GET / POST | `/api/triggers` | List (secrets masked) / create |
| POST | `/api/triggers/preview` | Next fire times for a schedule + active hours |
| GET / PATCH / DELETE | `/api/triggers/<id>` | One trigger (token shown) / edit / delete (`?delete_session=true`) |
| POST | `/api/triggers/<id>/pause`, `/resume`, `/run-now`, `/token` | Pause, resume, fire now, rotate the webhook token |
| GET | `/api/triggers/<id>/fires` | History: running / completed / ok / skipped / failed / … |
| POST | `/api/triggers/<id>/fire` | Webhook — `Authorization: Bearer <token>`, JSON or text body ≤ 256 KB |
| POST | `/api/triggers/<id>/github` | GitHub webhook — `X-Hub-Signature-256` |

Approvals: `GET /api/approvals`, `POST /api/approvals/<id>/approve` (`{note?, edited_text?}`) and `/reject`.

The scheduler thread starts inside the proxy process, so **triggers only fire while the proxy is running**.

### TeleDesign (design canvas)

**Tray → Open Web UI** (lands on `http://127.0.0.1:1235/design`; the top bar switches to Team and Tasks) opens a design tool that works like Claude Design and pen.dev on a single canvas, with your own CLIs doing the designing.

- **Describe what you want** — the agent asks a few clarifying questions (a form), then builds. Pick the engine per chat: **Claude Code**, **Codex** or **Antigravity**, with **local mode** routing it to your llama.cpp model through the proxy.
- **One canvas, two kinds of board** — *HTML boards* are live generated prototypes, decks and animations; *layer boards* are native vector frames with auto-layout, components and variables (an embedded [open-pencil](https://github.com/open-pencil/open-pencil) editor, saved as `.fig`). Every board has **Canvas / Code / Preview** views, and can be converted either way.
- **Iterate without re-prompting** — pin **comments** on elements and send them as a scoped edit, **inline-edit** text and styles, drag/resize, adjust **Tweaks** sliders the agent exposes, sketch with **draw**; every turn is a **version** you can compare and restore.
- **Design systems** — five built-in (Neutral, Editorial, Midnight, Playful, Technical) plus 16 style directions; create your own from a codebase, GitHub repo, website URL, files or screenshots, with an adherence lint that flags off-system colours, spacing and fonts.
- **Export** — standalone HTML, ZIP, PDF, PowerPoint (image or editable), PNG/JPEG/WEBP, MP4, and a **handoff bundle** for a coding agent; share read-only/comment links.
- **Agents** — run several at once (split the work, side-by-side alternatives, "let it cook" variations, or a critique jury), drive designs from any CLI through the telecode MCP server (`design_*` tools), or from Telegram with `/design <prompt>`.

Settings live under `design.*` (all optional; e.g. `design.preview_port` = 1237 for the sandboxed preview origin, `design.default_engine`). Rebuild the canvas editor after an upgrade with `python tools/build_open_pencil.py` (needs Bun once, not at runtime).

### TeleLab (`/lab` — Model Lab & Weight Studio)

Accessible at `http://127.0.0.1:1235/lab` (or from the top bar switcher / tray menu), TeleLab brings live weight inspection, modular behavior Stacks, dataset-driven steering, and offline GGUF surgery into one workspace:

- **Safe Runtime Loading & Live Memory Estimator**: Load any configured model, custom `.gguf`, or saved Stack in **CPU RAM Only** (`--device none -ngl 0`, zero GPU VRAM impact), **Fast GPU**, or **GPU + RAM** hybrid mode with optional **Memory Saver** lean defaults and real-time RAM / VRAM / Disk estimates (`/api/lab/estimate`).
- **Live Weight Explorer & Heatmap Slice Inspector**: Filter tensors by layer (`L0..L31`) or type (`Attn`, `FFN/MoE`, `SSM`), inspect quantization precision & outlier statistics (`/weights/stats`), plot slice heatmaps, apply targeted operations (`scale`, `add`, `set`, `zero`, `noise`, `project_out`, `project_add`, `row_vector`, AlphaEdit nullspace), undo step-by-step, or reset all edits back to baseline.
- **Behavior Steering & Zero-GPU Offline GGUF Patcher**: Extract contrast vectors, run per-layer separation profiling, and run projected rank-1 orthogonalization (`W' = W - α(W·u)uᵀ`) or streaming SVD delta extraction across 2D dense and 3D MoE tensors (`tools/ablate_gguf.py`, `tools/gguf_patch_export.py`) to produce tiny **`.lora.gguf`** packs, **`.cvec.gguf`** Control Vectors, or standalone patched **`.gguf`** files — zero GPU VRAM required offline. Includes a Super-Weight & Dead-Expert scanner and GGUF binary diff tool.
- **TeleLab Stacks & Tray Integration**: Bundle multiple `.lora.gguf` adapters (with independent scales), `.cvec.gguf` vectors, optional layer drop ranges, and GGUF overrides into named **Stacks** (`llamacpp/telelab_catalog.py`), preview resolved `llama-server` CLI flags, and enable a stack on any model in Telecode via the single `telelab_stack` dropdown in the Tray Settings UI.
- **Contrast Datasets, Verification Test Suites & Before/After Checks**: Build or import custom Contrast Datasets and Test Suites inline or via **CSV / TSV / JSONL / JSON**, verify outputs deterministically across 6 check types (`regex`, `not_regex`, `contains`, `not_contains`, `json_valid`, `python_ast`), and run paired McNemar **Before / After Checks** (`tools/damage_map.py`) comparing LoRA stacks on vs. `0.0` or live weight edits.
- **Routing, Layer Skip Masks & Prompt Evolve (DGM)**: Live MoE/QSA routing telemetry, non-destructive layer skip masks (`LLAMA_PRUNE_LAYERS`), and Darwin-Gödel-style verifiable replay evolution (`services/self_improve/harness_evolve.py`) for `SKILL.md`, system instructions, and tool rules with archive rollback.

### Custom Engine & Canvas Patch Series (`patches/`)

Telecode maintains two reproducible patch series rather than unpinned vendor forks:

#### 1. `llama.cpp` — 7 Independent Union-Merged Patches ([`patches/llama.cpp/`](patches/llama.cpp/series.json))

Pinned onto upstream `571cefad8` using the 3-way `telecode-union` merge driver (`llamacpp/patch_union.py`). Every patch applies standalone (`python tools/patch_series.py independent`) and toggles independently in the Tray UI ([full benchmark notes](docs/llama-patch-series.md)):

| Patch | What it adds |
|---|---|
| `0001-pruning.patch` | Output-head vocabulary subsetting, layer range skip/prune, MoE routing threshold tuning, and `--no-swa-full` truncation |
| `0002-moe-hybrid.patch` | Adaptive hybrid MoE placement (hot experts in VRAM, cold in system RAM), cross-layer lending, hit-rate rebalance, and VMM slab decommit |
| `0003-qwen4-attention-memory.patch` | Host-memory K/V offload (`--kv-host`), hybrid DeltaNet/SSM & Qwen4 attention/indexer memory optimizations |
| `0004-cuda-graphs-and-kernels.patch` | Per-batch CUDA graph variant cache, stable scheduler layout, Blackwell MMVQ, GQA packing, fork kernels, and pool trimming |
| `0005-server-cache-and-scheduling.patch` | **LMCache `LMC6`** (RAM + compressed LZ disk offload, trunk preservation, async save worker, boundary checkpoints), prompt-share coalescing, deferred tool schemas, async decode, and owner-token-guarded **Live Weights** HTTP endpoints (`/weights/*`, `/lora-adapters`, `/diag/routing`) |
| `0006-speculative.patch` | N-gram suffix drafter (`spec-suffix`), block verification, HiDraft far pages, and DFlash conv/lattice tap |
| `0007-fast-load-and-cpu-kernels.patch` | Fast parallel mmap model loader and AVX/CPU `MUL_MAT_ID` (`_x4`, `_xn`, `q8k`) kernels |

#### 2. `open-pencil` — 24 Embedded Vector Canvas Patches ([`patches/open-pencil/`](patches/open-pencil/))

Turns the embedded [open-pencil](https://github.com/open-pencil/open-pencil) vector editor inside TeleDesign (`/design`) into an AI-controllable design canvas:
- Base-path router & bundled asset resolution without service-worker caching (`0001`–`0003`)
- Live automation bridge (`design_*` MCP tools) and server-backed `.fig` persistence adapter (`0004`–`0007`)
- Bidirectional HTML page ↔ native vector layer conversion (`0008`), design token/variable sync (`0009`), slide frame reordering & placeholders (`0010`–`0012`), multi-canvas project storage & deterministic JSON mirrors (`0013`–`0014`)
- Script nodes, composable theme variable axes, component swap slots with in-place hatching, and GLSL shader / mesh gradient fills with time/mouse/backdrop inputs (`0015`–`0024`)

### System tray UI + settings window

`python main.py` (or `pythonw main.py` for no console) starts the
Telegram bot AND a fully-styled system tray / settings window together
in one process.

- **Tray icon** (right-click for subsystem submenus):
    ```
    ⬡/⬢ Llama ▸ status + Auto Start + Load / Unload / Restart
    ⬡/⬢ Proxy ▸ status + Enabled + Debug Dumps
    ⬡/⬢ MCP   ▸ status + Enabled
    ⬡/⬢ Bot   ▸ Start / Stop / Restart polling
    ─
    Open Settings Window   (default left-click)
    ─
    Quit Telecode
    ```
- **Left-click** the tray icon → toggle a frameless dark-themed
  **settings window** with:
  - Sidebar: Status / llama.cpp / Models / Proxy / MCP / Managed / DocGraph / Tools / Telegram /
    Voice / Computer / Sessions / Requests / Logs / Raw
  - **Requests** — live list of recent proxy round-trips (status-colored)
    with a foldable JSON tree inspector on the right.
  - **Logs** — built-in tailing viewer with syntax highlighting for
    timestamps, levels, `[logger.name]`, tracebacks and URLs. Follow /
    Reveal Folder / Open Externally controls.
  - **Numeric values are text inputs paired with sliders** — type `0.73`
    or drag, both work, always linked. No "pick from this list" presets.
  - Animated toggle switches for booleans
  - Dropdowns for enums (API format, protocols)
  - Live sessions table with kill-selected / kill-all
  - Live status tiles refreshed every 1s

- **Every change writes settings.json + calls `config.reload()`** →
  takes effect on the next request that reads the value. Port changes
  (proxy / MCP) still need a telecode restart.
- **Managed-tool toggles** persist to `data/runtime-overrides.json` and
  take effect immediately per request.
- **Last-active llama model** persists to `data/llama-state.json` and is
  used as the implicit default when a request omits `model` — it is
  **NOT** auto-loaded on startup unless `llamacpp.auto_start: true`.

Dependency (already in `requirements.txt`):
```bash
pip install PySide6
```

**Theme**: the window uses a custom dark QSS regardless of your Windows
theme — consistent across setups.

### llama.cpp inference (local models)

Telecode can own a local `llama-server` process end-to-end: the supervisor
spawns, babysits, and model-swaps `llama-server` automatically. Enable it in
`settings.json`:

```json
{
  "llamacpp": {
    "enabled": true,
    "binary": "C:/path/to/llama-server.exe",
    "default_model": "qwen3.5-35b",
    "models": {
      "qwen3.5-35b": {
        "path": "C:/path/to/model.gguf",
        "mmproj": "C:/path/to/mmproj-F16.gguf",
        "ctx_size": 262144,
        "n_gpu_layers": 40,
        "flash_attn": true,
        "cache_type_k": "q4_0",
        "cache_type_v": "q4_0",
        "n_cpu_moe": 31,
        "jinja": true
      }
    }
  }
}
```

Every LM-Studio load-tab knob — plus the v9243 additions (`spec-type` /
`draft-mtp`, `spec-default`, `direct-io`, `check-tensors`, `mmproj-offload`,
`cpu-moe-draft` / `n-cpu-moe-draft`, YaRN fine-tuning, embedding / rerank /
pooling, `metrics` / `slots` / `props`, etc.) — maps to a llama-server CLI
flag. Server-wide flags live under top-level `llamacpp.*`; per-model knobs
under `llamacpp.models.<name>.*` (the tray UI mirrors this split with no
duplicate rows). `spec_type` accepts a comma-separated list so strategies
stack (e.g. `"draft-mtp,ngram-mod"`). Anything not special-cased can be
passed verbatim via `extra_args: [["--flag","val"]]`. See
`settings.example.json` for the full list with safe defaults.

**Version Manager** (tray → llama.cpp page → *Version Manager* card). The
updater overlays each new release onto the install dir and moves every file it
replaces into `<install_dir>/.bak-<ts>/`, so each backup is a real, runnable
previous llama.cpp build. The card lists the **active** binary plus every
backup in a dropdown, and acts on the selected one:

- **Test Selected** — runs that build's `--help` / `--version` and cross-checks
  the flags telecode would emit against it ("would my config run on this
  build?"). llama.cpp renames/removes CLI flags between builds; when an emitted
  flag is unknown/removed or a value falls outside the accepted set, the argv is
  rejected and `llama-server` won't start — this catches it first.
- **Compare Current ↔ Selected** — diffs the flag surface of the active binary
  vs the selected build (flags added / removed / accepted-values changed).
- **Restore Selected** — reverts the install to that backup (stops the
  supervisor first; the displaced current files become a fresh, reversible
  backup). Reload the model afterwards to use it.
- **Audit Active Config** — the cross-check above against the currently
  installed binary.
- **Delete Backup** — prune an old backup to reclaim disk.

Tests/compares run the real binary, falling back to a flag spec cached at
update time if an old backup can't relaunch. Every run appends a report to
`data/logs/cli_audit.log` (visible in the tray Logs section). Run a Test/Audit
after updating llama.cpp.

With `llamacpp.enabled: true`, the proxy at `:1235` becomes the
single endpoint for both Anthropic (`/v1/messages`) and OpenAI
(`/v1/chat/completions`) clients — point `ANTHROPIC_BASE_URL` or
`OPENAI_BASE_URL` at it.

#### Auto-start on login (Windows)

Create a scheduled task (requires admin):

```powershell
Register-ScheduledTask -TaskName "Telecode" `
  -Action (New-ScheduledTaskAction -Execute "pythonw.exe" -Argument "main.py" -WorkingDirectory "C:\path\to\telecode") `
  -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME) `
  -Settings (New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)) `
  -Force
```

Use `pythonw.exe` (not `python.exe`) to keep the terminal hidden.

### HTTPS access via Tailscale Funnel

Exposes the proxy and MCP server over HTTPS with a persistent domain. Required for integrations that run in browser sandboxes (e.g. Claude for Excel/PowerPoint/Word add-ins).

**One-time setup:**

1. Install Tailscale:

   ```powershell
   winget install Tailscale.Tailscale
   ```

2. Log in and enable HTTPS + Funnel on your tailnet:

   ```bash
   tailscale login
   tailscale cert  # enables HTTPS for your machine
   ```

3. Enable Funnel in the [Tailscale admin console](https://login.tailscale.com/admin/acls) — add `"nodeAttrs"` with `"funnel"` capability (see [Tailscale Funnel docs](https://tailscale.com/kb/1223/funnel)).

> **Warning:** the proxy has no login. While the funnel is on, anyone who finds the address (scanners do, within days) can use your models and the whole `/api` surface: agents, tasks, files. It is off by default; turn it on only while you need it.

4. Add the funnel switch, CORS and host settings to `settings.json`:

   ```json
   {
     "proxy": {
       "enabled": true,
       "host": "0.0.0.0",
       "tailscale_funnel": true,
       "cors_origins": ["https://pivot.claude.ai"]
     },
     "mcp_server": {
       "enabled": true,
       "host": "0.0.0.0",
       "cors_origins": ["https://pivot.claude.ai"]
     }
   }
   ```

5. Start Telecode, or flip "Reachable from the internet" on the tray's Proxy page. Telecode turns on:
   - `https://<machine>.<tailnet>.ts.net` → proxy (port 1235)
   - `https://<machine>.<tailnet>.ts.net:8443` → MCP server (port 1236)

   The funnel is turned off again when the setting goes off, when Telecode quits, and at a start with the setting off. If Tailscale is not installed, a warning is logged and the bot runs normally without HTTPS.

**Using with Claude Office add-ins:**

1. Install "Claude by Anthropic" from Microsoft AppSource in Excel/PowerPoint/Word
2. On the sign-in screen, select **Enterprise gateway**
3. Enter gateway URL: `https://<machine>.<tailnet>.ts.net`
4. Enter any API token (the proxy accepts any value)
5. The add-in auto-discovers models from LM Studio via `/v1/models`

The proxy converts LM Studio's OpenAI model list to Anthropic format automatically.

### 7. First session

Send `/start` in the group, or `/new claude work`.

---

## Commands

| Command | Description |
|---|---|
| `/start` | Choose a backend to start |
| `/new <backend> [name]` | Start a named session (e.g. `/new claude work`) |
| `/stop [session_key]` | Stop current session, or all from General (e.g. `/stop claude:work`) |
| `/key <key>` | Send a keyboard key to the terminal |
| `/settings` | Configuration |
| `/help` | List all commands |

### Screen image capture

Capture any window and stream screenshots to a topic (interval = `capture.image_interval` seconds, default 15):

```
/new screen myapp
```

Pick a window from the list. Each frame is sent as a new photo message. The inline control buttons follow the **latest** frame — as new photos arrive, buttons are stripped from the previous one so only the most recent message is interactive:

- ⏸ Pause / ▶ Resume -- pause/resume streaming
- ⏹ Stop -- stop capture (or `/stop screen:myapp` from anywhere)

**Platform support:**
- **Windows**: Uses PrintWindow API -- captures the specific window even if behind other windows
- **Linux**: Uses ImageMagick `import -window`, falls back to mss region capture
- **macOS**: Uses `screencapture -l<wid>`, falls back to mss region capture

Minimized windows are automatically restored before capture.

### Computer control (vision LLM)

Control any window or the entire screen using a vision-capable LLM. The bot captures screenshots, sends them to the LLM, and executes the LLM's actions (click, type, key, scroll):

```
/new computer
```

Pick a window or "Full Screen" from the list. Then send natural language instructions:

- "Navigate to google.com"
- "Click on the search box and type hello"
- "Scroll down and click the blue button"

The LLM performs one action at a time, verifying the result after each step. A screenshot is sent to the topic after each action. The loop continues until the LLM marks the task as done.

**Configuration** in `settings.json` under `tools.computer`:

```json
"computer": {
  "api": {
    "base_url": "http://localhost:1234/v1",
    "api_key": "lm-studio",
    "model": "qwen3.5-9b",
    "format": "openai"
  },
  "capture_interval": 3,
  "max_history": 20,
  "system_prompt": ""
}
```

Works with any OpenAI-compatible or Anthropic-compatible vision API (LM Studio, Ollama, vLLM, etc.), or directly via **Claude Code CLI**. Set `api.format` to `"openai"` (default), `"anthropic"`, or `"claude-code"` to switch. Requires a vision-capable model.

**`claude-code` format** runs `claude -p` as a subprocess with `--output-format json` and `--json-schema`. When `base_url`, `api_key`, or `model` are set, they are passed as `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, and `ANTHROPIC_MODEL` env vars — so the same settings block works for both cloud and local (LM Studio) backends. Leave them empty to use Claude Code's default configuration. Conversation continuity is maintained via `--resume`.

Controls:
- Send a new message to interrupt and give a new instruction
- ⏸ Pause / ▶ Resume inline buttons under the capture message
- ⏹ Stop inline button (or `/stop` from anywhere)

**Requirements:** `pyautogui` (included in requirements.txt)

### Screen video capture

Record a window continuously in video chunks (length = `capture.video_interval` seconds, default 60):

```
/new video myapp
```

Pick a window from the list. The bot records at 3fps, encodes each chunk with ffmpeg (libx264, ultrafast, lightweight), and sends it as a video message. Recording continues until stopped. Each chunk carries inline control buttons and buttons are stripped from the previous chunk as the new one arrives (only the latest video is interactive):

- ⏸ Pause / ▶ Resume -- pause/resume recording (paused time doesn't count)
- ⏹ Stop -- stop recording (or `/stop video:myapp` from anywhere)

### Terminal keys (`/key`)

| Command | Key |
|---|---|
| `/key enter` | Enter |
| `/key esc` | Escape |
| `/key tab` | Tab |
| `/key backspace` | Backspace |
| `/key space` | Space |
| `/key delete` | Delete |
| `/key up` / `down` / `left` / `right` | Arrow keys |
| `/key home` / `end` | Home / End |
| `/key pgup` / `pgdn` | Page Up / Down |
| `/key f1` .. `/key f12` | Function keys |
| `/key ctrl c` | Ctrl+C (interrupt) |
| `/key ctrl d` | Ctrl+D (EOF) |
| `/key alt x` | Alt+X |
| `/key ctrl shift a` | Ctrl+Shift+A |
| `/key y` / `/key n` | Single characters |

### Settings (`/settings`)

| Command | Description |
|---|---|
| `/settings` | Show config summary |
| `/settings reload` | Hot-reload from disk |
| `/settings validate` | Check for issues |
| `/settings get <path>` | Read a value (e.g. `voice.stt.enabled`) |
| `/settings set <path> <value>` | Set and save |
| `/settings tool [key]` | Tool config |
| `/settings tool <key> cmd <cmd...>` | Set startup command |
| `/settings tool <key> flag add/remove <flag>` | Manage flags |
| `/settings tool <key> env <VAR> <value>` | Set env var |
| `/settings tool <key> env <VAR> --delete` | Remove env var |
| `/settings voice stt on/off/url` | Voice config |

### Voice

Send a voice message in a session topic -- transcribed via STT and sent as text. No startup probe or background polling: the first voice message is sent straight to the STT endpoint; if that call fails, subsequent voice messages are short-circuited with an "unavailable" reply until the next success. Requires an OpenAI-compatible STT endpoint (default `http://localhost:6600/v1`).

---

## Settings reference

All options live in `settings.json`. See [`settings.example.json`](settings.example.json) for a complete template. Use the `TELECODE_SETTINGS` env var to point to a different file. Every optional feature is gated by its own `enabled` flag — nothing turns on unless you flip it.

### `telegram` — bot credentials & access control

| Key | Description |
|---|---|
| `bot_token` | Token from @BotFather |
| `group_id` | Forum supergroup ID (starts with `-100`) |
| `allowed_user_ids` | List of Telegram user IDs allowed to use the bot. Empty = open to all |
| `auto_start` | Start Telegram polling automatically at launch (default `false` — lets Telecode boot offline) |
| `auto_restart` | Re-start polling if the updater stops unexpectedly (default `true`) |

### `paths` — state storage

| Key | Description |
|---|---|
| `store_path` | JSON file for topic↔session mapping (default `./data/telecode.json`). Relative paths are resolved from the directory that contains `settings.json` (or `TELECODE_SETTINGS`), not from the process current working directory. |
| `logs_dir` | Log directory (default `./data/logs`). Same resolution rule as `store_path` — keeps `telecode.log` next to `proxy_full_*.json` even when the bot is started from another folder (e.g. `pythonw` / Scheduled Task). |

### `streaming` — Telegram live-message + PTY flush tuning

| Key | Description |
|---|---|
| `interval_sec` | Seconds between live-message edits (default `0.8`) |
| `max_message_length` | Max chars before splitting into a new message (default `3800`) |
| `idle_timeout_sec` | Auto-stop a session after N idle seconds (`0` = off) |
| `idle_sec` | PTY idle-flush threshold — seconds of silence before emitting buffered output (default `2.0`). Per-tool override: `tools.<key>.streaming.idle_sec` |
| `max_wait_sec` | PTY max-wait flush — upper bound on how long to buffer a continuous stream (default `5.0`). Per-tool override: `tools.<key>.streaming.max_wait_sec` |
| `dump_raw_pty` | Write raw PTY bytes to `data/logs/pty_<cmd>_<ts>.bin` + `.txt` for diagnosing missing-output issues. Restart after toggling. |

Short-output shells like `shell` or `powershell` can use tighter values (e.g. `0.5` / `2.5`) so output appears promptly; TUIs like Claude Code benefit from the defaults so spinners/status lines don't spam.

### `voice.stt` / `voice.tts` — speech endpoints (served by VoxType by default)

| Key | Description |
|---|---|
| `voice.stt.enabled` / `voice.tts.enabled` | Turn STT / TTS integration on |
| `voice.stt.base_url` / `voice.tts.base_url` | OpenAI-compatible endpoint (default `http://127.0.0.1:6600/v1`) |

Only `base_url` — telecode addresses the endpoint by host + port; the
server (VoxType) decides which STT/TTS model + voice to use. No `model`
or `voice` keys.

Activation is lazy: the first voice message hits the endpoint directly; health state is driven by the outcome of that real request (and subsequent ones). No startup probe, no 60s poll loop.

### `capture` — screen capture cadence

| Key | Description |
|---|---|
| `image_interval` | Seconds between image capture sends (default `15`) |
| `video_interval` | Seconds per video chunk (default `60`) |

### `mcp_server` — expose tools over MCP

| Key | Description |
|---|---|
| `enabled` | Start the MCP server |
| `host` | Listen address (default `127.0.0.1`) |
| `port` | Listen port (default `1236`) |
| `cors_origins` | CORS allowed origins — empty = disabled |

Ships with `speak`, `transcribe`, `web_search` (`speak` / `transcribe` use the `voice.{tts,stt}.base_url` endpoints above). Add new tools by dropping a `.py` file under `mcp_server/tools/`.

Register with CC: `claude mcp add telecode --transport streamable-http --url http://127.0.0.1:1236/mcp`

### `triggers` / `heartbeat` — the scheduler

| Key | Description |
|---|---|
| `triggers.tick_seconds` | How often due schedules are checked (default `15`; file watch polls every 2 s). |
| `triggers.max_fires_per_tick` | At most this many scheduled fires start per tick (default `4`). |
| `heartbeat.enabled` | HEARTBEAT.md-compiled triggers fire on their schedule only while this is on (default `false`); "Fire now" always works. |
| `heartbeat.ephemeral_ttl_seconds` | Lifetime of a `session: fresh` fire's throwaway session (default `3600`). |

`HEARTBEAT.md` syntax: free-form markdown notes plus one or more `\`\`\`yaml` fenced blocks. Each block is a YAML list of entries, compiled to one trigger each when the file is saved:

```yaml
- name: morning-briefing      # required, unique per file
  cron: "0 9 * * 1-5"         # one of cron / every (900, 15m, 2h, 1d) / at (ISO time, once)
  tz: Europe/London           # IANA zone for cron / at / active_hours (default UTC)
  prompt: |                   # required
    Summarise today's calendar and unread mail. Reply HEARTBEAT_OK if there is nothing new.
  workspace: ephemeral        # ephemeral (fresh copy per fire, default) | persistent (+ workspace_id)
  engine: claude_code         # claude_code | codex | antigravity
  active_hours: "08:00-18:00" # optional; or {start, end, days, tz}
  skip_if_empty: {section: Inbox}   # optional: skip while that HEARTBEAT.md section is empty
  goal: {max_fires: 30}       # optional: check / features / max_fires / max_cost → auto-pause
  enabled: true               # default true
```

### `proxy` — middleware for local models

Sits between Claude Code (or any Anthropic-API client) and LM Studio / Ollama / any OpenAI-compatible backend. Strips tools to keep the context small, injects managed tools the proxy executes locally, and routes per-client via profiles.

| Key | Description |
|---|---|
| `enabled` | Start the proxy |
| `host` | Listen address (default `127.0.0.1`; use `0.0.0.0` for Tailscale Funnel) |
| `port` | Listen port (default `1235`) |
| `tailscale_funnel` | Public HTTPS address through Tailscale Funnel (default `false`; the proxy has no login) |
| `upstream_url` | Backend URL (default `http://localhost:1234` — LM Studio) |
| `debug` | Dump every request (`data/logs/requests/req_*.json`) and the exact body sent upstream per round (`up_<rid>_r<n>.json`), cleared on startup |
| `ping_interval` | Seconds between `event: ping` heartbeats sent to the client during long streams (default `10`). `: keepalive` SSE comments still go out every 2s. |
| `max_roundtrips` | Max intercept round-trips per request before giving up (default `15`). Each ToolSearch / managed tool / auto-load / unloaded-guard consumes one. |
| `tool_search` | Split incoming tools into core (always forwarded) + deferred (searchable via ToolSearch) |
| `drop_client_context` | What to remove from what the client sent, a list of ids: `client_system_prompt`, `reminders`, `agent_types`, `skills`, `mcp_instructions`, `claude_md`, `rules`, `memory` (default `["agent_types"]`). A profile list replaces it (an empty profile list drops nothing) |
| `lift_tool_result_images` | Lift images out of array-form `tool_result` content — LM Studio workaround |
| `location` | User location for the date line (empty = auto-detect via IP) |
| `core_tools` | Default list of tool names that stay core when splitting (profiles can override) |
| `cors_origins` | CORS allowed origins |
| `model_mapping` | Rewrite model IDs: `{"claude-opus-4-6": "qwen3.5-35b-a3b"}` — applied to `/v1/messages` and `/v1/models` |
| `client_profiles` | Per-client behavior routing — see below |

**Always on, no setting** (they only keep the prompt prefix stable or never hurt a client): tools sorted by name; a `system` message arriving mid-conversation is kept in place and re-roled to `user`; the date + location line at the tail of the system block, frozen per conversation (a later day is told once on the newest message); a blind call to a deferred tool gets its schema whenever `tool_search` is on; the template's reasoning effort, each tool description and the unloaded-tool list frozen per conversation; earlier thinking sent as `reasoning_content`; small helper calls (titles, quota probes) pinned to the last llama slot when there are 3 or more. `proxy.log` gets one `prefix ...` line per upstream round: where the request stopped matching the previous one of its conversation, and how many tokens llama.cpp took from its cache. Settings files with the old keys (`sort_tools`, `strip_*`, `keep_*`, `mid_system_messages`, `inject_date_location`, `auto_load_tools`) are converted once on load.

Point `ANTHROPIC_BASE_URL=http://localhost:1235` at the proxy. Also runs standalone: `python -m proxy`.

**Managed tools** — a single drop-in folder, two transports:

- Drop a `.py` in **`mcp_server/tools/`** and it's exposed via both the MCP streamable-HTTP endpoint AND the proxy's intercept loop (auto-bridged by `proxy/managed_tools.py`). Currently registered: `code_execution`, `speak`, `transcribe`, `web_search`.

**Adding a tool:**

```python
# mcp_server/tools/my_tool.py
from mcp_server.app import mcp_app

@mcp_app.tool()
async def my_tool(query: str, limit: int = 10) -> str:
    """One-line description.

    Args:
        query: what to look up
        limit: max results
    """
    return do_thing(query, limit)
```

That's it. FastMCP derives the schema from your type hints + docstring.

**Optional module attributes** — set any of these at module level to customize bridge behavior:

```python
_primary_arg = "query"              # which arg to show in the visibility line
_strip_from_cc = ["my_tool", "MyTool"]  # client tool names to replace
_pre_llm = LLMHook(...)             # enrich args via LLM before handler runs
_post_llm = LLMHook(...)            # rewrite result via LLM before returning
```

Defaults are inferred from the schema if unset.

#### Client profiles (`proxy.client_profiles`)

Match requests by header substring and apply per-client transforms. First match wins; no match = global `proxy.*` defaults. System instruction markdown files live under `proxy/instructions/`.

```json
{
  "name": "office",
  "match": {"header": "Referer", "contains": "pivot.claude.ai"},
  "system_instruction": "office.md",
  "tool_search": false,
  "drop_client_context": ["agent_types", "skills", "mcp_instructions", "memory"],
  "inject_managed": ["code_execution", "web_search"]
}
```

(`inject_managed: ["code_execution"]` already strips the client's `code_execution` and replaces it with our sandbox-backed version — so `strip_tool_names` only needs to cover what we're *not* injecting a replacement for, here `web_search`. `strip_cache_control` defaults to `true` globally — LM Studio rejects the field — so it's omitted here.)

| Key | Description |
|---|---|
| `name` | Label for logging |
| `match.header` | Header name to check (case-insensitive) |
| `match.contains` | Substring that must appear in the header value |
| `system_instruction` | Markdown file in `proxy/instructions/` — prepended to the client's system prompt |
| `tool_search` | Split tools into core + deferred, inject ToolSearch, intercept its calls. Self-contained feature |
| `drop_client_context` | The profile's own drop list (see `proxy.drop_client_context`); absent = the global list |
| `lift_tool_result_images` | Lift image blocks out of array-form tool_results (LM Studio workaround) |
| `core_tools` | Tool names that stay core when splitting. Falls back to `proxy.core_tools` |
| `inject_managed` | List of managed-tool names to inject (e.g. `["web_search", "speak", "code_execution"]`). Strips client's same-name versions and replaces them. Default = all registered managed tools |
| `strip_tool_names` | Hidden tools: drop tools by exact name (`prefix*` by prefix). For Anthropic server-side tools, the name is stable across versions (`web_search`, `code_execution`) so one entry catches every version |
| `strip_cache_control` | Remove `cache_control` keys (defaults to `true` — LM Studio rejects the field) |

The **office** profile unlocks Claude for Excel/PowerPoint/Word against a local model — Office add-ins silently retry unless every turn returns a `tool_use` block, so this profile preserves their tools, strips Anthropic-hosted ones (`web_search_20250305`, `code_execution_20250825`), and swaps in an Office-aware system prompt.

**Intercepts** — four active branches, each produces a `tool_result` for the model plus a live status line for the user:

1. **`ToolSearch`** — BM25 over deferred tools (`select:Name,Name` / `+prefix rest` / keyword search). Returns matching `<functions>` block.
2. **Managed tools** — `web_search`, `code_execution`, `speak`, `transcribe`, plus any `mcp_server/tools/*.py` drop-in (auto-bridged via `managed_tools.py`). Runs `pre_llm → handler → post_llm`.
3. **Auto-load** (always, with `tool_search`) — first blind call to a deferred tool injects its schema and asks the model to retry; the second call passes through to CC for execution.
4. **Hallucination guard** (always on) — any tool_use name outside the known set (core visible ∪ deferred ∪ managed ∪ ToolSearch) triggers BM25 over core+deferred with the bogus name as query; top 5 matches are returned as suggestions in the tool_result (no schemas injected — that would bloat context). Model picks the right name, retries, and auto-load handles the single matched schema.

**Streaming behaviour** — the intercept loop branches on the first `content_block_start`. Intercepted tool names → buffer + handle + retry. Anything else (text, non-intercepted tool_use) → flush live to the client with zero added latency. Large final tool_use payloads (e.g. `execute_office_js` story drafts) stream through as they arrive — no end-of-response timeout.

The FIRST `message_start` event is forwarded to the client immediately (even on an intercept round) so the client's SSE parser commits and renders subsequent status blocks live. Subsequent rounds' `message_start` / `message_delta` / `message_stop` on intercept rounds are dropped so there's still exactly one message envelope per request.

A heartbeat task runs for the entire request (both buffer + passthrough, **across round-trips and during local handler execution**): `: keepalive` SSE comments every 2s for wire-level liveness, plus `event: ping` every `proxy.ping_interval` seconds (default `10`) as Anthropic's official live-progress signal. CC / pivot / Office add-ins recognize the pings and won't time out even on minute-long generations or slow `code_execution` calls.

**Visibility status blocks** — every intercept produces a CC-style `● Tool("arg")\n└  summary` line. `_emit_live_status()` writes the block to the wire **immediately after each handler returns** (under a shared write lock, with the payload writer drained) — so the user sees each tool call the moment it happens, not bundled with the final model reply. A `status_emitted` counter shifts upstream's block indices so everything stays self-consistent on the wire. Examples:

```
● ToolSearch("notebook jupyter")
└  3 schemas loaded: NotebookEdit, ReadNotebook, ConvertNotebook

● WebSearch("dark fantasy 1692")
└  5 results from brave.com

● Loaded mcp__chrome__take_snapshot
└  Schema delivered · awaiting retry

● Blocked: NotebookEdit (unloaded)
└  Model instructed to ToolSearch first

● Unknown tool: read_notebok
└  Suggested: NotebookEdit, ReadNotebook, ReadFile
```

Adding a new managed tool needs zero status-rendering code — `format_visibility()` derives the line from the tool's `primary_arg` and the handler's returned summary.

### `docgraph` — local code graph supervisor (optional)

Telecode supervises **one** [DocGraph](https://github.com/prithwirajs/docgraph) host process (`docgraph host --root … --root … --port <p>`) covering every configured root. The host serves the web UI, the JSON API, **and** the MCP HTTP transport on a single port (`/mcp` is mounted inside the FastAPI host). Telecode bridges those MCP tools into the proxy's managed-tools registry as `docgraph_<tool>` — agents pick which repo to query per call via the closed-enum `root` argument the host emits in the tool schema.

| Key | Description |
|---|---|
| `binary` | Path to the `docgraph` CLI. Empty = autodetect via `shutil.which("docgraph")`, then `<settings_dir>/.venv/Scripts/docgraph.exe`, `~/.local/bin/docgraph.bat`, `~/.docgraph/.venv/Scripts/docgraph.exe`. Same shape as `llamacpp.binary`. |

#### `docgraph.host`

| Key | Description |
|---|---|
| `enabled` | Live-state flag. Off here = host is currently stopped. Doesn't gate Auto-start. |
| `auto_start` | Spawn the host at `main.py:_post_init`. **Independent of `enabled`** — Auto-start fires even when Enabled is off, so the host comes up at boot regardless of the live-state flag. |
| `host`, `port` | Bind address. Defaults: `127.0.0.1`, `5500`. |
| `gpu` | Passed to `docgraph host` as `--gpu`. The embedder transparently falls back to CPU if a GPU session is poisoned mid-inference (e.g. another process saturating the GPU), so this is safe to leave on. |

#### `docgraph.roots`

Array of `{path, watch, pinned?}` entries. Each `path` is registered with the host as `--root <path>`; entries with `watch: true` get `--watch <path>` so the host's per-root awatch task incrementally reindexes on file changes. **The workspace is immutable for a host's lifetime** — adding/removing a root or flipping a `watch` flag requires a host restart (telecode does this automatically when settings are patched and the user clicks Restart).

Entries with `"pinned": true` are protected in the tray UI: the path edit is read-only, the remove button is replaced by a 📌 marker, and `_RootsTable._on_remove` refuses pinned rows defensively. Set up by `setup.ps1`'s "Pin docgraph root" step — it auto-detects the docgraph repo via `-DocgraphRoot <path>` → `~/.local/bin/docgraph.bat` shim → `~/.docgraph` convention, prepends it to `roots`, and stamps `pinned: true`. Pin only restricts the docgraph repo entry; sibling roots, per-root extra paths, and external links remain freely editable.

#### `docgraph.llm` and `docgraph.embeddings`

| Key | Description |
|---|---|
| `llm.{model, host, port, format, max_tokens, max_tokens_wiki, prompts.{docstring, wiki}}` | Optional LLM-augmented docstrings + wiki. Setting `llm.model` is enough to enable. Passed to `docgraph host` / `index` / `wiki` as `--llm-*` flags; long-form prompt overrides materialized to `data/runtime/*.txt` and passed via `--llm-prompt-{docstring,wiki}-file`. |
| `embeddings.{model, gpu, torch_compile, idle_unload_sec}` | Embedding model + GPU opt-in, shared by the index runner and the host. Passed as `--embed-model` / `--gpu` / `--embed-torch-compile` / `--embed-idle-unload-sec`. `idle_unload_sec>0` unloads the model weights after that idle window (reloads lazily). |
| `embeddings.daemon.{enabled, port, idle_exit_sec}` | Route embed + rerank to a shared `docgraph daemon` (one warm model + one CUDA context for the whole host, requests queued). `enabled=true` → host gets `--embed-daemon --daemon-port`; the host spawns the daemon lazily and it runs detached (telecode sweeps its port on stop). `idle_exit_sec>0` → the daemon exits after that idle window to free the ~300 MB CUDA context, respawned on next demand. Off = in-process (context stays until the host exits). Replaces the old `host.auto_restart` VRAM-reaper. |
| `rerank.{default, model, gpu, torch_compile, idle_unload_sec}` | Cross-encoder reranker config. `default=true` flips `/api/search` and MCP search to rerank by default. `gpu=true` runs the reranker on GPU independently from `embeddings.gpu`. When the daemon is enabled it serves reranking too. |
| `wiki.depth` | Max directory depth for wiki page bucketing. |

**No environment variables.** Every config knob in `settings.docgraph.*` is forwarded to docgraph as a CLI flag. The only env vars on docgraph subprocess spawns are `PYTHONIOENCODING=utf-8` + `PYTHONUTF8=1` (govern Python stdio encoding; no CLI equivalent).

#### `docgraph.index`

| Key | Description |
|---|---|
| `workers` | Optional override for the indexer's process pool. `0` = docgraph default. |

**Index runner.** A one-shot per root, triggered manually from the tray (Index button). Two routes: **(a)** if the host is alive, telecode POSTs `http://host:port/api/admin/index?root=<slug>` and the host runs the index pass in-process via its workspace's writer-lock dance — captured Rich progress is streamed back in the response and written to `docgraph_index.log`. **(b)** if the host is down, telecode falls back to spawning `docgraph index <path>` as a subprocess. The host route is preferred because Kuzu's writer lock is exclusive vs. any other connection on the same DB file; running both at once would error out with "Could not set lock on file".

**MCP bridge.** When the host is reachable, telecode opens an MCP streamable-HTTP session against `http://host:port/mcp`, lists tools, and registers each in the proxy's managed-tools registry as `docgraph_<tool>` — appears in the **Managed** section grouped under a `DOCGRAPH` header with a master toggle that flips every child on/off in one click.

**Logs.** `data/logs/docgraph_host.log` (the long-running host child) + `data/logs/docgraph_index.log` (one-shot index runs, truncated per spawn). Live tail in the global Logs section.

### `tools.<key>` — CLI backends

Each key under `tools` becomes a backend available via `/new <key>`. No code changes needed.

| Key | Description |
|---|---|
| `name` | Display name (defaults to title-cased key) |
| `icon` | Emoji icon (defaults to 🔧) |
| `startup_cmd` | Command array run inside the PTY (e.g. `["claude"]`) |
| `flags` | Extra CLI arguments appended to the command |
| `env` | Environment variables (empty values are omitted) |
| `session` | Backend-specific options (e.g. `resume_id` → `--resume`) |
| `streaming.idle_sec` | Per-tool override for the PTY idle-flush threshold (falls back to `streaming.idle_sec`) |
| `streaming.max_wait_sec` | Per-tool override for the PTY max-wait flush (falls back to `streaming.max_wait_sec`) |

Built-in keys: `claude`, `claude-local`, `codex`, `codex-local`, `shell`, `powershell`. Internal non-PTY backends: `screen` (image capture), `video` (recording), `computer` (vision-LLM control).

### `tools.computer` — vision-LLM computer control

| Key | Description |
|---|---|
| `api.base_url` | API endpoint (for `openai`/`anthropic`: HTTP URL; for `claude-code`: sets `ANTHROPIC_BASE_URL` env var, empty = use default) |
| `api.api_key` | API key (for `claude-code`: sets `ANTHROPIC_AUTH_TOKEN` env var) |
| `api.model` | Vision-capable model name (for `claude-code`: sets `ANTHROPIC_MODEL` env var) |
| `api.format` | `"openai"` (default), `"anthropic"`, or `"claude-code"` — selects wire format |
| `capture_interval` | Seconds between captures (default `3`) |
| `max_history` | Conversation turns retained (default `20`) |
| `system_prompt` | Override the built-in prompt (empty = default) |

---

## Architecture & flows

Three services run inside the same process, all launched by `main.py:_post_init`:

```
                              ┌──────────────────────────────┐
                              │        main.py               │
                              │   (single process, asyncio)  │
                              └──────────────────────────────┘
                                   │         │         │
                 ┌─────────────────┘         │         └──────────────────┐
                 ▼                           ▼                            ▼
        ┌──────────────┐          ┌──────────────────┐         ┌──────────────────┐
        │ Telegram bot │          │   Proxy (1235)   │         │  MCP server (1236)│
        │              │          │   aiohttp        │         │  FastMCP ASGI     │
        │ handlers.py  │          │   server.py      │         │  app.py           │
        └──────────────┘          └──────────────────┘         └──────────────────┘
                 │                           │                            │
                 ▼                           ▼                            ▼
        ┌──────────────┐          ┌──────────────────┐         ┌──────────────────┐
        │  sessions/   │          │  Local backend   │         │  External MCP    │
        │  PTY, screen │          │  (LM Studio etc.)│         │  clients         │
        │  video, LLM  │          └──────────────────┘         └──────────────────┘
        └──────────────┘
```

### 1. Telegram bot flow

```
User sends message in topic thread
    │
    ▼
bot/handlers.py:handle_text / handle_voice / handle_document
    │
    ▼
sessions/manager.py:SessionManager.get_session_by_thread
    │
    ▼              (by backend type)
    ├──► sessions/terminal.py   → PTY + pyte screen-diff → bot/live.py:LiveMessage.append → editMessageText
    ├──► sessions/screen.py     → PrintWindow / mss    → bot/live.py:FrameSender → send_photo / send_video
    └──► sessions/computer.py   → capture + vision LLM → pyautogui → edit_message_media

Backends built from settings.json/tools.<key> by backends/registry.py
Topic ↔ session map persisted in store.py (JSON)
```

### 2. Proxy flow

```
Claude Code / Office add-in / any client
    │ POST /v1/messages  (Anthropic format)
    ▼
proxy/server.py:handle_messages
    │
    ├─► _match_profile(headers)                         ← first profile match wins
    ├─► model_mapping (rewrite `model`)
    ├─► profile-driven tool filter                       ← strip_tool_names/types, cache_control
    ├─► inject system_instruction (proxy/instructions/)  ← office.md | system.md
    ├─► inject date + location system-reminder           ← optional
    ├─► split_tools(core, strip, inject_managed)         ← tool_registry.py
    │                                                      injects ToolSearch + managed schemas
    ▼
_handle_streaming (intercept loop, up to proxy.max_roundtrips rounds)
    │  · prepares resp + starts heartbeat (: keepalive 2s, event: ping 10s)
    │  · write_lock shared across the whole request
    │
    ├─► _forward_stream → upstream POST /v1/messages (to LM Studio)
    │     │  branches on FIRST content_block_start:
    │     │
    │     ├─► tool name in intercept set  →  buffer only the tool_use input,
    │     │     return it (nothing written to client yet)
    │     │
    │     └─► text / non-intercepted tool →  flush buffered + stream rest LIVE
    │           to client, indices shifted past any emitted status blocks
    │
    ├─► intercept handler runs:
    │     ├─► ToolSearch       → BM25 search over deferred tools (tool_search.py)
    │     ├─► WebSearch        → Brave scraper (web_search.py)
    │     ├─► code_execution   → Python sandbox (managed_tools.py)
    │     ├─► speak/transcribe → MCP-style handlers (managed_tools.py)
    │     └─► auto-load        → inject schema, request retry
    │
    ├─► _emit_live_status(status_line) → writes `● Tool(arg)` + `└ summary`
    │     synthetic text block to the wire NOW (user sees it immediately),
    │     increments status_emitted counter
    │
    ├─► append [tool_use, tool_result] to body.messages; loop
    │
    └─► final upstream response → _forward_stream streams live to client,
          upstream indices shifted by status_emitted

GET /v1/models → converts OpenAI list → Anthropic list; model_mapping aliases listed first
Everything else → passthrough to upstream
```

### 3. MCP server flow

```
External MCP client (e.g. real CC via `claude mcp add telecode ...`)
    │ Streamable HTTP POST /mcp
    ▼
mcp_server/app.py (FastMCP + Starlette + CORS middleware)
    │
    ▼
mcp_server/tools/*.py   (auto-discovered via pkgutil)
    ├── tts.py         → OpenAI /v1/audio/speech client (speak)
    ├── stt.py         → OpenAI /v1/audio/transcriptions client (transcribe)
    └── web_search.py  → Brave scraper (same backend as proxy's WebSearch)

mcp_server/resources/  ← drop-in auto-discover (empty by default)
mcp_server/prompts/    ← drop-in auto-discover (empty by default)
```

### How the three connect

- **Proxy and MCP share tool implementations** (Brave scraper, TTS, STT) but expose them via different protocols. Local models route through the proxy; external MCP clients connect to the MCP server.
- **Bot sessions can use the proxy as their backend** via `tools.claude-local.env.ANTHROPIC_BASE_URL=http://localhost:1235`.
- **Tailscale Funnel** (optional, off unless `proxy.tailscale_funnel`) exposes both proxy and MCP over HTTPS — lets browser-sandboxed clients (Office add-ins) reach the proxy.

### File map

```
main.py                Entry point — launches bot + proxy + MCP + Tailscale Funnel
config.py              Settings accessors (hot-reloadable)
store.py               JSON persistence for topic↔session map
settings.json          Your config (gitignored)
settings.example.json  Full settings template

backends/              CLI backend system (data-driven from settings.json/tools)
  base.py              CLIBackend abstract base
  registry.py          Auto-builds GenericCLIBackend for each tools.<key>
  params.py            Per-tool param accessors
  implementations.py   Screen / Video / Computer (non-PTY) + GenericCLIBackend

sessions/              Session lifecycle
  manager.py           Start/kill sessions, route messages by thread_id
  process.py           PTY + pyte screen-diff (Unix openpty / Windows pywinpty)
  screen.py            Image capture (PrintWindow/mss) + video (ffmpeg)
  computer.py          Vision-LLM computer control (pyautogui)

bot/                   Telegram layer
  handlers.py          Commands, callbacks, window pickers, capture controls
  live.py              LiveMessage, FrameSender, TypingPinger, per-chat flood backoff,
                       overlap detection, HTML-escape-aware splitting
  topic_manager.py     Create/reuse forum topics
  settings_handler.py  /settings command parser
  rate.py              Stale session cleanup + topic probing

proxy/                 Anthropic/OpenAI-compatible proxy, scheduler & web server (port 1235)
  __main__.py          Standalone entry: python -m proxy
  server.py            aiohttp request handler, SSE streaming & tool-intercept loop
  api_lab.py           TeleLab REST API (`/api/lab/*`) for weights, LoRAs, stacks, datasets & tests
  config.py            Profile + global proxy settings accessors
  tool_registry.py     split_tools + proxy_system_instruction loader
  tool_search.py       BM25 + regex search engine
  managed_tools.py     Managed-tool registry + MCP→proxy auto-bridge
  web_search.py        Brave Search scraper
  llm.py               structured_call(prompt, schema) utility
  instructions/        Profile system prompts (`system.md`, `office.md`)
  static/              Web HTML UIs (`/team`, `/tasks`, `/design`, `/lab`) & shared assets
    telecode.html      Team Mode UI
    index.html         Task Mode UI
    teledesign.html    TeleDesign canvas UI (+ embedded open-pencil editor)
    lab.html           TeleLab model & weight studio UI

llamacpp/              llama-server supervisor, argv/env builders, memory sizing & patch union
  argv.py, config.py   Server-wide & per-model flag/env mapping (`PATCHED_ENV_KNOBS`)
  gguf_info.py         GGUF header inspector & KV working-set sizing
  telelab_catalog.py   Behavior Stacks, `.lora.gguf`/`.cvec.gguf`/GGUF manifest catalog
  patcher.py, patch_union.py, flag_audit.py, updater.py

patches/
  llama.cpp/           7 independent patches (`0001..0007`) + `series.json`
  open-pencil/         24 vector canvas patches (`0001..0024`)

services/              Stateful services (`agent/`, `job/`, `run/`, `triggers/`, `design/`, `self_improve/`, `telemetry/`)
  lab_datasets.py      Contrast dataset & test suite CRUD, CSV/TSV/JSONL/JSON import/export & verifiers

tools/                 GGUF offline abliteration (`ablate_gguf.py`, `gguf_patch_export.py`), `damage_map.py`,
                       `patch_series.py`, benchmarks, and `settings_audit_*.py`

tray/                  PySide6 system tray icon, dark settings window, log/request viewers & matrices
docgraph/              Optional DocGraph code/wiki graph supervisor & MCP bridge

mcp_server/            Streamable-HTTP MCP server (port 1236)
  __main__.py          Standalone entry: python -m mcp_server
  app.py               FastMCP instance + CORS wrapper
  server.py            Background thread launcher
  tools/               Drop-in tool modules (auto-discovered & bridged to proxy)
    approvals.py       Gate approvals
    code_execution.py  Sandboxed Python subprocess
    design.py          `design_*` TeleDesign & canvas automation tools
    stt.py             `transcribe` — POST /v1/audio/transcriptions (VoxType :6600 by default)
    tts.py             `speak` — POST /v1/audio/speech (VoxType :6600 by default)
    web_search.py      `web_search` — Brave scraper
    weights_lab.py     `gguf_*`, `weights_*`, `lab_*` TeleLab tools
  resources/           Drop-in resource modules (auto-discovered)
  prompts/             Drop-in prompt modules (auto-discovered)

voice/                 STT availability + transcription
  health.py            STT availability state — updated by real transcribe calls
  stt.py               Speech-to-text transcription client
```

---

## Troubleshooting

**Bot doesn't respond** -- Check bot_token, ensure bot is admin with Manage Topics.

**Bot stops after a while** -- Read `data/logs/telecode.log.prev`. The log is rotated (not deleted) on every startup, so the previous run's crash trace survives a restart. `sys.excepthook`, a `threading.excepthook`, an asyncio loop exception handler, and a try/except around `run_polling` all route uncaught errors into the log. Under `pythonw` this is the only place the traceback lands.

**CLI exits immediately** -- Missing API key or CLI not installed.

**No output** -- Interactive prompt waiting. Send `/key enter` or `/key y`.

**Screen capture blank/black** -- Window may be on another virtual desktop. Minimized windows are auto-restored.

**Voice not working** -- Start your STT service and send a voice message; the first one hits the endpoint directly and updates health state. No background probe, so there's no "wait 60s after starting STT" anymore.

**Video encoding fails** -- Ensure ffmpeg is installed and on PATH.

**DocGraph host won't start** -- Check the Host card status pill in the DocGraph section, then `data/logs/docgraph_host.log`. If `docgraph.binary` is empty, telecode tries `shutil.which("docgraph")` then a few venv fallbacks; set the absolute path explicitly if those miss.

**DocGraph bridge tools missing from the model's tool list** -- The host must be alive AND `/mcp` must be reachable on its port. Look for `mcp.server.streamable_http_manager: ... session manager started` in `docgraph_host.log` — if it's missing, the FastMCP mount didn't initialize (this means the docgraph version is too old or its uvicorn `lifespan` is off). Most common spawn issue: a registered root has no `.docgraph/` yet — run an Index pass for it first.

**DocGraph index fails with "Could not set lock on file"** -- A `docgraph index` subprocess and the running host both opened the same Kuzu DB. The index runner is supposed to route through `/api/admin/index` when the host is alive — check `docgraph_index.log` for "host route failed: ... falling back to subprocess" and resolve the underlying host-route error rather than disabling the host.
