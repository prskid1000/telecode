# CLAUDE.md — Telecode developer guide

Telegram bot running CLI tools (Claude Code / Codex / shell) inside a pseudo-terminal, reading pyte snapshots and posting to forum-topic threads. Also: screen image/video capture, vision-LLM computer control, llama.cpp + dual-protocol proxy, in-process Qt tray, DocGraph host supervisor.

User-facing docs in [README.md](README.md).

---

## Architecture

```
PTY:    handler → SessionManager.send → PTYProcess → pyte → snapshot diff → _LiveMessage → editMessageText
Image:  /new screen   → ScreenCapture(hwnd) → JPEG → _FrameSender
Video:  /new video    → VideoCapture(hwnd)  → ffmpeg → MP4 chunks
Vision: /new computer → ComputerControl     → screenshot → vision LLM JSON → pyautogui → loop
Proxy:  client → translate to OpenAI → model swap → intercept loop → SSE back

Agent → Job → Run (Team Mode):
  Agent owns data/agents/<id>/internal/ — a git repo (SOUL/USER/AGENT/HEARTBEAT, memory/ = MEMORY.md index +
  typed topic files, skills/). See "Agent memory".
  Job.pipeline.steps run sequentially by phase; same-phase in parallel. Step kinds: agent (default) | map
  (fan-out over the previous handoff's items) | loop (body → check → feedback) | gate (human approval,
  run awaiting_input) | reduce (merge the previous phase's handoffs) — the last four own their phase.
  stage_for_run() copies SOUL/USER/MEMORY → workspace (backing up the workspace's own copies), AGENT.md →
  --append-system-prompt-file (Claude) / AGENTS.md (Codex, agy), skills → .agents/skills + .claude/skills; on exit
  the write-back is a git commit run:<id> step:<id> (per-run branch merge when others wrote), restores.
  Engine/model/local per step: step override > run body > agent default. Resume id per (workspace, agent, engine).

Triggers (the one scheduler, both modes): data/telecode.db triggers + trigger_fires. Target task | agent_prompt |
  job; schedule cron(IANA tz) | every | at; events webhook (bearer) | GitHub (HMAC + filters) | file watch.
  Daemon thread in the proxy. HEARTBEAT.md compiles to agent_prompt triggers (fire on schedule only while
  heartbeat.enabled). Routines and the heartbeat loop are gone (migrated once).
Approvals: data/telecode.db approvals (gate | tool | memory) → web inbox badge + Telegram Approve / Edit & approve /
  Reject; gate deadlines (timeout_sec + on_timeout) resolved by a checker thread (decided_by "timeout").
```

- **Session key:** `{backend}:{name}` — no colons in names. Routing by `message_thread_id` only.
- **PTY cwd:** `Path.home()` via `config.pty_cwd()`.
- **Session cleanup:** fast (process.alive) on picker click; full (probe via send+delete) on `/start`; `_LiveMessage`/`_FrameSender`/video callbacks → `handle_topic_gone()`.
- **`/stop`:** in session topic = that one; in General no args = all; `/stop <name>` = specific.

---

## Key files

- `settings.json` — only config source. `config.py` — read/write accessors (always functions for hot-reload), paths resolve relative to settings.json dir.
- `tailscale_funnel.py` — the public address (`proxy.tailscale_funnel`, off by default: the proxy has no login); applied at startup, on the tray toggle, and turned off at quit.
- `main.py` — startup, `asyncio.run(_async_main())`. `bot/supervisor.py` — `BotSupervisor` (full PTB lifecycle + optional auto-restart; `initialize()` deferred so telecode boots offline).
- `store.py` — topics JSON (topic id per `(user_id, session_key)`).
- `sessions/{terminal,screen,computer,manager}.py` — PTY+pyte+diff / image+video capture / vision LLM loop / session lifecycle.
- `bot/{handlers,live,rate,topic_manager,settings_handler}.py` — commands / LiveMessage+FrameSender+TypingPinger / cleanup / topic CRUD / `/settings`.
- `backends/{implementations,registry}.py` — `GenericCLIBackend` + Screen/Video; registry auto-built from `settings.json` tools.
- `voice/*` — STT transcribe + lazy health.
- `process.py` — subprocess lifecycle: Win Job (`KILL_ON_JOB_CLOSE`) binds every spawn to this Python; `kill_process_tree`, `sweep_port` (cmdline-aware orphan killer); `LlamaSupervisor`.
- `llamacpp/{argv,config,state}.py` — build llama-server argv / settings / persist last-active model. `llamacpp/updater.py` — pull llama.cpp release zips, overlay onto the install dir (per-file `.bak-<ts>/` backups), and list/restore/delete those version backups. `llamacpp/flag_audit.py` — probe any binary's `--help` into a flag spec, cross-check telecode's emitted argv against it, and diff two builds' flag surfaces (tray "Version Manager" card).
- `tray/{app,qt_window,qt_sections,qt_proxy_matrix,qt_sampling_matrix,qt_docgraph}.py` — Qt tray on daemon thread; frameless window with sidebar + `QStackedWidget` + live status strip; section builders; Proxy → Behavior and llama.cpp → Sampling Defaults matrices; DocGraph panel.
- `docgraph/{config,process,bridge}.py` — settings / one `HostSupervisor` / MCP-client → managed_tools registration. `docgraph/{stats,index,wiki,progress}_state.py` — TTL'd tray caches.
- `proxy/server.py` — multi-protocol aiohttp proxy (Anthropic / OpenAI / Gemini adapters) + intercept loop + `/v1/responses` passthrough. `proxy/translate.py` — Anthropic↔OpenAI and Gemini↔OpenAI shape, `ReasoningState` `<think>` machine, `AnthropicStreamState` / `GeminiStreamState` rebuild events from OpenAI SSE, `normalize_responses_request` for the Responses passthrough.
- `proxy/{tokenizer,tool_search,tool_registry,managed_tools,runtime_state}.py` — tokenize wrapper / BM25 / `ToolSearch` meta-tool / proxy-handled tools (WebSearch/speak/transcribe + auto-bridged MCP) / overrides JSON.
- `proxy/api_{sessions,tasks,agents,jobs,runs,triggers,approvals}.py` — REST surface (no auth; the two trigger
  webhook routes authenticate per trigger). Any caller-supplied
  URL goes through `proxy/media_fetch.py`, and any caller-supplied filename through
  `JobManager._resolve_in` — the surface has no auth, so neither may be trusted.
- `proxy/llama_caps.py` — functional capability probes against the running llama-server, cached
  per (server, model). `defer_loading` is probed via `/apply-template`, which renders a prompt
  **without inference** — a probe that ran a completion would take the single slot and evict the
  very cache the feature exists to protect. Any failure answers False, i.e. fall back.
- `llamacpp/patcher.py` — checkout / apply `patches/llama.cpp/*.patch` / build / install, behind the
  tray's "Patched Build" card. The source tree is disposable and hard-reset on every fetch; the
  patches are the artifact.
- `proxy/media_fetch.py` — guarded fetch for caller-supplied URLs: http/https only, every resolved
  address must be public (loopback / private / link-local incl. `169.254.169.254` refused), redirects
  re-validated per hop, byte cap enforced while streaming. The proxy runs on the user's machine and
  can reach hosts the caller cannot, so this is the SSRF boundary.
- `services/engine/` — the Engine Runner (`runner.py`, `spawn.py`, `task_bridge.py`, `adapters/`); `services/db/` — `data/telecode.db` (tasks, events, runs, steps, session lineage, approvals, triggers + fires); `services/bus.py` + `proxy/api_events.py` — SSE. See "Task engines".
- `services/task/staging.py` — `stage_for_run()` ctx-mgr: back up the workspace's own same-named files (`data/staging_backups/`, crash-repaired on the next stage), copy in (MEMORY.md = the memory index; agent skills into `.agents/skills/` + `.claude/skills/`, never over the workspace's own), write back as a commit in the agent's internal repo, restore. Per-workspace `Lock`. HEARTBEAT.md NOT staged. See "Agent memory".
- `services/memory/` — agent memory (P4): `repo` (git of `internal/`), `store` (index + topics, migration, pinned), `merge` (`merge3` fallback), `reflection` (trigger → proposal → `memory` approval), `engine_extras()` / `pinned_constraints()`. `services/skills/agent_skills.py` — per-agent skills. REST in `proxy/api_agents.py` (`/memory…`, `/pinned`) and `proxy/api_skills.py` (`/api/agents/{id}/skills…`). UI: `proxy/static/shared/memory.js` + `memory.css`.
- `services/task/task_manager.py` — queue with two pools (`interactive`: Task submits + TeleDesign; `background`: trigger fires, run steps; `tasks.pools.{interactive,background}_workers`, default 4/3, read at startup). One cancel path, `cancel_task()` / `TaskQueue.cancel`: never overwrites a finished task, stamps `completed_at`, tree-kills every pid the handler registered (`task_utils.track_process`). `task_timeout_seconds` is enforced by a watchdog (tree-kill → FAILED `"timeout"`). Finished tasks evicted after 1 h (newest 500 always kept); `start` events keep a prompt digest (first 2 KB + len + sha256), not the prompt.
- `services/session/session_store.py` — session folders + `session.json`. Ephemeral sessions (`data.ephemeral` or namespace `run-parallel`/`trigger`/`heartbeat`) are deleted on expiry; everything else is a workspace: absolute TTL ignored, idle expiry **archives** to `data/task_sessions/_archived/<ns|~root>/<id>`, and `ensure()` (every submit) restores it and refreshes `last_used_at`. A session with a pending/running task never expires. Idle `0` = never; `POST /api/sessions` without a TTL creates a never-expiring workspace. `GET /api/sessions?include_archived=1`, `POST /api/sessions/{id}/restore`.
- `services/task/safe_paths.py` — `validate_id` / `resolve_in`, used by the agent, job and run stores and their APIs (bad id or escaping filename → 400).
- `services/triggers/*` — the one scheduler (see "Triggers"). `services/approvals.py` — the approvals inbox (see "Approvals").
- `services/run/executor.py` — pipeline driver: Run → Step → Attempt (attempts live in the step record). Per-step **session policy** `resume|fork|fresh|fresh_handoff|ephemeral` (blank = resume for a single-step phase; a parallel phase is always ephemeral). Each attempt: shadow-git snapshot before/after → structured **handoff** (`services/run/handoff.py`; Claude `--json-schema`, Codex `--output-schema`, agy `--json-schema <file>` (fallback: a `.telecode/handoff.json` it wrote), else derived from the reply) → artifacts copied to `data/runs/<run>/artifacts/<step>/` → the next step gets `<handoff>` blocks. **Budgets** (`services/run/budget.py`): run budget (POST body over `job.budget`) split over remaining steps, per-step override, enforced per attempt (tokens/wall clock by the runner, Claude `--max-budget-usd`) → `budget_exceeded`. **Retries**: `retry_step(run, step, retry|retry_clean)` continues downstream; `spec.auto_retry` for transient failures. `step_diff` / `revert_step`. Runs/steps can be `budget_exceeded`; `reconcile_orphaned_runs()` marks leftovers `interrupted` (retryable). **Step kinds (P3)**: `map` (workers in `step.workers[]`, `max_parallel`, even budget share per worker, ephemeral copies — or `worker_session: fork`: each worker gets its OWN copy of the planner's post-step workspace plus a fork of the planner's conversation, so forks run in parallel; `services/run/fork_workspace.py` copies the planner's Claude `<id>.jsonl` into `~/.claude/projects/<encoded cwd>/` of the worker folder (every non-alphanumeric char of the absolute cwd → `-`) (Claude resumes only from its own cwd's project dir; `CLAUDE_CONFIG_DIR` honoured) and removes the copy after; Codex rollouts are global so `exec fork` needs nothing; agy / cross-engine / missing session file / a CLI "no conversation found" → that worker alone runs fresh + the planner's handoff, `worker.fork_fallback` says why; workers' files come back as artifacts only, never into the planner workspace; real concurrency is capped by `tasks.pools.background_workers`), `loop` (`step.iterations[]`; check = command in the workspace / grader agent in a FRESH session on a copy / JSON Schema via `services/run/jsonschema_lite.py`), `gate` (approval row → step + run `awaiting_input`, driver exits; `_on_gate_decided` resumes from the next phase — edited text = the gate's handoff — or ends the run `rejected`; optional `timeout_sec` / `on_timeout`, see "Approvals"), `reduce` (all previous handoffs + merge instructions, fresh by default). Trigger-fired runs carry `overrides.permission_mode` and `job_snapshot.context/pinned`. Details: docs/agent-team-architecture.md "P2 as built" / "P3 as built".
- `services/snapshots/` — shadow git per workspace (`data/snapshots/<ns|root>--<sid>.git`, `--git-dir/--work-tree` only, never the workspace's own `.git`): parentless commits kept by `refs/snapshots/*`, `take / log / latest / changed_files / diff / restore (safety snapshot first) / export (git archive into a new folder) / prune`; `tasks.snapshots.{enabled,keep,max_file_mb,max_repo_mb}`. Routes under `/api/sessions/{sid}/snapshots` and `/api/runs/{run}/steps/{step}/{diff,revert,retry,artifacts/…}`.
- `services/design/**`, `proxy/api_design*.py`, `proxy/static/teledesign.html` + `proxy/static/design/` — TeleDesign (see its section).
- `mcp_server/app.py`, `tools/*` — FastMCP (stateless streamable HTTP, port 1236). Drop-in auto-discovery. `tools/approvals.py` = `approve_tool` (P5 permission prompts).
- `services/telemetry/*`, `proxy/api_telemetry.py`, `proxy/api_continue.py`, `services/engine/{otel,handover}.py` — P5 observability, safety, cross-engine continue (see "Task engines").

---

## Rules (do not break)

1. Only `settings.json` (env var `TELECODE_SETTINGS` to relocate).
2. Always `config.foo()`, never cached module constants for changeable values.
3. Sessions key `backend:name`; routing by `thread_id` only.
4. Real PTY (Unix openpty / Windows ConPTY via pywinpty). llama-server owned by `LlamaSupervisor` — don't spawn manually.
5. Telegram: `ParseMode.HTML` + `html.escape()` user/process text.
6. No in-bot AI, no separate memory layer — CLIs own context.
7. `cache_control` always stripped in translator.
8. Internal canonical shape is OpenAI. Protocol concerns live only in `ClientAdapter` subclasses + `proxy/translate.py`.
9. DocGraph config is CLI-flag-only — no `DOCGRAPH_*` env vars.

---

## PTY output (`sessions/terminal.py`)

Raw bytes → pyte `HistoryScreen`+`Stream` → snapshot → diff vs previous (patience anchors + segment diff + similar-line filter so spinners don't spam) → emit on idle (2s default) or max-wait (5s); poll every 5s. `send()` appends `\r` (not `\n`) so TUIs accept the line. Tunable per-tool via `tools.<key>.streaming.{idle_sec,max_wait_sec}`.

## Capture (`sessions/screen.py`, `sessions/computer.py`)

`enumerate_windows()` platform-specific (Win EnumWindows+DWMWA_CLOAKED; Linux wmctrl/xdotool; macOS CGWindowList). `capture_window()`: PrintWindow (Win, z-order-independent), `import` (Linux), `screencapture` (macOS), mss fallback. Session 0 (Win service) spawns helper via `WTSQueryUserToken`+`CreateProcessAsUser`.

`VideoCapture(hwnd, duration=capture.video_interval, fps=3)` saves JPEGs → `ffmpeg libx264 -preset ultrafast -crf 32 -pix_fmt yuv420p`. `scale=trunc(iw/2)*2:trunc(ih/2)*2` for libx264 even-dim.

`ComputerControl(hwnd)` is duck-type compatible with PTYProcess/ScreenCapture. `hwnd=0` (`FULL_SCREEN_HWND`) = full screen via mss. Mouse cursor drawn as red crosshair. Screenshots = physical pixels, window rect = logical — ratio handles DPI; `pyautogui` gets logical coords. Loop: capture → vision LLM `{thought, done, action}` → pyautogui → post-action capture → repeat. `wait` capped at 30s. LLM API: openai / anthropic / claude-code (uses `--resume` + `--json-schema`, forwards `base_url`/`api_key`/`model` as `ANTHROPIC_*` env). First screenshot = new photo; subsequent = `edit_message_media`.

---

## Subprocess lifecycle (`process.py`)

- **Win Job Object** — every spawn bound to a process-wide Job flagged `KILL_ON_JOB_CLOSE`. atexit fallback without pywin32.
- **`kill_process_tree(pid)`** — graceful first; `taskkill /T` on Win, `killpg` on Unix.
- **`sweep_port(port, whitelist)`** — kills orphans whose exe **or** cmdline matches the whitelist; foreign listeners logged.
- **`LlamaSupervisor`** — one active llama-server; callers that send requests use `async with sup.use_model(name)` (load or switch + count the request in one step; `ensure_model` = the same with an empty block, for tray / startup). Switch = drain: in-flight requests are never killed. `_wait_ready` polls `/health`, checks `proc.poll()` per iteration; after `status:"ok"` returns at once when the OS says our child owns the listening port (`_listener_pid`), else re-polls 1s later to catch orphans. Inflight-gated idle unload. `run_exclusive(fn, *args)` = drain, unload, run a blocking job with every new request held until it ends (the load benchmark). Windows stop = force kill straight away: nothing graceful reaches a windowless llama-server (taskkill without /F, CTRL_BREAK and even CTRL_C were measured not to end it). When `taskkill /F` itself times out (a loaded machine, 2026-12-17) the child is ended directly (`proc.kill()`), and a load refused because the old server still holds the GPU first tries that kill again. When /health goes quiet the watchdog logs a machine snapshot (`llamacpp/stall_diag.py`: RAM, commit, page faults, busiest processes, disk, GPU) at the first miss and before the restart.

Child refuses to die: check `tasklist /FI "IMAGENAME eq llama-server.exe"` — should empty within ~2s after telecode exits. If not, Job didn't take (look for `could not create Job Object` — usually missing pywin32).

---

## System tray UI (`tray/`) - details: [docs/dev/tray-ui.md](docs/dev/tray-ui.md)

Qt tray + settings window on a daemon thread inside the bot process (no separate process or webview). Read the doc before
touching a page. The rules that matter most:
- **Nothing blocking on the Qt thread, ever** (subprocess, git, `--help` probes, nvidia-smi, GGUF reads, HTTP, big file reads,
  sleeps, `.result()` waits): use `tray/qt_bg.py` (`run_in_bg`, `submit`, `BgValue`); never start a `threading.Thread` from the Qt
  thread. Big pages are generators filled in 25 ms slices. The stall watchdog (`tray/qt_stall.py`) logs `UI stall: ...`; a WARNING
  from it is a bug to fix.
- Settings writes go through `patch_settings` / `remove_path` (write-behind, `settings_bus` fires); building a page never writes
  settings.json.
- **One editable control per setting**; other places show a read-only mirror. Dependent rows use `_dependent` / `_shown_when`.
- Async work from the tray: `asyncio.run_coroutine_threadsafe(coro, bot_loop)`. Quit -> `app.bot_data["_request_stop"]()`.

---

## DocGraph integration (`docgraph/`) - details: [docs/dev/docgraph.md](docs/dev/docgraph.md)

Telecode supervises **one** `docgraph host` (all configured roots, port 5500: web UI + JSON API + MCP); the bridge registers its tools
as `docgraph_<tool>` managed tools. Config is CLI-flag-only (rule 9). Indexing goes through the host's `/api/admin/index` when it is up
(the Kuzu writer lock is exclusive). Logs: `data/logs/docgraph_host.log`, `docgraph_index.log`.

---

## Triggers (`services/triggers/`, `proxy/api_triggers.py`) - details: [docs/dev/triggers.md](docs/dev/triggers.md)

The one scheduler for work that starts on its own (cron / every / at, webhook, GitHub, file watch); target task | agent_prompt | job.
**It runs inside the proxy** (bot-only deployments do not fire). Fires are `trigger_fires` rows (skipped rows say why); OK tokens
suppress notifications; failures auto-pause after K. HEARTBEAT.md entries compile to triggers (fire on schedule only while
`heartbeat.enabled`). Event payloads are wrapped in `<trigger-payload untrusted="true">`. Claude runs from triggers get
`--permission-mode <mode> --permission-prompts none`.

## Approvals (`services/approvals.py`, `proxy/api_approvals.py`, `bot/approval_handlers.py`) - details: [docs/dev/approvals.md](docs/dev/approvals.md)

`approvals` rows (gate | tool | memory) shown in the web inbox and on Telegram (Approve / Edit & approve / Reject). `decide()` is an
atomic pending -> decided update, so web and Telegram cannot both win. Gate deadlines are resolved by a checker thread
(`decided_by = "timeout"`, reserved). Only `telegram.allowed_user_ids` may decide from Telegram (empty = nobody).

---

## Agent memory (`services/memory/`, `services/skills/agent_skills.py`) - details: [docs/dev/agent-memory.md](docs/dev/agent-memory.md)

`data/agents/<id>/internal/` is a git repo of its own; every change is a commit (staging write-back, UI edits, reflection, reverts),
merged as a per-run branch when others wrote meanwhile. `memory/MEMORY.md` is the index (only it is staged) plus typed topic files.
Pinned constraints = the `## Pinned constraints` section of AGENT.md. Reflection proposes memory edits as a `memory` approval.

## Task engines (`services/engine/`, `services/task/handlers/`) - details: [docs/dev/task-engines.md](docs/dev/task-engines.md)

Claude Code / Codex / Antigravity (`claude_code` / `codex` / `antigravity` -> task types via `services/task/engine_map.py`), all with
the same handler signature. Every CLI run, TeleDesign included, goes through `services.engine.run_engine(EngineRequest)`: no shell
(`shutil.which` + direct spawn), Job-bound on Windows before its first instruction, **prompt on stdin** (Windows argv limits), stderr
drained on a thread, normalised events, raw logs unchanged in `data/task_logs/`. Engine specifics live only in
`services/engine/adapters/*`. Resume ids are scoped per (workspace, agent, engine[, local]). Local runs are told the server's per-conversation window (`conversation_window`) so they compact in time. Permission modes and effort are mapped
per engine (table in the doc). Claude's cost on a resumed conversation is cumulative; the runner makes it per-run. `data/telecode.db`
(`core.MIGRATIONS` append-only) holds tasks, events, runs, steps, session lineage, approvals, triggers and telemetry; nothing is
exported off-box. Read the doc before changing an adapter or adding an engine (checklist there).

---

## llama.cpp supervisor (`llamacpp/`) - details: [docs/dev/llamacpp.md](docs/dev/llamacpp.md)

**Before proposing or building any llama.cpp feature, knob or experiment**, search
[docs/llama-feature-catalog.md](docs/llama-feature-catalog.md) (every feature by group, its flag, status in the profile, measured result,
and the "tried and rejected" list): extend what exists, never rebuild it, and never retry a rejected idea without saying what is
different this time. Tuning a new model (or re-tuning one): follow [docs/llama-tuning-guide.md](docs/llama-tuning-guide.md)
(limits, step anatomy, profilers, method, procedure, pitfalls). When a feature is added, measured, changed or removed, update its catalogue row in the same commit.

`LlamaSupervisor` owns the one llama-server (rule 4): callers use `async with sup.use_model(name)` / `ensure_model`; a switch drains
in-flight requests and confirms the unload before the next load. `argv.py` is table-driven (`_GLOBAL_FLAG_SPECS` /
`_MODEL_FLAG_SPECS`); server-wide flags must not appear in `_MODEL_DEFAULTS`, but any of them may be set per model and is lifted over
the global value. The Version Manager audits every emitted flag against the binary's `--help` and restores `.bak-<ts>` builds.
**Patched build:** read [docs/llama-patch-series.md](docs/llama-patch-series.md) before touching a patch or a Qwen4 profile setting,
and [tools/README.md](tools/README.md) before writing a script (`vram_plan.py` before ANY test that loads a model). Its two rule
blocks are binding: **writing a group patch** (seven independent groups, code in the group's own files behind thin hooks, insert
never edit shared lines, cross-group code behind a macro, `patch_series.py independent` + each group building alone) and
**measuring a tweak** (a win = any of prefill, ms per step, VRAM, RAM, GPU energy / load, CPU per token, slot spread better with
none worse; step-time method at 5 x 150k; same session and power mode; no waiting for a quiet CPU (real agent runs share the machine), the load is logged per run and A/B runs go back to back; drafting tweaks with `SAMPLING=agent`, each
candidate next to a `base` run).
**GPU safety on this 12 GB laptop:** dedicated GPU memory near 11.7 GB hard-crashes the machine; stay at or below 11,650 MiB in total
(including the desktop and the Android emulator), one server at a time; `llamacpp.vram_ceiling_mib` kills llama-server above a level;
the 27B with MTP needs a ceiling below 10.8 GB in tests. **One conversation cache per model:** the prompt cache (`cache_ram`) or
LMCache (works with MTP / a draft model since 2026-12-08); `cache_idle_slots` off when several slots share one large KV cache.
GPU interrupts (NVIDIA and Intel iGPU) are pinned to E-cores 2-3 at OS level (2026-12-17, `docs/laptop-power-tuning.md`), off llama's P-cores; re-check after driver updates.
Reasoning is two layers (body `thinking_budget_tokens` vs per-model template effort map); `context_overflow` is done by the proxy.

---

## Proxy pipeline (`proxy/`) - details: [docs/dev/proxy-pipeline.md](docs/dev/proxy-pipeline.md)

Multi-protocol aiohttp proxy on port 1235 in front of llama.cpp: Anthropic `/v1/messages`, OpenAI `/v1/chat/completions` and Gemini
`/v1beta/models/*` run one pipeline (internal shape = OpenAI, rule 8): profile match -> model mapping (`claude-*` goes to the loaded
model) -> translation -> client-context stripping (billing header / `gitStatus` always, `# Environment` cut to the working directory and shell and moved, with the memory folder, to the end of its message; agent roster, skills, MCP
instructions, Claude Code's own deferred-tool list and CLAUDE.md / rules / memory counts per profile) -> managed-tool injection ->
tool search (core + deferred + `ToolSearch`; with the patched build's `defer_loading` every tool is declared and the prompt never
shifts) -> system prompt / date at the tail -> intercept loop -> adapters. `/v1/responses` is a passthrough for Codex. Every
caller-supplied URL goes through `proxy/media_fetch.py` (the SSRF boundary). The prefix cache is the main design constraint: anything
that changes early in the prompt costs a full re-prefill. Debug dumps (`data/logs/requests/`) are cleared on every startup.

---

## TeleDesign (`services/design/`, `proxy/api_design*.py`, `/design`) - details: [docs/dev/teledesign-internals.md](docs/dev/teledesign-internals.md)

Claude Design + pen.dev on one canvas, driven by the CLIs; architecture in [docs/teledesign.md](docs/teledesign.md), interface in
[docs/teledesign-contract.md](docs/teledesign-contract.md). Turns are direct task sessions (`DESIGN_TURN`, one session per chat),
not Team Mode. Two origins: the API on `proxy.port`, generated pages on `design.preview_port`; mutating routes reject a foreign
`Origin` and preflights pass only `proxy.cors_origins` (never add `*`). The canvas editor is a patched open-pencil build
(`python tools/build_open_pencil.py`, patches in `patches/open-pencil/`): never hand-edit the vendored output. Prompts are original
(never paste Claude Design's or pen.dev's text); every `{{placeholder}}` must be supplied or the turn fails with `PromptError`.
Generated JSX: no object-rest destructuring across `text/babel` files.

## Live Telegram messages (`bot/live.py`)

- **`LiveMessage`:** one text message per "turn", updated by `append()`. First chunk edits immediately; subsequent coalesce on ~1s debounce. Overflow loops into fresh messages — no head-truncation. `_safe_split` uses cumulative escape-count prefix sums + binary search. Overlap trimmed via Z-algorithm.
- **`finalize()` retry:** if last `_do_edit` didn't land, schedules one more 2s later.
- **`TypingPinger`:** `sendChatAction("typing")` every 4s until first reply / topic-gone / `finalize()` / 60s cap.
- **Per-chat flood:** `flood_active(chat_id)` / `set_flood_backoff(chat_id, retry_after)`.
- **`FrameSender`:** new photo per frame. Inline buttons (`cap_pause:`/`cap_resume:`/`stop:`). `controls_kb_factory` + `track_controls` injected at construction (no back-import).
- **Latest-message-only controls:** `_track_controls` keeps a per-thread pointer to the most recent inline-keyboard message; previous has its keyboard stripped via `edit_message_reply_markup(reply_markup=None)` first.

---

## Logging (`main.py`)

`data/logs/telecode.log`. Startup **rotates to `telecode.log.prev`** so a crash + restart preserves the prior traceback. `_install_crash_handlers` + `_install_asyncio_exception_handler` catch uncaught exceptions (incl. unawaited tasks) — essential under `pythonw`. `run_polling` wrapped; fatal error logs `CRITICAL Bot crashed: …`.

**When debugging a crash, check `telecode.log.prev` first.**

---

## Adding things

**CLI backend** — add a `tools.<key>` entry: `{name, icon, startup_cmd, flags, env, session, streaming:{idle_sec, max_wait_sec}}`. The registry auto-creates a `GenericCLIBackend` for any key that isn't `screen`/`video`. Test: `/settings reload` then `/new <key> test`.

**Telegram command** — `async def cmd_xxx(update, ctx)` in `bot/handlers.py` → `app.add_handler(CommandHandler("xxx", cmd_xxx))` in `main.py` → add to `BOT_COMMANDS` and `cmd_help()`.

## MCP server (`mcp_server/`)

FastMCP streamable HTTP, port 1236. Drop-in `tools/`/`resources/`/`prompts/` auto-discovered via `pkgutil.iter_modules`. Built-ins: `speak`, `transcribe`, `web_search` (Brave). Audio goes to the Tool servers page's STT / TTS endpoints (`voice.{stt,tts}.base_url`, VoxType `:6600` by default) and honours their Enabled switches. Local models routed through the proxy inject these via `managed_tools.py` — no MCP needed.

Turning `mcp_server.enabled` on in the tray (Tool servers → MCP Server → Enabled — the only switch; TeleDesign and the tray menu only show status) starts / stops the server live (`qt_sections._mcp_live_start`, hooked at tray startup in `tray/app.py` → idempotent `start_mcp_background` / `stop_mcp_server`). That works because `mcp_server.app.serve()` is our own uvicorn runner (FastMCP's keeps no handle): `request_stop()` sets `should_exit`, and each start clears FastMCP's cached `_session_manager`, which can only `run()` once. Host/port changes still need a restart.

`design.local_tools` (default true; TeleDesign → "Offer design tools to local models") off **unregisters** the `design_*` managed tools (`managed_tools.set_design_local`, parked in `_HIDDEN_DESIGN`, applied at import too), so they leave every local-model request and the Managed Tools list the way DocGraph's tools do when its host is down. TeleDesign's own turns are unaffected — they reach the tools over MCP (`mcp_tools`, a separate key) — but only while `mcp_server.enabled`: with the server off, `engine_opts.mcp_config()` gives design turns an empty MCP config, i.e. no design tools at all. Back on resets any per-tool `managed_tools.design_*` "off" overrides.

`claude mcp add telecode --transport streamable-http --url http://127.0.0.1:1236/mcp`

---

## Common problems

- **Bot offline / silent / stops** — check `telegram.auto_start`, token, group id, bot admin, Topics on. Look in `telecode.log.prev`. Set `telegram.auto_restart: true`.
- **Trigger not firing** — `proxy.enabled` (the scheduler lives in the proxy; log line `trigger scheduler started`); HEARTBEAT.md triggers also need `heartbeat.enabled`. Look at the trigger's history: `skipped` rows say why (previous fire running, outside active hours, nothing to do, missed while down, limits). A paused trigger shows its `paused_reason` (auto-pause / goal met). **Webhook 401** — wrong / rotated token, or the webhook event is off. **Run stuck "awaiting input"** — a gate: approve it in the inbox (top right) or on Telegram.
- **"No session for thread"** — `/new` again. **CLI exits at once** — API key / `startup_cmd` / binary on PATH. **Stuck on prompt** — `/key enter` or `/key y`. **Garbled stream** — TUI limitation; tune diff. **Settings ignored** — `/settings reload` or restart.
- **Screen capture blank** — window on another virtual desktop. **Video encoding** — ffmpeg on PATH. **Computer control wrong spot** — DPI: `_get_window_rect` must be logical coords. **Computer control LLM error** — `base_url` should be proxy (`:1235/v1`).
- **llama-server won't start** — `data/logs/llama.log`; verify `binary` and `models.<default>.path`. **Model swap hangs** — bump `llamacpp.ready_timeout_sec`. **`<think>` leaks** — per-model `inference_defaults.reasoning.start/end` must match.
- **Tests that drive the live telecode** — `tests/team/test_e2e_http.py` posts `is_local: true` runs to `:1235`, which makes the running telecode load llama; it only runs with `TELECODE_E2E_HTTP=1`.
- **ToolSearch not triggered** — with `proxy.debug`, inspect `data/logs/requests/req_*.json` (`intercepts: []` means the proxy never intercepted; the round was decided as passthrough). The dumps directory is **cleared on every startup**, so capture the repro before restarting. `proxy_full_*.json` no longer exists. **Tools missing after search** — try `re:` prefix; check `MAX_SEARCH_RESULTS`. **MCP speak/transcribe** — VoxType on `:6600` or repoint URLs.
- **TeleDesign turn fails instantly** — `PromptError: unknown placeholder` means a prompt gained a placeholder the builder doesn't fill. **Preview blank / console 404s** — preview site on `design.preview_port` not up (look for `design preview` in telecode.log). **Canvas blank** — `proxy/static/design/editor/` missing → rebuild with `python tools/build_open_pencil.py`. **Design turn can't see a tool / MCP server / CLAUDE.md** — the `design.claude.*` cost defaults hide them on purpose; relax the one you need.
- **DocGraph host won't start** — `data/logs/docgraph_host.log`; verify `docgraph.binary`. **Kuzu lock error** — `IndexRunner` should route through `/api/admin/index` (check `docgraph_index.log` for "host route failed"). **Bridge tools missing** — host alive AND `/mcp` responding (uvicorn lifespan `on`).

---

## Running in background (Win)

`pythonw main.py` — no console. For auto-start: Windows Scheduled Task with `pythonw.exe`.

## Dependencies

**python-telegram-bot**, **aiohttp**, **aiofiles**, **pyte**, **pywinpty** (Win PTY), **mss**, **Pillow**, **pywin32** (Win Session 0), **pyautogui**, **mcp**. ffmpeg on PATH for video.
