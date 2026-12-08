# DocGraph integration (`docgraph/`)

Moved out of CLAUDE.md on 2026-12-08 to keep the per-turn context small; CLAUDE.md keeps a summary.
Keep this file current when the code changes.

Telecode supervises **one** DocGraph subprocess (`docgraph host --root … --port 5500`) covering every configured root. Host exposes web UI + JSON API + MCP HTTP on one port; bridge registers each tool once as `docgraph_<tool>` (closed-enum `root` arg scopes per call).

- **Supervisor:** `HostSupervisor` — spawn includes every applicable flag (`--gpu`, `--embed-model`, `--rerank-*`, `--llm-*`, `--embed-idle-unload-sec`, `--rerank-idle-unload-sec`, and the daemon flags below). No VRAM-reaper / host-restart-on-idle loop — that was removed (it fired mid-index and corrupted the cache). VRAM is reclaimed by docgraph itself: in-process idle-unload, or the daemon's idle-exit.
- **Embedding daemon (`embeddings.daemon.*`).** With `enabled: true`, the host gets `--embed-daemon --daemon-port N [--daemon-idle-exit-sec X]` and routes embed+rerank to a shared `docgraph daemon` (one warm model + one CUDA context, queued). The host spawns it **lazily** on first use and it runs **detached** (not bound to our Job), so `_stop_locked` sweeps the daemon port on host stop. `idle_exit_sec>0` lets the daemon self-exit to free the context; the host respawns it on next demand.
- **Index:** `IndexRunner`. Host alive → POST `/api/admin/index?root=<slug>&full=<bool>` (preferred — Kuzu writer lock is exclusive); host down → spawn `docgraph index <path>` with CLI flags.
- **Stdio MCP for editors:** not telecode-managed. Editors launch `docgraph mcp <path> --transport stdio`, which proxies through the host.
- **CLI-flag-only config.** Long-form prompts materialized to `data/runtime/docgraph_llm_prompt_*.txt`, passed via `--llm-prompt-*-file`. Only env on spawn: `PYTHONIOENCODING=utf-8` + `PYTHONUTF8=1`.
- **Binary detection:** `docgraph.binary` empty → `shutil.which("docgraph")` → `<settings_dir>/.venv/Scripts/docgraph.exe`, `~/.local/bin/docgraph.bat`, `~/.docgraph/.venv/Scripts/docgraph.exe`.
- **Settings (`settings.docgraph.*`):** `binary`, `host.{enabled, auto_start, host, port, gpu, debounce}`, `roots:[{path, watch, pinned}]`, `llm.*`, `embeddings.{model, gpu, torch_compile, idle_unload_sec, daemon:{enabled, port, idle_exit_sec}}`, `rerank.{default, model, gpu, torch_compile, idle_unload_sec}`, `index.{workers, embed_batch_size}`, `wiki.depth`. Adding/removing roots or flipping `watch` auto-restarts the host. Pinned roots render 📌 and are read-only end-to-end.
- **Per-root config** (not in settings): `<root>/.docgraph/repos.json` (extra sibling paths) and `links.json` (`[{url, depth, max_pages, ttl_hours, last_fetched, page_count}]`; `depth=0` = seed only, `max_pages=0` = unlimited).
- **MCP bridge.** On host start (after `/api/roots` reachable): `streamablehttp_client("http://h:port/mcp")` → `list_tools()` → register each in `proxy.managed_tools._REGISTRY` as `docgraph_<tool>`. Handler closure opens a transient session per call.
- **Auto-start.** `host.auto_start: true` → spawned in `_post_init` after the proxy. Independent of `host.enabled` (that's live-state). Teardown: bridge → host.
- **Win hybrid graphics (`_ensure_high_perf_gpu`).** Writes `HKCU\Software\Microsoft\DirectX\UserGpuPreferences\<docgraph.exe> = "GpuPreference=2;"` before spawn — otherwise `CREATE_NO_WINDOW` processes get iGPU from DXGI default and DML lands on Intel.

Logs: `data/logs/docgraph_host.log` + `data/logs/docgraph_index.log`.
