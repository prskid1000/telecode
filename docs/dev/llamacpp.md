# llama.cpp supervisor (`llamacpp/`)

Moved out of CLAUDE.md on 2026-12-08 to keep the per-turn context small; CLAUDE.md keeps a summary.
Keep this file current when the code changes.

Tracks llama-server **b10733** — `--no-ui` (not `--no-webui`), `draft-mtp` in `--spec-type`,
`--spec-default`, `--load-mode`, etc. `--mlock` / `--no-mmap` / `--direct-io` are **deprecated upstream**
and never emitted (no settings keys for them): `llamacpp.load_mode` → `--load-mode`, whose accepted values are a
closed set verified by probing the binary — `auto | none | mmap | mlock | mmap+mlock | dio`. Wider
combinations (`mlock+dio`, `mmap+mlock+dio`) are rejected by the parser, so it is a choice, not a bitmask. `LlamaSupervisor.start_default()` runs in `_post_init` BEFORE the proxy; stdout+stderr → `data/logs/llama.log`. Shutdown (SIGTERM, 4s wait, kill) runs AFTER the proxy.

- **argv builder** (`argv.py`): table-driven `settings_key → --cli-flag` with per-row `kind` (`flag`/`onoff`/`bool_pair`/`value`/`value_nz`/`path`). `value_nz` skips zero (0 = "use default"); `value` emits literal 0 (0 = "disable"). Two tables: `_GLOBAL_FLAG_SPECS` (`llamacpp.*`), `_MODEL_FLAG_SPECS` (`llamacpp.models.<m>.*`). `spec_type` is comma-separated (v9243+); `ngram-mod` has its own `(n-min, n-max, n-match)` flags distinct from `(size-n, size-m, min-hits)` shared by other ngram strategies.
- **Model swap:** `use_model(name)` / `ensure_model(name)` resolve via `llamacpp.models` → `proxy.model_mapping` → `default_model`. Different = wait until the loaded model's leases end, then stop, confirm the unload, respawn, `/health` poll. While a switch waits, new requests for the loaded model still start until the oldest waiter has waited `llamacpp.switch_max_wait_sec` (default 120) or the loaded model has drained; waiters for one target share one switch; targets go in first-asked order. A switch runs as its own task (a disconnecting waiter cannot abort it); a failed load is raised to every waiter of that target (`ModelLoadError`).
- **Unload confirmed before load:** `_stop_locked` kills the tree, then polls (`llamacpp.unload_confirm_timeout_sec`, default 30) until the process exited, its pid left `nvidia-smi --query-compute-apps` and the used VRAM dropped; logs `===== llama-server unloaded (VRAM freed: N MiB, RAM freed: X GiB, process used Y GiB) =====` (`llamacpp/ram.py`: working set before the kill vs available RAM after; a warning when less than half came back). Not confirmed → `_held_proc` set and every spawn attempt refuses (`ModelLoadError`) until it is released.
- **VRAM readings** (`llamacpp/vram.py`) go through NVML via ctypes (sub-ms; nvidia-smi took 0.4-2 s per call and a start made a dozen), values identical to nvidia-smi (memory info v2, rounded); nvidia-smi is the fallback. The preflight memory plan is cached per command line + named files (size, mtime) + GGML_/LLAMA_/CUDA_ env in `data/preflight-plans.json`; `auto_cache._free_mib` polls 0.25 s until stable instead of sleeping 2 s.
- **Ready probe:** `/health` `"ok"` = ready; 503/`"loading model"` = warming; connection error = down. Deadline `llamacpp.ready_timeout_sec` (default 120). 1s re-poll after `"ok"` catches orphans.
- **Version Manager** (`updater.py` + `flag_audit.py`, tray llama.cpp page → Builds → Versions tab). Units are real binaries: the active `llama-server` plus every `.bak-<ts>/` the updater left behind (each a runnable previous build, tagged with `.telecode-version`). `flag_audit.probe(binary)` parses `--help` into `{flag → {aliases, takes_value, allowed, removed, deprecated}}`. **Audit** = `audit_config(binary)` cross-checks every flag `build_argv` emits across all models against that build (unknown/removed flags + out-of-range enum values). **Compare** = `compare()` diffs the active build's flag surface vs a selected one (added/removed/changed). Both run **automatically** on a worker thread: on selecting a dropdown entry (audit; + compare for a backup), on page show, and 1.5 s after any `llamacpp.*` settings write (re-audit); probed specs are cached per binary (path + size + mtime), and automatic checks do not log — the "Re-run checks" button re-probes and logs. **Restore** / **Delete** sit beside the dropdown (backup selected only; Delete confirms); Restore = `updater.restore_backup(ts)` reverse-overlays a backup into the install dir (supervisor stopped first; displaced files become a fresh reversible backup). **After every install** (`updater.download_and_install`, `patcher.install`) `flag_audit.audit_after_install()` audits the new active binary, logs it, and returns `audit: {ok, problems, summary}` in the result; the Updater / Patched Build cards show it and, on problems, point to Restore (never auto-restored). Probes run the real binary, falling back to a spec cached under `data/cli-audit/specs/b<ver>.json` when an old backup can't relaunch — the updater calls `flag_audit.record_version_spec()` before+after each install to populate that cache. Reports append to `data/logs/cli_audit.log` (in the Logs viewer allowlist). This is the guard that catches flag churn like the v9243 `--checkpoint-every-n-tokens` → `--checkpoint-min-step` rename before it breaks spawn.

- **Patched Build** (`patcher.py`, tray llama.cpp page → Builds → Patched build tab). Clones llama.cpp, hard-resets to an
  upstream tag (empty = whatever the release updater considers current, so a patched build matches the
  release it replaces), applies `patches/llama.cpp/*.patch`, builds, and overlays the artifacts onto the
  same install dir with the same `.bak-<ts>` snapshot — so **Version Manager → Restore undoes a custom
  build exactly like a bad release**. `git apply --check` failing is a *result*, not an error to force:
  it means the patch landed upstream or bit-rotted. Applied-ness is derived by reverse-applying each
  patch rather than tracked in a file that can go stale. **The standing trap is the converse: "Update
  Now" overlays a release zip onto the same directory and silently replaces a custom build**, which is
  why `status()` compares the built binary against the installed one (`build_is_installed`) instead of
  trusting a flag. Deliberately shaped as *verify a patch before proposing it upstream*, not *maintain a
  fork* — the last attempt at a permanent fork was abandoned, and the cost was never the patch, it was
  keeping it alive across upstream churn.
   **The series and its measurement history live in [docs/llama-patch-series.md](llama-patch-series.md)**: what each
   patch does, every rebase, every option tried (kept or removed, with numbers). Read it before touching a patch or a
   Qwen4 profile setting. In short:
   - **Base upstream master 571cefad8** (b13368 + 4, since 2026-12-16; series.json `tag`, `llamacpp.custom_build.tag` empty = that), seven **independent** patches (`patches/llama.cpp/series.json`; any
     subset applies, each builds alone): `0001` pruning (head subset, layer prune, MoE threshold), `0002` MoE hybrid (slots,
     lending, rebalance), `0003` Qwen4 attention memory (`--kv-host`, index memory, in-place indexer), `0004` CUDA graphs
     + kernels (incl. the fork kernels), `0005` server (LMCache, tool checkpoints, defer_loading, prompt defer, async decode),
     `0006` speculative (adaptive length, joint rows, ngram-suffix), `0007` fast load + CPU MUL_MAT_ID kernels
     (`arch/x86/quants-x4.inc` from `tools/gen_vec_dot_x4.py`: run it again after a rebase; bit-identity test
     `tests/test-vec-dot-x4.cpp`, `GGML_CPU_VEC_DOT_X4=0` = off). Applied with `git apply --3way` and the `telecode-union` merge
     driver (`llamacpp/patch_union.py`: insertions at one place keep both). Cross-patch code is guarded by macros the other patch
     defines (`LLAMA_KPOOL_RESERVE_WALK`, `GGML_SCHED_STABLE_LAYOUT`). Every option is off by default; a stock build behaves as before.
   - **Rules.** Whatever upstream merges leaves the series at the next rebase. Patches are regenerated per patch from per-patch
     commits with `--full-index` (rebase in a scratch worktree, `git apply --3way`) and `tools/patch_series.py independent` must pass (every subset applies).
     A kernel or option stays only if measured: time CPU kernels pinned to a P-core and with 8 threads; judge MoE options by
     hit rate (runs are not deterministic, CPU and GPU experts round differently, so output hashes prove nothing).
   - **Qwen4-35B profile** (`qwen4-35b-a3b`, file `D:\.models\qwen4-35B\Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-*`, n-gram table
     `shard` = ISTA's `Qwen4-35B-A3B-ngram-Q8_0.gguf` in place of part 2's IQ4_NL one): 1M unified context across
     `parallel` 8 warm KV slots (`kv_unified`) paired with `proxy.max_concurrent_upstream = 0` (auto-scales to all 8 slots
     with 2 fast-reserve / 6 heavy lanes in `_UpstreamGate`), ubatch 4096, slots auto ceiling 6,144 MiB (gate picks
     5,824–6,144 MiB), `cache_ram` 0 with tiered LMCache (`lmcache`, 6,144 MiB RAM + `lmcache_disk` 24,576 MiB spill/idle flush
     with `disk_ghost`, `lmcache_disk_min_tokens` 32768, `lmcache_disk_min_delta` 8192, `lmcache_disk_preload_pct` 50,
     `lmcache_disk_strip_checkpoints` true keeping 1 trailing ckpt on disk, `idle_flush_sec` 60) + `ctx_checkpoints` 3–4 (4 profile default; `qwen4-35b-a3b` tuned to `ctx_checkpoints` 3 + `lmcache_ram_mb` 4096 after `par10_190k_s5_v2` cut tail checkpoint evictions `10 -> 0`, `190k` disk spills `2 -> 0`, and peak server RAM `30,137 -> 29,300 MiB`)
     (`lmcache_checkpoints` 2, SplitZip `CKZ1` ~38.7 MiB / StateTier checkpoints, deduplicated RAM billing), `slot_tool_ttl_sec` 20,
     `poll = 0`, `prio = 1`, `cuda_sync_mode = "blocking"`, `async_decode = true`, `thermal_pace = true`, lend + kv_host, prompt seed 64, swap 4 / 48,
     prompt-all, DFlash2 (Inco Q8_0) + ngram-mod with `draft_n` 3 (since 2026-12-12; was MTP depth 2 + ngram-mod), `kv_index_unshared`, `kv_rows_per_token` 258, `cuda_pool_trim_mib` 32,
     `prompt_defer_steps` 8 (`prompt_defer_batch` 0 adaptive cap). Speeds only compare inside one session and at full GPU power.
     **The WDDM budget (11,176 MiB) is not a CUDA limit:** a no-model probe kept 11,543 MiB in VRAM at full speed; the safe
     whole-GPU limit is 11,650 MiB (kill at 11,700). 3 x 192k at 6,200 slots peaked 11,208 with the emulator's 439 MiB; 5 x 193k at 1M / 5,952 slots peaked 11,106 on an empty GPU, 32.4 GB server RAM.
   **Tools: see `tools/README.md` before writing a script, these exist:** `vram_plan.py` (llama-server's own memory plan, no weights loaded: use it before
   ANY test that loads a model), `vram_guard.py`, `moe_cache_bench.py` (one configuration, greedy output hash, peak VRAM, kill above `--vram-limit`),
   `bench_matrix.py` (a JSON list of configurations, hashes compared with an earlier run = regression check), `compare_runs.py` (texts / token probabilities
   against a reference), `patch_series.py regen|verify|upgrade-check TAG` (maintain `patches/llama.cpp`, config in `patches/llama.cpp/series.json`),
   `build_llama.ps1`, `sanitize_server.py`, `parallel_download.py`, the settings audits and the planner fuzzer.
   **Laptop power before benchmarks:** [docs/laptop-power-tuning.md](laptop-power-tuning.md) - Legion Custom mode with "GPU to CPU
   Dynamic Boost" > 0 held the GPU at ~95 W (decode in P4, memory 9001 MHz); check `nvidia-smi` power (130-141 W) before comparing speeds.
   **GPU safety on this 12 GB laptop:** dedicated GPU memory of about 11.7 GB (Task Manager GiB) hard-crashes the machine; stay at or below 11,650 MiB
   including the desktop and the Android emulator (~3.4 GB), one server at a time, plan first, speeds only compare inside one session.
   Rules for this series: the options travel as ONE `llama_moe_cache_params` pointer (`llama_context_params::moe_cache_params`); upstream's
   `build_moe_ffn` expert block stays byte for byte (the CPU miss form runs it twice in a loop); regenerate the patches from the working
   tree with the 0004 picks taken out, and prove the series applies in order to a clean `git archive HEAD`.
   In the tray the settings that exist only in the patched build live in cards with a **PATCHED BUILD** badge (`_card(..., patched=True)`);
   argv leaves a patched-only flag out when the binary's `--help` does not list it (`argv._drop_unsupported`). Safety on a 12 GB GPU:
   `llamacpp.vram_ceiling_mib` kills llama-server above a memory level (checked every 0.5 s from the spawn on), `vram_budget_mib` (with `fit`) sets
   `--fit-target` from the card's total memory. The 27B with MTP hard-crashed the machine 3 times near 11.9 GB: do not run it as a test
   without a ceiling below 10.8 GB.
   **Expert-slot auto size = the memory gate** (`llamacpp/auto_cache.py`, `moe_hybrid_auto` / `moe_cache_auto`; a configured size is a
   ceiling). Order of trust: (1) the per-PID NVML peak this exact setup reached before (`data/moe-auto-calib.json`: `pid_vram_mib()` excludes external app spikes and ignores ceiling-breach / unload samples;
   key is model, ctx, ubatch, slots and, with a draft / MTP context, its type, depth and ubatch, because
   that context costs ~1.3 GB here) held against the whole room = min(free, `vram_budget_mib` or the ceiling - other programs, WDDM budget
   + margin) - 256 MiB, so the planned peak stays at or below the WDDM budget; (2) no peak yet: llama-server's own dry-run plan of the
   command line (`preflight`, linear in the slots) + `preflight_overhead_mib` + 256 MiB for a draft context (it used 315-423 MiB more than
   planned) + the margin; (3) the GGUF estimate. The preflight refusal uses the measured peak too when it is above the plan. Delete an
   entry to measure again; the entry of a profile that changed draft settings is simply a new key.

- **A subdirectory of `patches/llama.cpp/` is a whole third-party fork, vendored.** Different kind of
  thing from a top-level patch: not awaiting upstream, and thousands of lines or nothing — some GGUFs
  simply cannot be read by stock llama.cpp. `patches()` returns top-level (ours) first, then each vendor
  dir; `patch_key()` keys by relative path because two vendors both numbering from 0001 would otherwise
  alias each other in `applied_patches()`. Framework, resolution rule and regeneration runbook:
  [docs/vendor-patches.md](vendor-patches.md).

- **`tools/vendor_drift.py` is how vendored ports stay current** — `status` (does the series still apply to
  its own tag? to newest upstream? has the vendor moved or rebased?), `conflicts <vendor> --onto <tag>`
  (3-way applies and prints **only** the hunks git could not resolve, formatted for a model to rewrite),
  `collisions` (two vendors claiming the same ggml type or arch string compile fine and then
  **silently misread weights** — each vendor declares `claims` in `VENDOR.json` and this is the only
  check that catches it). **Resolution rule: upstream-latest PLUS the vendor's feature, never one side
  wholesale — and check first whether upstream has since implemented the feature itself.**

**Keep one conversation cache on.** Since 2026-12-08 that is LMCache (`lmcache`, with `cache_ram` 0); without LMCache, keep `cache_ram` non-zero. `--cache-ram N` is the host-RAM prompt cache in MiB (upstream default
8192; **0 disables it**), and `--cache-idle-slots` saves an idle slot's KV there when a new task claims
the slot instead of destroying it. With both off, a single short request evicts a long conversation and
forces a full re-prefill — measured 2026-09-03: a 2,206-token session-title call took the one slot
(`parallel: 1`) from a 67,883-token conversation, costing 50 s to rebuild. Costs host RAM, not VRAM.
**One conversation cache per model.** LMCache (patch 0003) and the prompt cache hold the same conversations. Since
2026-12-08 LMCache also works with a draft context (MTP / draft-* / a draft model): an entry and its checkpoints carry the
draft context's state and the speculative state (MTP's pending row), disk format `LMC3` (`LMC2` files still load for servers
without a draft). **`cache_idle_slots` saves EVERY idle slot after ANY new task and, with `kv_unified`, clears it from the
KV cache**: with several slots sharing one large cache keep it off (5 x 193k lost four conversations to a 2 GB prompt cache,
each re-read for 3.5 min, 2026-12-08).

**Settings layout (no duplicates):**
- `llamacpp.*` — server-wide CLI flags (threads, batch, load_mode, kv_*, spec_type, cache_ram, endpoints,
  server-mode, timeout, api_prefix, video_*).
- `llamacpp.models.<m>.*` — per-model flags re-taking effect on respawn (ctx_size, n_gpu_layers, n_cpu_moe, mmproj, rope_*, yarn_*, draft_*, lora, grammar, reasoning_*, override_*, device, chat_template,
  `parallel` / `kv_unified` / `kv_unified_per_slot` — per model because every slot's KV and recurrent state decide whether a
  model fits; a leftover top-level value is moved into each model once by `config._migrate_slot_keys`).
- `llamacpp.models.<m>.inference_defaults.*` — proxy-applied request-body fields (temperature, top_p, max_tokens, stop, context_overflow, drop_prior_thinking, reasoning.*, chat_template_kwargs).
- `llamacpp.inference.*` — proxy-applied global fallbacks. Hierarchy: request body > per-model > top-level (`structured_output.*`, `reasoning_effort_map.*`).

**Reasoning is two layers, deliberately split.** `reasoning_effort_map` → `thinking_budget_tokens`, a llama.cpp *body* param (model-agnostic, so global; gated behind `thinking_budget.enabled`, **off by default**, and honoured only on builds ≥ b9982 with no `--reasoning-budget` on the CLI). Per-model `inference_defaults.reasoning_effort.{template_key,map}` → the *template* string, whose vocabulary each model defines itself — Qwen 3.8 accepts only `xhigh|medium|low` (aliasing `high`→`xhigh`) and `raise_exception`s otherwise, GPT-OSS wants `low|medium|high`. Map keys are Claude Code’s effort levels; values are the model’s. An unmapped or empty value emits nothing. Values are not validated — they are per-model and visible in the tray, so a bad one is a visible config error rather than something to guard here.

**`context_overflow` is implemented in the proxy, not llama.cpp.** llama.cpp has no prompt-truncation flag at all — `--context-shift` covers generation running past the context (and is disabled for many models), while an oversized *prompt* is rejected at admission with `exceed_context_size_error`. `_apply_context_overflow` runs last in `_prepare_internal_body`, tokenizes via `/apply-template` + `/tokenize`, and drops whole messages (never the leading system block, never the last two, tool_calls→tool groups move together). `truncate_middle` is the cache-friendly policy: the head stays byte-identical so the prefix cache survives.

**Thinking on/off is per-model and KEY-GATED** (`inference_defaults.thinking.{template_key,enabled}`). The key gates it, not the toggle: empty/absent `template_key` emits nothing and the template decides — so "leave it alone" needs no third state. With a key set, the toggle picks the value (on→`true`, off→`false`), which is why it both enables and disables. Per-model because the switch differs: Qwen 3.x/3.8 read `enable_thinking` (false makes the template prefill an empty `<think></think>`, so nothing is generated); models whose lever is an effort string use `reasoning_effort` instead. Distinct from `reasoning.enabled`, which only controls whether the proxy *parses* `<think>` — the model still generates it and still pays the context.

**Lookup-table models: `llamacpp.models.<m>.table_memory` = `disk | ram | locked`** (empty = the manual keys stand). A model whose
GGUF holds `per_layer_token_embd` larger than 4 GiB (Qwen4's n-gram table, DeepSeek V4.1's Engram, ...; `gguf_info.lookup_table`
mirrors llama.cpp's own `TENSOR_READ_LAZY` + 4 GiB rule and looks through every split file) gets one choice instead of
`load_mode` + `lazy_mode` + `override_tensor` (`argv._apply_table_memory`; tray: Model Load → N-gram Table, shown only for such
models). None of the three mmaps the weights: measured on Qwen4-35B-A3B (2026-12-04), mmap read prompts 3.3x slower (690 vs
2,250 tok/s) whatever the table did. `disk` = `--load-mode none --lazy-mode on` (llama.cpp maps a row-read table by itself):
full speed, 18.8 GB server RAM, 10.6 s load. `ram` = table loaded whole (29.8 GB, no faster). `locked` = mlock: same RAM, held
its speed while another program took memory, where the other two dipped.

Server-wide flags must NOT appear in `_MODEL_DEFAULTS`. Any server-wide key (`_GLOBAL_FLAG_SPECS` row without a
per-model row, `argv._GLOBAL_ONLY_KEYS`) may still be set per model as `llamacpp.models.<m>.<k>`: `build_argv` lifts it
over the global value for that model. Patched-build settings are per model unless they are truly server-wide (a
folder, a port); a setting gets one editable control in the tray (a per-model matrix when it has both levels).
