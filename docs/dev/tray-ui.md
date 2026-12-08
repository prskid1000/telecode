# System tray UI (`tray/`)

Moved out of CLAUDE.md on 2026-12-08 to keep the per-turn context small; CLAUDE.md keeps a summary.
Keep this file current when the code changes.

Qt tray + settings window in a daemon thread inside the bot process. No separate process, webview, or PyInstaller.

- Sync actions on tray thread; async via `asyncio.run_coroutine_threadsafe(coro, bot_loop)`.
- **Nothing blocking on the Qt thread — ever.** No subprocess / git / `--help` or `--version` probe / nvidia-smi /
  GGUF header read / HTTP or socket / large file read / `time.sleep` / `.result()` wait in a page builder, a
  card's refresh, a `settings_bus` slot, a button handler or a `_dependent` predicate. Use `tray/qt_bg.py`:
  `run_in_bg(fn, on_done, key=…, owner=widget)` runs `fn` on a long-lived worker pool and calls `on_done(result,
  error)` on the Qt thread (keyed jobs coalesce: a request while one runs is run once more after it; pollers
  check `is_running(key)` instead), `submit(fn)` is fire-and-forget, `BgValue(fn, ttl, key=…)` is a cached
  probe whose `.get()` never blocks. Show a placeholder ("checking…") until the result lands, never touch
  widgets from `fn`, never start a `threading.Thread` from the Qt thread (`Thread.start()` waits for the GIL —
  measured 150-1800 ms behind a busy worker; the pool exists so that never happens). Big widget trees are
  generators: a page builder `yield`s the page first, then between cards, and `qt_sections.build()` fills it
  in 25 ms slices (`qt_bg.drive`); the per-model form and the Proxy → Behavior rows are driven the same way.
  `read_settings()` is cached on the file's (mtime, size). `patch_settings` / `remove_path` are **write-behind**:
  `config.raw()` and `read_settings()` see the edit at once and `settings_bus` fires, the file (temp + fsync +
  replace, retried while Windows holds it open) is written by a tray worker, coalesced to the newest state
  (`qt_helpers.flush_settings()` waits for it; the Raw editor saves through `replace_settings`). Writes are
  serialised, so a worker may write too. Only the page on screen is refreshed by the 1 s tick. Slow probes
  outside tray/ follow suit: `docgraph.process._fetch_models_status_sync` and `docgraph.config.resolve_binary`
  answer from caches refreshed off-thread, `gguf_info.expert_count_quick` decides MoE vs dense without
  parsing the tokenizer arrays, `patcher._sha256` caches per (path, size, mtime).
- **Stall watchdog** (`tray/qt_stall.py`, installed with the window): a 100 ms heartbeat on the Qt thread plus a
  monitor thread; a beat late by > 250 ms logs `UI stall: the Qt thread was blocked for N ms` to telecode.log
  with the Qt thread's stack (sampled during the stall) and the top frames of every other thread (a GIL
  holder shows up there), one line per distinct stack per minute. A WARNING from it is a bug to fix.
- Quit → `app.bot_data["_request_stop"]()` → `_STOP_EVENT` → clean shutdown.
- Submenus refresh every 2s; toggles persist via `patch_settings` (atomic write + `config.reload()`). Managed/MCP toggles → `data/runtime-overrides.json`; last-active llama model → `data/llama-state.json`.
- **Pages** (`qt_window.SECTIONS`): llama.cpp · Models · Proxy · Tool servers · TeleDesign · DocGraph · Tools · Telegram · Diagnostics. Live status (llama / proxy / MCP / sessions / DocGraph / Telegram) is a pill strip under the title bar (`build_status_strip`, refreshed by the window's 1 s tick), not a page.
  - **llama.cpp**: master card (Enabled, model, Load at Startup = `llamacpp.auto_start` + per-model `preload` as one choice, idle unload) · **Builds** (Updater / Versions / Patched build as tabs of one card; a `QTabBar` over show/hide pages, because a `QTabWidget` is as tall as its tallest page) · Server (incl. `llamacpp.env`) · Spawn · **Caching** (Cache Prompt, then a per-model matrix: `qt_sampling_matrix.build_cache_matrix`, the same widget as Sampling Defaults with a `ServerMatrixSpec` — rows cache_ram, cache_idle_slots, ctx_checkpoints, checkpoint_min_step, swa_full, lmcache*, ctx_checkpoint_tool_call; Global = `llamacpp.<k>`, a model column overrides with `llamacpp.models.<m>.<k>`; it is the ONLY control for those keys; the LMCache disk folder stays global) · Reasoning Effort Map · **Advanced** expander (scheduling, the three timeouts, server defaults such as numa/seed/keep/n_predict/repack/op_offload/warmup/context_shift/kv_offload/sleep/slot_save_path/perf/prefill_assistant, Structured Output).
  - **llama.cpp** carries the **Sampling Defaults** matrix (`qt_sampling_matrix.py`: rows temperature … drop_prior_thinking, columns Global = `llamacpp.inference.<k>` (absent = `_INFERENCE_DEFAULTS`) + one per model = `models.<m>.inference_defaults.<k>`; present = override, absent = inherit — exactly `llamacpp.config.inference_for`, incl. the legacy model-level `context_overflow` / `drop_prior_thinking`); the Models page is per model only. **Models**, per model: **MoE Offload** dropdown (none / first N layers / all on CPU / hybrid; writes only `moe_hybrid` / `cpu_moe` / `n_cpu_moe`; the hybrid card shows for hybrid, the expert-cache card for the two CPU modes; all MoE rows/cards are hidden on a dense model, `_is_moe_model`), **Headroom** row (`fit_target` free MiB or `vram_budget_mib` total; switching clears the other because the budget only applies while `fit_target` is 0), Fit Context tri-state (unset = server default on), draft/spec knobs grouped by spec type and hidden when the type is not selected (`_shown_when`), one **Reasoning** card (server `--reasoning*` flags, thinking switch, effort → template map, server vs proxy chat-template kwargs, `<think>` parser in an expander), and an **Advanced** expander (RoPE/YaRN, LoRA, Control Vectors, Grammar, Placement, Environment, Extra CLI Args). Expanders open collapsed every time.
  - **Tool servers**: MCP server card (enabled / host / port / CORS + module switches, read at startup) → Managed Tools (live, proxy only) → STT / TTS endpoints, in the order a tool passes them.
  - **Tools**: CLI entries + the `computer` entry (its `api.*`, `max_history`, `system_prompt` are edited there).
  - **Telegram**: Bot Control, Telegram Bot, Paths (`store_path`), Streaming, Capture. **Proxy** also carries the Triggers card (the scheduler runs in the proxy).
  - **Diagnostics**: tabs Sessions · Requests · Logs (incl. `paths.logs_dir`) · Raw settings · Speed test; only the visible tab refreshes.
- No tray control on purpose: `llamacpp.api_prefix` (telecode's own URLs carry no prefix), `streaming.interval_sec` (edit pacing is `bot/live.py` `_EDIT_DEBOUNCE`), `tools.computer.capture_interval` (unread), `rope_scale` (`rope_freq_scale` is the same lever), `cont_batching`, per-model `jinja` (argv rows kept). Building a page must never write settings.json (`_json_row` skips a commit of the unchanged value its highlighter triggers).
- Proxy → Behavior (`qt_proxy_matrix.py`) is ONE matrix: rows = request-transform settings, columns = Global (`proxy.<key>`) + one per client profile in match order, key column + header frozen. A profile cell inherits while its key is absent (faded, "inherited"; `core_tools`: also while empty, as `server.py` reads it) and overrides once set (accent bar, ↺ removes the key). Profiles are added / edited / reordered / removed from the column headers; there is no separate Client Profiles card. `inject_managed` / `core_tools` cells open a dialog (managed list from live `managed_tools._REGISTRY`).
- **One editable control per setting.** Other places show at most a read-only mirror (`_readonly_row(path, label, where)`: value + "Change it under …"). STT / TTS endpoints are ONE key each, `voice.{stt,tts}.base_url` on Tool servers, used by Telegram voice AND the transcribe / speak tools (`config.audio_endpoint` / `audio_enabled`; one page with MCP / Managed Tools, so no mirrors; there is no `mcp_server.{stt,tts}_url` any more); `tools.computer.*` on Tools → computer; `mcp_server.enabled` on Tool servers → MCP Server (TeleDesign shows status). The tray menu has no setting toggles — it shows status only (e.g. MCP header, Proxy "Debug logging: on/off").
- Tool exposure layers (help text on Tool servers): `mcp_tools.<module>` (MCP Server card, read at import → restart; removes the module from MCP **and** the proxy) → registry extras (DocGraph host, `design.local_tools`) → `inject_managed` (profile > global > whole registry) → `managed_tools.<name>` (Managed Tools card, live, proxy only). All must allow a tool.

**Dependency-aware widgets (qt_sections.py).** `_dependent(row, [parent_paths], predicate)` greys a row when predicate is False (`_shown_when` hides instead, for groups that do not apply at all); listens on `settings_bus()` (Qt `QObject` that `patch_settings`/`remove_path` emit on). Used for ngram knobs (per spec_type), draft-side controls, YaRN factors (`rope_scaling != "yarn"`), etc. `_mutex_bools(path_a, path_b)` + `_mutex_spec_default_vs_type()` wire mutual exclusion over the bus; registered idempotently via `_MUTEX_REGISTERED`.
