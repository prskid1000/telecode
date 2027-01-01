# llama.cpp patch series: what each patch does and what was measured

Moved out of CLAUDE.md on 2026-12-08 (it pushed CLAUDE.md past the 150k-character limit; the other long sections followed to docs/dev/ the same day). CLAUDE.md keeps a summary;
this file is the full record, newest material first within each dated entry. Append new results here.

**Base: upstream master 571cefad8** (b13368 + 4, rebased 2026-12-16; series.json `tag`). **The series is now seven independent patches** (earlier: a chain `0001`-`0011`, each
needing the one before). Each applies alone to the tag, and any subset applies (all 127 checked); the tray switches each one on or
off on its own, and every setting row of a patch hides while it is off. Apply = `git apply --3way` with the `telecode-union` merge
driver (`llamacpp/patch_union.py`, configured in the checkout's own `.git`): where two patches add lines at the same place (a params
field, a command line option, a hook in one function) both insertions are kept, the earlier patch first; where two patches would
change the same lines the apply fails. The patcher records what it applied (`.git/telecode-applied.json`) because a reverse check
cannot see a patch whose lines were merged next to another's. Code that needs another patch is guarded by a macro that patch
defines: `LLAMA_KPOOL_RESERVE_WALK` (`0003`, read by `0002`'s lend sizing), `GGML_SCHED_STABLE_LAYOUT` (`0004`, read by `0002`).
Each patch keeps its own copy of what it shares (the server's generated-batch size: `hy_n_gen` in `0002`, `defer_n_gen` in
`0005`; `0006`'s `n_gen_batch` went with `--spec-adaptive` on 2026-12-16). Every group builds alone (CPU build) and all seven together (CUDA).

### Writing a group patch (rules, owner 2026-12-11)

1. **One group = one patch file = one feature area**, applying alone to the clean tag. No `Requires:`; a group never needs another.
2. **Code in files of its own.** The group's logic lives in new files (`src/llama-pruning.*`, `src/llama-moe-hybrid*.cpp`,
   `ggml-cuda/fattn-kv-host.*`, `tools/server/server-lmcache.*`, `common/spec-*.cpp`); upstream files get thin hooks only (an include,
   a params field, a CLI option, a one-line call). A member of an upstream class may be defined in the group's file
   (`llama-moe-hybrid-ctx.cpp` defines `llama_context::moe_hybrid_*`). New `.cpp` files go into the CMake list; `ggml-cuda/*.cu` is globbed.
3. **Two groups touching one spot:** insert, never edit the same lines. Insertions at one place are union-merged (earlier patch
   first), so each group uses its own names and no line identical to another group's insertion (`hy_n_gen` /
   `defer_n_gen`, not one shared counter).
4. **Code that needs another group** is guarded by a macro that group defines in a header (`#ifdef LLAMA_KPOOL_RESERVE_WALK`,
   `#ifdef GGML_SCHED_STABLE_LAYOUT`), so it compiles away when that group is off.
5. **Every knob reaches the tray:** a CLI flag in `llamacpp/argv.py` or an env variable in `llamacpp/config.py`
   `PATCHED_ENV_KNOBS`; `patcher.setting_patch_map()` finds the owning patch from the patch text, so the row shows only while its
   patch is enabled (and by dense / MoE). Off by default unless measured.
6. **Done means:** `python tools/patch_series.py independent` (all subsets apply), each group builds alone (CPU and CUDA), all seven
   build together, `test-backend-ops` for every op the group touches passes, then the patch files are regenerated with
   `git diff --full-index --binary <tag> <group-branch>` under the existing header.

### Measuring a tweak (rules, owner 2026-12-11)

- **A win is any aspect better with none worse:** prefill t/s, generation ms per step, peak VRAM, server RAM, GPU energy (Wh) and
  load, CPU seconds per generated token, the spread between the slowest and fastest slot, and output that matches the baseline.
  Lower memory or load at equal speed is a win (freed VRAM can hold more hybrid experts). **Trade-off limit:** generation t/s may
  drop by at most 5 % and only for a clear gain elsewhere (prefill, VRAM, spread); prefill must not drop.
- **Method:** `tools/knob_bench.sh` (5 slots x ~150k, `--prompts 2`: round 2 = all slots decoding at depth, `trace_steps`
  on) + `tools/bench_sampler.ps1` (GPU power / util / temp, server CPU every 2 s) + `tools/step_times.py` (ms per step at equal
  batch size: a step's work does not depend on the text, unlike per-slot t/s, which loops and drafts skew; per variant with repeats
  pooled). `base` first and last. Variants can carry environment variables (`envs()`) and combine with `+` (`pd+sprof`);
  `EXE=` runs a scratch build, `SLOTS` / `PAD` / `PROMPTS` / `EXTRA` change the shape. Since 2026-12-14 the bench does not wait for
  a quiet CPU (real agent runs share the machine with other work); the load at the start of each run is logged next to it (`QUIET=1`
  waits). One-off batch scripts per day are not written any more: a new variant is a line in `sets()` / `envs()`.
- **Agent sampling and neighbours (2026-12-12):** anything that touches drafting is measured with `SAMPLING=agent` (temperature
  1.0 / top_p 0.95 / top_k 20, as Claude Code's requests; greedy output loops and inflates draft acceptance), and every candidate
  runs next to a `base` (`base A base B base`): on this laptop the same config drifted 42 -> 23 t/s over a 2.5 h batch.
- **Same session only:** compare runs of one session and one power mode (Lenovo Vantage quiet measured at a 45 W GPU cap on 2026-12-11, not the 70 W it claims; Performance / Custom on the charger: 130-141 W); the CPU load
  at the start of each run is logged (no quiet wait since 2026-12-14); note which wins are kernel / CPU side (larger at full power) and re-check those at full power.
- **Uniform speed at n = 5:** in an all-generating step every slot advances 1 + its drafts, so the spread comes from prompt chunks
  blocking generating slots (`prompt_defer_steps`, `--gen-during-prefill` measures it) and from draft acceptance.
  Report the spread for every tweak.

| New patch | Old parts |
|---|---|
| `0001-pruning` | head subset, layer prune, MoE threshold, `--no-swa-full` (from old `0001`) |
| `0002-moe-hybrid` | hybrid core (old `0001`), lending + hit rate (`0007`), lend sizing (`0008`), rebalance knobs (`0011`), sched prof (doorbell, fill on miss removed 2026-12-16) |
| `0003-qwen4-attention-memory` | `--kv-host` + rows-only conversion (`0007`), index memory / rows per token / indexer chunk / FA chunk rows (`0008`), index VRAM + in-place indexer (`0011`) |
| `0004-cuda-graphs-and-kernels` | old `0002` (without async decode), fork kernels `0010`, pool trim / op profile (`0008`) |
| `0005-server-cache-and-scheduling` | old `0003`, `0009`, async decode (`0002`), step trace (`0008`) |
| `0006-speculative` | old `0005` (adaptive draft length and joint rows of `0011` removed 2026-12-16) |
| `0007-fast-load-and-cpu-kernels` | old `0004` |

**2027-01-01 `190k` Parallel Tail-Checkpoint & LMCache Trunk-Preservation Fix (`0005`).** Addressed the two cache/memory issues surfaced by `par10_190k_s5` (`slots=5`, `parallel=10`, `~190k`):

- *LMCache compact-trunk protection & cold huge-tail anti-spill (`0005`, `server-lmcache.{h,cpp}`):* Raised `gdsf_score` `trunk_mult` (`4.0 -> 8.0`), added `has_trunk_cover(...)` so `is_trunk` entries are never evicted ahead of cold (`hits == 0 && !ghost_promoted`) non-trunk tails, and skipped spilling unseen `>= 49k/64k` tails to disk when a matching trunk already covers their prefix (with heavy-spill concurrency capped at `< 1`, `probation` penalty `0.15x -> 0.10x`).
- *Eliminated end-of-prefill checkpoint thrashing (`0005`, `server-context.cpp`, `server-prefix-track.cpp`):* Added `skip_coarse_tail` (`n_ctx_checkpoints <= 6 && n_tokens >= 49152` omits `4 + n_ubatch`), gated `near_prompt_end` with `need_tail_ckpt` (`checkpoints.back()->n_tokens + 2048 <= n_tokens_start`), and set `TAIL_SEP = 192` (`qwen4-35b-a3b` local `settings.json` tuned to `ctx_checkpoints: 3`, `lmcache_ram_mb: 4096`).
- *Verification (`par10_190k_s5_v2` vs `par10_190k_s5` on installed `llama/llama-server.exe`):* Redundant tail evictions (`0.0 tokens saved per MiB expected`) **`10 -> 0`**, `ckpt_held_max` **`4 -> 3`** (`821.8 -> 616.4 MiB`), `190k` disk spills (`spilling entry to disk`) **`2 -> 0`** (`lmc_disk_writes` `2 -> 1`), `server_ram_peak_mib` **`30,137 -> 29,300 MiB`** (`-837 MiB`), `peak_vram_mib` **`11,087 -> 11,053 MiB`**, keeping full `20,549`-token trunk reuse (`reused = 184,956`, `lmc_restores = 5`, `lmc_resumed_tokens = 102,745`, `render_mismatches = 0`; note `v2` ran at `43.3 W` GPU avg vs `110.4 W` baseline). `test-ram-tiers.exe`, `test-ckpt-splitzip.exe`, and `pytest tests/test_llamacpp_env.py tests/test_setting_tags.py` (`18 passed`) all pass; `patch_series.py independent` passes all 63 subsets without `0001-pruning.patch` (all 64 subsets including pre-existing broken `0001-pruning.patch:2260` fail).

**2026-12-26 Wave 11: Multi-slot `190k` caching, VMM decommit, async offload, queue LPM/coalescing & UI/param audit (`0002`, `0003`, `0004`, `0005`).** Addressed the gaps surfaced by `par20_190k_g5_w10`:

- *VMM slab decommit & active-prefix `seq_cp` (`0002`, `0003`):* Added `ggml_backend_cuda_mapped_buffer_decommit` (`ggml-cuda.cu`) and wired `shrink_mapped_range` + `[0..used_max_p1)` partial view copy inside `llama_kv_cache::update` (`llama-kv-cache.{h,cpp}`) so clearing or lending a `20k` prefix no longer commits or copies empty `1,000k`-cell tail slabs. Exposed `LLAMA_MOE_HYBRID_ADAPTIVE` (`moe_hybrid_adaptive`, default on) and `GGML_CUDA_MAPPED_DEMAND` (`cuda_mapped_demand`, default on) in `llamacpp/config.py` and `tray/qt_sections.py`.
- *Layer-adaptive MoE rebalance & graph realloc accounting (`0002`, `0004`):* Added per-layer routing skewness weighting (`decay` `0.62..0.78`) in `llama_moe_hybrid::rebalance` (`src/llama-moe-hybrid.cpp`) and aligned `!shared` realloc accounting in `ggml_backend_sched_alloc_splits` (`ggml-backend.cpp`) with real physical buffer growth (`size_next > size_prev`).
- *LMCache trunk preservation, async save worker, disk boundary checkpoints & compression (`0005`):* Upgraded `server_lmcache` to `LMC6` (backward-compatible with `LMC2..LMC5`): `--lmcache-trunk-save` (default on) extracts/protects compact shared-prefix trunks (`is_trunk`) alongside full tails; `--lmcache-disk-strip-checkpoints` keeps both the earliest shared-prefix/fork anchor (`<= fork_pos`) and trailing checkpoint; `--lmcache-async-save` (default on) moves chunk hashing, `block_pool` dedup, and eviction off the main loop onto a dedicated `save_worker`; `--lmcache-compress` (default on) applies lossless LZ compression on disk payloads; added Compute-or-Load cost check, S3-FIFO tail gate, plus opt-in lossy `--lmcache-ram-q8` (`HiQCache`) and `--lmcache-impress` (`IMPRESS`). Exposed all five CLI pairs in `llamacpp/argv.py`, `tray/qt_sampling_matrix.py`, `settings.example.json`, and `tests/test_llamacpp_env.py`.
- *Slot affinity, group pinning, LPM queue reordering & coalescing (`0005`):* Replaced the unconditional `f_keep_cur < 0.50` reject in `server_slot_sched::select` with a cost-benefit affinity pass + empty-slot preference + `group_live == 1` working-set pinning (`server_prefix_sig`); added LPM + follower-coalesced + anti-starvation scoring (`score_deferred_task`, `wake_matching_followers`) and queue lookahead disk prefetch (`inspect_deferred_tasks`) in `server_queue` / `server-context.cpp`; widened deep-tail (`>= 49k`) checkpoint spacing when `n_ctx_checkpoints <= 6` and anchored earliest checkpoints on overflow; bucketed `pure_pp_burst` chunks to multiples of `512` and tightened heavy-PP cohort pacing.

**2026-12-26 140 W Full-Power Validation: `n=5 190k` (`n5_190k_w10`), 20-Request Shared-Prefix Burst (`par20_n5_w10`), and 20×190k Grouped Parallel Caching/Rotation/LMCache Stress (`par20_190k_g5_w10`).** Verified on normal AC (`Current Power Limit: 140.00 W`, `Ultimate Performance`) with the installed Wave 10 build (`D:\Projects\Telecode\llama\`):

- *5 × 190k, 10 requests (`data/bench/d1226/n5_190k_w10`, `greedy`, `--ctx 1000000`, `moe_hybrid_mib=5952`, start CPU load `43%` vs `9–11%` on `d1219`/`d1220`):*
  - Total run `483.0 s` (`8m 03s`, requests `460.9 s` = R1 `445.3 s` + R2 `15.6 s`, `ready_s 15.1 s`) vs `477.0 s` (`d1220/p8_5952_n5_190k`) and `488.0 s` (`d1219/n5_190k`).
  - Median decode **`57.41 t/s`** (`+46.4%` vs `d1219` `39.22 t/s`, **`+8.2%`** vs `d1220` `53.06 t/s`), draft acceptance **`73.9%` (`mean_len 8.90`)** vs `59.3%` / `62.9%`.
  - Round 2 short-prompt appends (`~256` tok @ 190k): **`95.1–365.1 t/s`** per slot (vs `54.5–156.6 t/s` on `d1220`), `wall_tok_s = 82.0`.
  - Peak VRAM **`11,459 MiB`** (< `11,650 MiB`), server RAM **`22,332 MiB`** (`-6,586 MiB` vs `d1219`, `-231 MiB` vs `d1220`, < `25 GB`).
- *20-request shared-prefix burst on `n=5` (`data/bench/d1226/par20_n5_w10`, `agent`, `n_predict=256`, `18k` shared + `1k` unique = `~19.1k` each):*
  - `20 / 20` completed in `2m 11s` (`382,705` prompt tok sent -> `344,389` reused (**`90.0%`**), `38,316` evaluated). `slot 3` led `18,125` tokens while `slots 0, 1, 2, 4` waited in `prompt-share`; `p1–p19` TTFT **`1.71–3.22 s`** (mean `2.65 s`, leader `10.33 s`), `ckpt_restored = 15`, `lmc_saves = 15`, median eval `74.5 t/s`, peak VRAM **`10,517 MiB`**, RAM **`13,538 MiB`**.
- *20 × 190k grouped parallel burst (`data/bench/d1226/par20_190k_g5_w10`, `agent`, `n_predict=128`, `--slots 5 --ctx 1000000`, current profile `moe_hybrid_mib=6144`, `lmcache_ram_mb=6144`, `lmcache_disk_max_mb=24576`, via new `--parallel-group-size 5` in `tools/cache_scenario.py`):*
  - **Geometry:** `4` groups × `5` requests sharing a distinct `~20k` system+tools prefix + distinct `~170k` user payload (`3,816,161` total prompt tokens fired simultaneously via barrier).
  - **Result:** `20 / 20` completed cleanly in `30m 45s` (`meta 30m 20s`, `ready_s 11.1 s`, avg GPU `121.1 W`, max `89.38°C`, peak VRAM **`11,097 MiB`** < `11,650 MiB`). Acceptance `49.4%` (`1,511 / 3,058`, `mean_len 2.49`), TTFT mean `388.4 s` / max `485.0 s`, wall mean `1,043.5 s` / max `1,791.0 s`.
  - **Caching & slot-rotation diagnostics:** **`15 / 16` (`93.8%`) possible post-leader `20k` hits** (`305,446` cached tokens across `15` hits: **`8`** in-slot checkpoint restores, **`6`** active-slot checkpoint lends across `20,078–20,679` tok, **`1`** `prompt-share` `20,138`-tok copy, **`1`** LMCache RAM restore of a `190,245`-tok entry).
  - **Key gaps surfaced at full `190k` rotation:** (1) `p1_g1` (`task 34` at `14:40`) re-read `191,312` tokens (`cache_n = 0`) because `6,144 MiB` LMCache RAM holds only `4` full `~1.25 GiB` `190k` states (`~5.4 GiB`), spilling earlier `g1` entries to disk (`9` disk writes) where `--lmcache-disk-strip-checkpoints` keeps only `checkpoints.back()` (`~189k`) and strips the `20k` group-prefix checkpoint, so `find_best_locked` cannot resume `g1` at `20k` from disk; (2) peak server RAM hit **`33,926 MiB`** (`31,982 MiB` steady end, vs `25 GB` guard) when `5 × 190k` slot pools + checkpoints (`~22.3 GiB`) coexisted with `~5.4 GiB` of LMCache RAM + save/spill buffers.

**2026-12-25..26 Waves 3–10: `_x4`/`_xn` CPU MoE extensions, `mmq-few` `single_unit` + PDL, sparse FA chunk compaction & warp `top_k_mask`, bounded CUDA graph variant cache, `im2col_kernel_flat` + `GGML_OP_GLU` `q8_1` scratch, DFlash2 conv/lattice fusions (exact IEEE non-FMA), and TurboSpec EMA clamping/recovery (`0002`, `0003`, `0004`, `0005`, `0006`, `0007`).** Implemented, unit-tested, exactness-verified, A/B-measured on the 45 W charger (`gpu_power_cap_w = 45.0`), and installed in `llama/` (`patch_series.py verify`: **179 files, `[]`**; `patch_series.py independent`: **127 subsets, 0 failed**):

- *Wave 3 (`0002`, `0007`):* Extended shared-activation AVX2 `_x4` and merged-gate/up `_xn` MoE kernels (`quants-x4.inc`, `quants-xn.inc`, `llama-moe-hybrid-cpu.h`, `llama-moe-hybrid.cpp`). `test-vec-dot-x4.exe`: `432 cases, 0 different`; `test-quantize-q8k.exe`: `1990 blocks, 0 different` and `60 cases, 0 different`; `test-moe-hybrid-fused.exe` (both default ON and `LLAMA_MOE_HYBRID_X4=0, LLAMA_MOE_HYBRID_XN=0`): `all passed (0 failed)`.
- *Waves 4–5 (`0004`):* Added `mmq-few.cu` `single_unit` `Q8_0` path plus PDL grid dependency annotations (`concat.cu`, `fwht.cu`, `fattn-mma-f16.cuh`, `gated_delta_net.cu`). Exact match on `bi_w5` (`2/2 identical, 0.000e+00`).
- *Wave 6 (`0003`, `0004`):* Ported `flash_attn_mask_count_chunks` & `flash_attn_mask_compact_chunks` (`fattn.cu`, `fattn-common.cuh`), warp-shuffle scan in `top_k_rows_grouped_kernel` (`top-k-mask.cu`), and `N_HEAD_INNER = N_HEAD <= 4 ? N_HEAD : N_HEAD / 4` in `lightning_indexer_kernel_vec` (`lightning-indexer.cu`). Reverted `TOKENS_SMALL=4` on `lightning_indexer_kernel_tile` (`n_batch < LIGHTNING_INDEXER_TILE_TOKENS` stays on `vec`) after isolating `1.14e-01` FP16 key truncation drift and `10,071 -> 12,874 ms` regression on 5.7k prompts. Sparse FA `FLASH_ATTN_EXT`: `60/60 tests passed`.
- *Wave 7 (`0003`, `0004`):* Bounded CUDA graph variant cache and relocated `ggml_cuda_fattn_stage_moved` check in `ggml-cuda.cu` to `ggml_cuda_graph_set_enabled` (avoiding cross-patch conflicts).
- *Wave 8 (`0004`):* Ported `im2col_kernel_flat<T>` + PDL (`im2col.cu`) and extended `ggml_cuda_convert_scratch` / `ggml_cuda_convert_add_scratch` (`common-context.cuh`, `quantize.cuh`, `fusion.cu`, `unary.cu`) to `GGML_OP_GLU` (`ne0 % MATRIX_ROW_PADDING == 0 && ne0 <= 4 * 4096`) via `unary_gated_op_q8_1_kernel`. `.*GLU.*`: `196/196 tests passed`; `IM2COL,CONCAT,GATED_DELTA_NET,LIGHTNING_INDEXER,TOP_K_MASK`: `839/839 tests passed`.
- *Wave 9 (`0004`, `0006`):* Added `ggml_internal_dflash2_conv` (vectorized `K=2` + `dflash2_conv_add_rms_norm_mul` in `fusion.cu`/`internal-ops.{cuh,cu}` with Blackwell/Hopper DSMEM cluster sync), `ggml_internal_dflash2_lattice` (with folded `d2t` + `unary`), and `t_logits_draft` reduced-vocab selector path (`models.h`, `dflash.cpp`, `dflash2.cpp`, skipping full-vocab `res->t_logits` when fused). `ggml_internal_dflash2_*`: `8/8 tests passed`. Root-caused and fixed a `pos 32` (`3.98e-03`) exactness divergence caused by CUDA FMA rounding (`__fmaf_rn`) inside DFlash2 conv shifting rejected draft tokens and `moe_hybrid` swap cadence: switching `dflash2_conv_f32`, `dflash2_conv_f32_k2_vec4`, `dflash2_conv_add_rms_norm_mul_f32_k2_vec4_small_t`, and `dflash2_conv_add_rms_norm_mul_f32_k2_vec4` to explicit `__fmul_rn` / `__fadd_rn` restored full bit-exactness.
- *Wave 10 (`0005`):* Clamped single-step upward excursion in `gen_step_ema_us` (`bounded_t = min(t_tgt_us, gen_step_ema_us * 2)`, `(5 + 3) / 8` EMA) and accelerated `spec_probe_tick` recovery (`16` non-`slow_sat`, `24` non-thermal `slow_sat`, reset on `cohort_cap != 0`) in `server-context.cpp`.
- *Verification & 45 W A/B (`exact_w10f`, `conc4`, `g5w`, `m5w`):*
  - `exact_w10f` (`50k + 384`, `greedy`, vs `exact_base` and `exact_w2`): **`2 / 2 identical, mean 0.000e+00 (max 0.000e+00)`** across all 256 aligned positions (peak VRAM `9,737 MiB`, RAM `11,464 MiB`).
  - `conc4` ABA (`base_bin -> w10_bin -> base_bin`, 2 slots, 32k pad, `--gen-during-prefill 1.5`, `--sampling agent`, `moe_hybrid_mib=5600`): mean prefill **`840.2 t/s`** (`w10`: `[855.8, 894.1, 667.1, 943.9]`) vs `608.8` / `557.6 t/s` (`base1`/`base2`, **`+44.1%`** vs ABA mean); concurrent decode **`18.38 t/s`** (`w10`: `[15.9, 21.4, 11.1, 25.1]`) vs `11.33` / `11.43 t/s` (**`+61.5%`**); total wall **`169.9 s`** vs `227.2` / `250.2 s` (**`-28.8%`**), peak VRAM `10,185 MiB` (vs `10,245` / `10,235 MiB`).
  - `g5w` ABA (`base_bin -> w10_bin -> base_bin`, `sc5x55k`, 5 slots, `greedy`, `moe_hybrid_mib=5600`): Round 1 (`20,549` prompt + `1,280` gen) `56.6 s` (`22.6 wall_tok_s`) vs `66.7 s` (`19.2`) / `57.4 s` (`22.3`); Round 2 (`1,280` prompt + `1,280` gen) **`30.5 s` (`42.0 wall_tok_s`)** vs `36.2 s` (`35.4`, `+18.6%`) / `32.6 s` (`39.3`, `+6.9%`), peak VRAM `10,413 MiB` (vs `10,569` / `10,497 MiB`). (`m5w` agent ABA gave `49.5 wall_tok_s` balanced across all 5 slots `[12.1–15.0] s` in Round 2 vs `51.3`/`45.2 t/s` with random EOS/generation length spread.)

**2026-12-25 Prefill/decode latency, async loan return, warp KV copy, whole-graph capture & PDL, shared-act `IQ2_S`/`IQ3_XXS` x4 + Wave 2 register top-k / FFN-add HC fusion / QSA sharing / FreeToken async (`0002`, `0003`, `0004`, `0005`, `0007`).** Implemented and A/B-tested on the 45 W charger (`gpu_power_cap_w = 45.0`, heavy background CPU load `5.4–14.5` cores busy; installed in `llama/` and regenerated with `patch_series.py independent`: **127 subsets, 0 failed**, `verify`: 168/168 files match):

- *Vectorized fused K/V host gather (`0003`, `ggml/src/ggml-cuda/fattn-kv-host.cu`):* Added `fattn_copy_claimed_kv_warp<16/32>` (`GGML_CUDA_KV_HOST_COPY_WARP=1` default, `0` fallback), launching 256-thread blocks (8–16 rows/block) copying both `K` and `V` distinct rows in one coalesced grid-stride kernel so short mapped rows (`kw=9/18` `uint4`s) saturate PCIe memory-level parallelism (`test-backend-ops` `CUDA0`: `FLASH_ATTN_EXT 4978/4978 OK`).
- *Async hotness-ordered `lend_refill` (`0002`, `src/llama-moe-hybrid.cpp`):* Added `refill_commit()` + async `pf.copy_be` upload in `lend_refill()` (`LLAMA_MOE_LEND_ASYNC_MB=512` default, `0` fallback), returning hottest lent layers (`sum(l.score[exp_in_slot])`) asynchronously while remaining lent layers stay routed to CPU cleanly with zero upfront decode PCIe stall (`ev_refill_start`/`ev_refill` GPU-stream ordered).
- *Whole small-batch CUDA graph capture + Blackwell PDL (`0004`, `ggml-cuda.cu`, `moe-weighted-reduction.cu`, `fill.cu`):* Ported `7ae5efc8f` (`GGML_CUDA_GRAPH_WHOLE_MAX_TOKENS=32` default, capturing up to 8×4 verify batches as a single CUDA graph without 512-node boundaries) and `effc0a63e` PDL launch overlap in `moe_weighted_reduction` and `fill_kernel` (`MUL_MAT_ID 1576/1576`, `SSM_CONV 77/77`, `GATED_DELTA_NET 100/100`, `FILL 11/11 OK`).
- *Shared-activation 4-row `IQ2_S` & `IQ3_XXS` AVX2 kernels (`0007`, `quants.c`, `quants.h`, `quants-x4.inc`):* Read `q8_K` once per block across 4 weight rows (`test-vec-dot-x4`: `432 cases, 0 different`; `test-moe-hybrid-fused`: `all passed (0 failed)`; `test-quantize-q8k`: `1990 blocks + 60 cases, 0 different`; `--bench 8` with `X4=1` vs `0`: **`IQ3_XXS` `256.3 → 150.4 us` (`-41.3%`, `1.70×`)**, **`IQ2_S` `171.6 → 144.5 us` (`-15.8%`, `1.19×`)**).
- *Time-budgeted `decode_share`, active PP cap & Basalt balanced tail chunking (`0005`, `server-context.cpp`):* Added `LLAMA_PROMPT_DEFER_SHARE` (`0.45` default), `LLAMA_PP_BURST_ACTIVE_CAP` (`2048` / `1536` at 4+ gen slots), `LLAMA_PROMPT_SMALL_PP_MAX` (`512` default so `257–512` warm appends bypass 12-step deferral), `pp_floor = 1536` (never dropping cold prefill bursts into `<= 1024` `moe_hybrid_prompt_max` CPU hybrid mode, which measured `381–445 tok/s` / `2.1–2.5 s` per step vs `1536` GPU `1,038–1,044 tok/s` / `1.47 s` per step), `use_time_share` deferral gating, and Basalt 256-grid balanced tail chunking.
- *A/B verification (`data/bench/d1225/`, 45 W cap):*
  - *50k greedy + 422-tok warm append (`cache_scenario.py`, `exact_base` vs `exact_new`):* **`2/2 identical`**, `mean |delta p(top1)| = 0.000e+00`, identical `outputs_sha256` (`9d215399...`), peak VRAM `9,829 MiB`; cold 47.9k TTFT `240,219 → 204,425 ms` (`-14.9%`), post-prefill 128-tok decode `29,885 → 3,704 ms` (`8.1×`), warm 422-tok append TTFT `7,725 → 3,947 ms` (`-48.9%`), post-append decode `32,468 → 5,154 ms` (`6.3×`).
  - *Concurrent decode + 32k prefill (`--gen-during-prefill 1.5`, `agent`, `conc3_r1_base` / `r2_new` / `r3_base`):* Concurrent prefill `468.0 / 584.1 → 613.0 tok/s` (`-22%` total prefill wall `276.5 → 216.3 s`, zero `<400 tok/s` collapsed rounds, PP step `1,468.9 ms` @ `1536` vs `2,031–2,132 ms` @ `1024` and `2,884–3,044 ms` @ `4096`), concurrent decode step median **`64.5 ms` (`p10 30.4 ms`)** vs `90.0 / 68.9 ms` on base.
  - *5-slot × 55k slot-cached A/B (`sc5x55k`, `m5` `agent` and `g5` `greedy`):* `g5_r2_new` cut Round 1 wall `93.1 s` (`g5_r4_base`, `249.9 s` `r1_base`) → **`45.5 s`** (`pp 229.6` vs `196.6 / 84.8 tok/s`), `4–5`-slot decode `p10 51.8` vs `58.8 ms`, `p90 279.9` vs `356.1 ms`, step `sum 50.6` vs `53.6 s`; `m5_r3_new_async` (`LLAMA_SERVER_ASYNC_DECODE=1`) achieved `m5` Round 1 **`77.5 s` (`pp 201.1`)** vs `107.9 / 119.9 s` base and lowest `p90 307.1 ms` (`g5_r3_new_async` `med 82.8 ms`, `p90 274.6 ms`). Full-power (`140 W`) A/B pending AC charger.
- *Wave 2 kernel, QSA graph & default overlap upgrades (`0003`, `0004`, `0005`):*
  - *Register MoE top-k + Ampere/Blackwell warp-reduce (`0004`, `topk-moe.cu`, `a45b9a131`):* Replaced dynamic local-memory indexing on `wt[]`/`output_weights[]` with `uint32_t removed` bitmask and `__reduce_max_sync`/`__reduce_min_sync` (`__CUDA_ARCH__ >= GGML_CUDA_CC_AMPERE`) across all 40 MoE layers (`TOPK_MOE 694/694 OK`, `TOP_K OK`).
  - *64× multi-block `top_k_mask` row split (`0004`, `top-k-mask.cu`, `8b0847103`):* Distributes `-INF` row fill & sparse scatter across `std::min(n_kv/4096, 64)` Y-blocks (`TOP_K_MASK 38/38 OK`).
  - *Fused MoE join `ADD` into `dsv4_hc_post` (`0004`, `dsv4-hc.cu/cuh`, `fusion.cu`, `95c303a93`/`9f705967a`):* Matches `ADD -> [VIEW ->] [SCALE ->] SIGMOID -> SCALE -> DSV4_HC_POST` (`alloc_deps` preserved), eliminating all 40 MoE `ADD[2048, n_tokens]` launches/round-trips (`DSV4_HC_POST 32/32 OK`, `FLASH_ATTN_EXT 4978/4978 OK`, `MUL_MAT_ID 1576/1576 OK`, `PAD OK`).
  - *QSA indexer tensor sharing & zero-heap PLE input (`0003`, `src/models/qwen4exp.cpp`):* Shares `idx_weights` and `keep_mask` on `llm_graph_input_kpool` across all 10 QSA layers (saving 18 `FILL` ops/allocs per graph), uses `ggml_pad` + view-start summation in `build_qsa_sel` (eliminating 10 `FILL+CONCAT` & `CONT` pairs), and reuses persistent `idx`/`ctx` scratch in `llm_graph_input_qwen4exp_ple::set_input`.
  - *Default FreeToken async decode + Basalt `prompt_first_windows` (`0005`, `server-context.cpp`):* Enabled `LLAMA_SERVER_ASYNC_DECODE` by default (`=0` disables) and protected newly decoding slots (`s.stats.n_gen < 8` with `n_steps_since_prompt < 8`) from immediate `pure_pp_burst` preemption.
  - *Wave 2 verification (`exact_w2`, `opprof`, `m5w`):* `exact_w2` vs `exact_base` **`2/2 identical` (`0.000e+00` delta)**, cold 47.9k TTFT `240,219 → 213,597 ms`, 422-tok warm append TTFT `7,725 (base) → 3,947 (w1) → 2,264 ms (w2)` (`-70.7%` vs `base`, `-42.6%` vs `w1`); pure-GPU `--moe-hybrid-gpu-only` `GGML_CUDA_OP_PROFILE` (`w1` vs `w2`): 1-tok decode GPU op median `61.3 → 56.4 ms` (`-8.0%`, `min 58.0 → 50.4 ms`), 15-tok eval `98.10 → 89.01 ms/tok` (**`+10.2%`**), 111-tok prompt `4,393.5 → 4,270.1 ms` (`120`-graph prefill `1,428.9 → 1,405.6 ms`); `m5w` 5×55k agent A/B (`45 W`, `11.4` vs `9.1/14.5` other cores): Round 1 `52.2 s` (`pp 246.0`, `tg 17.9`) vs `base 76.6 / 50.2 s` & `w1 57.1 s`, lowest 5-slot `p90 204.6 ms` (vs `340.4 / 209.4 ms` `base`, `223.1 ms` `w1`) and `p50 84.8 ms` (vs `97.3 / 90.2 ms` `base`); `patch_series.py independent`: **127 subsets, 0 failed**, `verify`: 168/168 match.

**2026-12-18..19 multi-agent LMCache, slot scheduling, adaptive batch, and proxy lanes (`0005`, `llamacpp/preflight.py`, `proxy/`).** Live `claude-cli` swarm traces (`113k–141k` main session + `6` parallel subagents across `parallel = 5`) exposed four bottlenecks: (1) unconstrained mixed-step PP (`1,511 ms` spikes vs `66.9 ms` pure decode, `58.4%` PP wall cutting `conc=5` TG to `14.1 t/s`); (2) `4 GiB` RAM LMCache eviction + divergent subagent tool prefixes + `4,096`-token `launch_slot_with_task` skip-flush threshold wiping unsaved `15k` subagents (`83%` of `1.14M` reprocessed tokens); (3) `t = 0 ms` `all_idle` lazy saves blocking `~260–330 ms` between `200 ms` tool turns + `lmcache_checkpoints = 2–3` dropping mid-range `10k–15k` checkpoints on hybrid Qwen4; and (4) `preflight` aborting on `dflash2` dry-run errors and dropping `moe_hybrid_mib` to `640` (`0.330` GPU hit rate). Fixed across commits `e8044cd`..`2ca00db`:

- *LMCache disk tier, spill, preload & idle delay (`0005`):* Added `--lmcache-min-tokens` (profile `8192`), `--lmcache-disk-min-tokens` (`24576`), `--lmcache-disk-min-delta` (`8192`), `--lmcache-disk-spill` (keeps `spilling` payload readable in RAM until `writer_loop` finishes `4 MiB`-buffered disk I/O), `--lmcache-disk-preload-pct` (`50`: background `reader_loop` preloaded `4` disk entries / `~3.0 GiB` in `2 s` after ready), and `--lmcache-idle-flush-sec` (`15`: defers `all_idle` RAM copies past active tool-turn gaps while flushing on eviction/shutdown).
- *Checkpoint retention & cancel skip (`0005`):* Raised `lmcache_checkpoints` to `5` keeping `1` earliest (`>= 512` tok) + `1` midpoint anchor + `3` spaced tail checkpoints (`MIN_TAIL_GAP = 1536`); lowered `launch_slot_with_task` skip-flush tolerance from `4096 → 64` so sibling subagents save cleanly; added `skip_cancel_save` (`SERVER_TASK_TYPE_CANCEL` skips saving canceled `< 4096`-PP turns); cleared `slot.stats.t_start = 0` on async `prefetch_disk` park to fix `GGML_ASSERT(t_start == 0)`.
- *Mixed-step scheduling & LMCache-aware slotting (`0005`):* Added `--prompt-defer-batch` (`1024`, scaled dynamically by active decoding slots: `2×` at `1–2` decoding slots, `0.5×` floor `512` at `3+`), `small_pp_only` (`<= 64` remaining tokens bypass defer), shortest-remaining-PP slot sorting, and `best_resume_len` + `!lmcache_unsaved` + `16k`-bucket victim ordering in `server_slot_sched::select` so `125k+` parent slots are protected.
- *Preflight (`llamacpp/preflight.py`, `b8e300e`):* Recognizes `failed to measure the memory of the extra model` during `--fit` probes so `auto_cache.plan` keeps full VRAM budget (`5,952–6,144 MiB` vs `640`).
- *Measured live results (same 7-conversation `claude-cli` swarm, 2026-12-19 `11:14–11:29`, `66` tasks):* Mixed PP speed rose `512.9 → 796.8 t/s` (`306 s` active window; `567.9 t/s` full run), `conc=5, pp_ov>30%` decode rose `15.8 → 17.2–20.2 t/s` per slot (`~86–101 t/s` aggregate, `22.7 t/s` at `pp=0%`), `conc=5` GPU MoE hit rate rose `0.839 → 0.884`, post-boot prefix reuse reached **`94.54%`** (`3,116,529 / 3,296,618` tokens cached). Remaining `33.2 s` across `68` saves + `72` restores from `7` conversations rotating over `5` slots was then addressed in `2ca00db` (`parallel = 8` warm KV slots @ `moe_hybrid_mib = 5952` + `proxy.max_concurrent_upstream = 5` + `proxy.heavy_delta_chars = 4000`).

**2026-12-19 value-aware LMCache eviction, spill skip, no-copy victim, checkpoint placement re-enabled (`0005`, profile).** The 3 h live request analysis (pp/decode bottleneck scan + cold-start audit: only 4 of 20 suspected cold starts were genuine) ranked the improvable algorithms; items 1, 2, 3 and 5 were implemented on the owner's order:

- *Value-aware RAM eviction (`0005`):* `evict_ram()` replaced oldest-first with two passes - pass 1 drops the redundant RAM copies of on-disk entries (oldest first; they stay restorable from disk), pass 2 while over budget picks the RAM-only victim with the lowest expected saved tokens per MiB (`(hits + 1) * n_tokens / MiB`, ties oldest). `entry::hits` counts the prompts that matched the entry as the best resume (incremented in `find_best_locked`). Slot-held entries (`slot_keeps`) are never given up.
- *Spill skip, not drop (`0005`):* a spill-eligible entry is skipped, not dropped, while `spill_queue` is full (cap raised `8 -> 16`; the old code destroyed its state silently when the queue was full) - the writer drains it and the next eviction spills it; when nothing is evictable a `LOG_WRN` names the over-budget MiB and entry count.
- *No-copy victim (`0005`):* `server_slot_sched::select` takes `lmcache_lazy`; the LRU fallback victim skips the prompt-cache full-state copy when `--lmcache-lazy` is active and the slot's conversation is already in LMCache (`update_cache = !lmcache_lazy || ret->lmcache_unsaved`) - the multi-hundred-MiB `prompt_save` per eviction was exactly what the lazy ordering exists to avoid; unsaved slots still get the copy and `has_better()` re-enables it when the cache holds a better start. The caller passes `lmcache->lazy()`.
- *Artifact catch-up (same regen):* the regenerated `0005` sections also fold two pieces of worktree work that had not been in the artifact - the `raw_bytes` malloc-backed payload state (skips single-threaded zero-fill on multi-hundred-MiB saves, `server-lmcache.h`) and the `cache_save` keep-in-slot skip (skips the redundant ~1 GiB RAM copy when >= 95 % and <= 2048 tail tokens lost of a >= 32k slot stays live in KV, `server-context.cpp`). `MIN_TAIL_GAP` stays at the documented `1536`.
- *Checkpoint placement re-enabled (profile):* `ctx_checkpoint_place` flipped false -> true in `settings.json` and the profile (`6d9a948` had turned it off during the checkpoint-retention rework; the divergence-turn analysis measured med 3491 re-read tokens with checkpoints on diverged turns vs clean), `ctx_checkpoints` 8. A/B pending.
- *Patch independence fix (same regen):* `0005`'s `server-context.cpp` section inserted three pieces immediately after `0002`'s `hy_n_gen` lines (the `defer_n_gen` / `n_steps_since_prompt` / `step_trace_draft_us` declarations, the `defer_n_gen = batch.size()` assignment, the `LLAMA_SERVER_STEP_TRACE` block), so the hunk context carried `0002` lines and `0005` alone on a clean tag left 3 unresolved conflicts - disabling `0002` in the tray silently broke `0005` (pre-existing, since the `hy_n_gen` adjacency). All three moved out of the 3-line context shadow into `0005`'s own territory: declarations after the `prompt_share` member, the assignment below the `process in chunks` comment and before `n_batch` (same batch size, same first use), the step-trace block above the `// yield to the queue` comment (`t_step_us` still captured before `llama_process` is submitted). Rebuilt, section regenerated against `440add0a0` (post blob `d36f5d864`); `patch_series.py independent` now passes **127 subsets, 0 failed** - before this fix 48 of the 127 failed and every one of them passes now.

**2026-12-20 StateTier BF16 checkpoints, Preble+Continuum slot scheduling, GDSF+ghost LMCache, Sarathi mixed-batch scaling, CacheScout prefetch, and per-PID VRAM calibration (`0005`, `proxy/`, `llamacpp/`).** Following evening live log (`94.84%` prefix reuse; `5` idle/manual unload misses) and `9 × 55k` rotation diagnostics (`rot9x55k`: `89,318` wasted tokens because `5 × 79.9 MiB` checkpoints inflated `55k` entries to `~822.5 MiB`, fitting only `7` entries in `6,144 MiB`, plus `server_slot_sched::select` overwriting occupied slots on `10k` shallow matches):

- *Preble + Continuum slot scheduling (`0005`, `server-slot-sched.*`, `common/arg.cpp`):* `get_free_slot_infos()` protects non-empty slots finished within `--slot-tool-ttl-sec` (`20 s` default) ahead of `>= 64k` parents and `!lmcache_unsaved` slots; `select()` skips `f_keep < 0.50` overwrites when `lmcache_lazy` can `lend()` in `< 1 ms`.
- *GDSF aging + `disk_ghost` + tail-only `--lmcache-disk-strip-checkpoints` + deduplicated RAM billing (`0005`, `server-lmcache.*`):* `evict_ram()` uses GDSF (`inflation_l + (hits+1)*tok/MiB`, counting real restores only), admits `<49k` 0-hit entries to disk spill only on 2nd sight (`256`-entry `disk_ghost`), touches `.bin` mtime on disk restore for LRU eviction, deduplicates `shared_ptr<common_prompt_checkpoint>` bytes across RAM entries (`recompute_ram_bytes()`), and keeps only the single trailing pre-generation checkpoint (`checkpoints.back()`) in disk `.bin` files when `--lmcache-disk-strip-checkpoints` is enabled (cutting disk bloat while preserving trailing-turn rollbacks).
- *StateTier BF16 recurrent checkpoint compression (`0005`, `llama-memory-recurrent.*`, `llama-io.h`, `llama-context.cpp`):* `LLAMA_STATE_SEQ_FLAGS_PARTIAL_ONLY` converts `GGML_TYPE_F32` recurrent `S` tensors to `GGML_TYPE_BF16` (`ggml_fp32_to_bf16_row` / `ggml_bf16_to_fp32_row`), halving checkpoint size (`79.9 → 49.9 MiB`) and dropping 5-slot `190k` peak RAM by `-6.35 GiB` (`22,563 MiB`, `p8_5952_n5_190k`) and `rot9x55k_v3` held checkpoint RAM `3,194 → 1,745 MiB`.
- *Sarathi closed-loop `adaptive_defer_batch` + CacheScout `/lmcache/prefetch` (`0005`, `proxy/server.py`):* Mixed PP steps halve toward `256` above `350 ms` and double toward cap below `160 ms`. Queued requests behind `_UpstreamGate` fire async `POST /lmcache/prefetch` (`--lmcache-disk`) to overlap NVMe read with queue wait.
- *Per-PID VRAM calibration (`llamacpp/vram.py`, `llamacpp/auto_cache.py`, `process.py`):* `pid_vram_mib()` reads per-process NVML memory and ignores unload/ceiling-breach spikes so external apps cannot poison `data/moe-auto-calib.json` down to `4,160 MiB`. At `moe_hybrid_mib=5952, parallel=8`, clean GPU peaks at `11,423 MiB` (`5 × 190k`).
- *Verified benchmarks (`2026-12-20`):* `rot9x55k_v3` (`9 × 55k` over 5 slots): reuse rose `486,813 → 575,913 / 576,131` (`99.96%`), waste fell **`89,318 → 218`** (`9/9` restores), mean TTFT `12,549 → 10,210 ms`, peak RAM `30,112 → 29,204 MiB`. `disk_strip_50k_v2` (`lmcache_ram_mb=768`, `--slots 1`, `--lmcache-disk-strip-checkpoints`): `lmc_disk_writes=3`, `lmc_restores=3` (`100%`), reuse `166,230 / 166,287` (`99.97%`, waste **`84,001 → 57`**), disk-restored TTFT `1.27–1.30 s`.

**2026-12-20..21 Mono-PP burst, active checkpoint lend, QSA head-packed decode, grouped MoE CPU, Grammar Jump-Forward & TurboSpec (`0002`, `0004`, `0005`, `proxy/`, `tray/`).** Commits `8ddec06`..`07732c0` fixed ephemeral (`!cache_save`) state leaks, bumped `lmcache_disk_max_mb` to `24576` (24 GiB) with `proxy.debug: false`, added mono-ubatch SRPT (`pure_pp_burst`, adaptive `1024..2048/4096`), HybriMoE `pp_saw_prior_decode` shield, startup `defer_loading` cache refresh, checkpoint-gap `sys_anchor`/`fork_anchor` selection, active-slot checkpoint lending (`has_mtmd` fix -> `active_ckpt_lends = 12` live on `2026-12-21` with `91.33%`/`93.13%` prefix reuse, solo `105.9 t/s`), and tray stall watchdog fixes. On `2026-12-21`:

- *Head-packed `kv_rows` vector attention + `Q4_0` FMA (`0004`, `fattn-vec.cuh`, `fattn-vec-quant.cuh`):* Lifted `ggml_cuda_fattn_vec_pack_heads` restriction on single-token head-shared `dst->src[5]` (`kv_rows`), enabling 8-way Q-head packing on Qwen4 QSA decode (`Q->ne[1]==1, D=256, Q4_0`) plus fused `__fmaf_rn` K-dot accumulation (`test-backend-ops.exe test -o FLASH_ATTN_EXT`: `4978/4978 tests passed`, `CUDA0: OK`).
- *Grouped multi-token CPU MoE kernels (`0002`, `llama-moe-hybrid-cpu.h`, `llama-moe-hybrid.cpp`):* `fused_gate_up` & `fused_down` share `build_fused_expert_groups()` so multi-token batches share each active expert's host weight rows across tokens hitting it (`test-moe-hybrid-fused.exe`: `all passed (0 failed)`, max err `<= 8.94e-07`), and `prefetch_start` coalesces gaps up to `4` experts.
- *Grammar Jump-Forward, TurboSpec, opt-in `Q8_0` recurrent checkpoints & async-sync timing fix (`0005`, `llama-grammar.*`, `llama-sampler.cpp`, `sampling.*`, `server-context.cpp`, `llama-memory-recurrent.cpp`):* `llama_grammar_peek_forced_text()` + `common_sampler_peek_forced_tokens()` draft deterministic literal runs (`>= 2` tokens) through standard verification; `TurboSpec` (`LLAMA_SERVER_TURBOSPEC`, default `1`) skips/caps drafts only during saturated `>= 4`-slot bursts below `38%`/`30%` acceptance while preserving `<= 3`-slot `block_verify` gains; `LLAMA_RS_CKPT_Q8=1` (opt-in `0` default per `BF16` accuracy policy) adds `Q8_0` checkpoint compression (`~26.5 MiB`) backward-compatible with `BF16`/`F32` snapshots; `LLAMA_SERVER_ASYNC_DECODE` timing fix keeps Sarathi `heavy_pp` feedback accurate (`patch_series.py independent`: `127 subsets, 0 failed`).
- *Full-power `10 × 55k` over 5 slots (`data/bench/d1221/rotate_10x55k`, `rot10x55k_fp`, `2026-12-21`, AC `140 W` Ultimate Performance, caveat: `32%` background CPU load):* `20` requests (`1,111,354` prompt tokens): reuse `641,050 / 641,295` (**`99.96%`**), waste **`245`**, **`0`** RAM evictions, **`10/10` (`100%`)** LMCache restores (`5` lends, `0` disk writes), mean TTFT `11,742 ms` (Round 1 cold `2,181.3 t/s` / `21,056 ms`, Round 2 rotated `1.1k`-append `2,428 ms` / `2.1–3.3 s`), peak VRAM **`10,513 MiB`**, peak server RAM **`30,663 MiB`** (`30,337 MiB` steady), TG median `58.6 t/s` (`40.4–148.4 t/s`, draft acc `0.550`). Concurrent `5`-slot GPU/CPU multi-token A/B pending idle CPU.

**2026-12-21 Lossless RAM optimizations (#1–#5): vAttention host VMM, SplitZip checkpoints, Mooncake dedup + KVSET, Windows idle trim, `ctx_checkpoints` 8→4 (`0002`, `0003`, `0005`, `profiles/`).** Built and verified all 5 lossless, zero-accuracy-loss memory optimizations:

- *`vAttention` demand-commit for `CUDA0_Mapped` KV pools (`0002` `ggml-cuda.cu`, `0003` `llama-kv-cache.{h,cpp}`):* Replaces eager `cudaHostAlloc` + `memset` (`6.18 GiB` up front) with CUDA VMM `cuMemAddressReserve` (`CU_MEM_LOCATION_TYPE_HOST`) and 2 MiB on-demand slab commits in `llama_kv_cache_context::apply()` (`ensure_mapped_range(strm, 0, n_kv)`), `set_input_k_idxs`, `set_input_kpool`, and `state_read_data` (`cuMemUnmap` + `cuMemRelease` on full `clear(true)`). Queried directly via `CU_DEVICE_ATTRIBUTE_VIRTUAL_MEMORY_MANAGEMENT_SUPPORTED` so `GGML_CUDA_DISABLE_VMM=1` (Windows VRAM-pool workaround) no longer suppresses host VMM (`GGML_CUDA_MAPPED_DEMAND=0` disables).
- *`SplitZip` `"CKZ1"` lossless BF16 checkpoint compression (`0005` `common/common.{h,cpp}`, `tests/test-ckpt-splitzip.cpp`):* `common_prompt_checkpoint::update_tgt()` / `load_tgt()` split checkpoint payloads into `[hi | lo]` byte planes and compress via 4-thread canonical 11-bit Huffman when compressible (`>= 6.25%` gain, fallback to raw uncompressed cleanly; `LLAMA_CKPT_COMPRESS=0` disables). Bit-exact across edge cases (`50 MiB` Gaussian BF16 `34.14 MiB` `-31.7%`; real Qwen4 checkpoints **`49.9 → 38.7 MiB`**, **`-22.4%`**).
- *`Mooncake` 64 KiB block dedup & `KVSET` reclaim priority (`0005` `server-lmcache.{h,cpp}`):* `chunked_bytes` interns 64 KiB `state` / `state_dft` blocks with fast 64-bit hashes + exact `memcmp` verification via `weak_ptr` pool (`LLAMA_LMCACHE_DEDUP=0` disables), deduplicated in `recompute_ram_bytes()`. `evict_ram()` Pass 1 drops `on_disk && slot_keeps` RAM copies first; Pass 2 spills idle `slot_keeps` entries cleanly if no non-slot victims remain.
- *Profile `ctx_checkpoints` `8 → 4` (`profiles/275hx-5070ti-64gbram.json`) & Windows working-set trim (`0005` `server-context.cpp`):* `SetProcessWorkingSetSize(-1, -1)` runs only after `>= 15 s` continuous idle (throttled `>= 60 s`, `LLAMA_WS_TRIM=0` disables) so active bursts never suffer soft-fault stalls while clean `CPU_Mapped` pages demote to Standby RAM when idle.
- *A/B verification (`data/bench/d1221/rotate_10x55k_ramopt`, `rot10x55k_ramopt` vs `rot10x55k_fp`, AC `140 W`):* `cache_scenario.py --compare`: **`20 / 20` identical**, `mean |delta p(top1)| = 0.000e+00 (max 0.000e+00)`, `outputs_sha256` identical (`541256f0...`). Boot `ready_s`: **`17.1 → 10.6 s` (`-38%`)**; active peak server RAM **`30,663 → 26,003 MiB` (`-4,660 MiB` / `-4.55 GiB`)**, end RAM **`30,337 → 25,491 MiB`**, free system RAM **`2,740 → 13,393 MiB`**; held ckpt RAM **`1,745.1 → 1,354.6 MiB`** (`ckpt_size 38.7 MiB`), reuse `641,050 / 641,295 (99.96%)`, waste `245`; mean TTFT **`11,742 → 10,816 ms`** (`-7.9%`; R1 `21,056 → 19,189 ms`, R2 `2,428 → 2,442 ms` — caveats: baseline had `9.12` bg CPU cores vs `5.85` for `ramopt`, `gpu_w 97.0 → 102.8 W`), peak VRAM **`10,509 MiB`**.

**2026-12-16 equal split (`0006`).** Upstream `llama_batch_allocr::split_equal` with `n_keep_tail` (the rollback tail of speculative decoding on recurrent / hybrid memory, `n_rs_seq + 1`) defers every seq whose remainder would be shorter than the tail, but leaves the kept seqs at the length the expansion reached, which a 1-token seq caps at 1. The server fills its leftover batch budget with a few tokens of other slots, so a batch of 4092 / 1 / 2 / 1 tokens ran as 4091 ubatches: 54-61 s at full power, 78-99 s at low power, instead of 1.7 s (round 2 of the 5-slot benches, 4 of 11 runs, and this morning's `gc` runs). `src/llama-spec-split.cpp` (`llama_spec_split_regrow`, one call in `split_equal`) grows the kept seqs back to `n_ubatch` and stops at the last size where every one finishes or keeps the tail. Caught with a debug build (seq counts per batch), 3 of 3 runs stalled without the fix and 0 of 3 with it; unit test `long_seq_regrows_after_deferral` in `tests/test-batch-alloc.cpp`. Generic: every recurrent / hybrid model with a drafter. Worth reporting upstream.

**2026-12-16 prompt share after the rebase (`0005`).** Upstream b13368 added `server_slot_stats::update_prompt_start()`, which asserts the prompt timer is fresh (`t_start == 0`). A prompt-share follower had already started its prompt when it was parked in `WAIT_OTHER`, so on its return to `STARTED` the server aborted (`GGML_ASSERT(t_start == 0)`, `server-common.h:467`): seen on real Claude Code traffic, 5 sessions sharing one system prompt. `follow()` now clears `t_start` and `t_prompt_last` when it parks the slot. Verified on 3 rounds of 5 real Claude Code sessions (298 requests, 4 prompt-share copies, 0 asserts, 96.9 % of prompt tokens from cache, no re-read after an append).

**2026-12-17 real-work tests (45 W cap all night).** Real `claude -p` sessions through the proxy, 5 at a time (tools/realwork/README.md), instead of synthetic prompts. What they found and what was done:

- *Cache* (3 rounds x 5 coding / investigation sessions, 298 requests): 96.9 % of prompt tokens from cache, 0 tokens re-read after a pure append, 4 prompt-share copies, 0 asserts. A new conversation reuses ~10-12k of its ~21.6k tokens from another session: Claude Code's system prompt carries a per-workspace memory path at ~70 % of its length, so the rest is per conversation anyway (~900 tokens of system text, under 0.5 s); not worth a feature. Build workload: 93-95 %, no waste.
- *Proxy bug, fixed (e6f5a7d)*: the `# Environment` block was stripped whole, so the model never saw its working directory; it rebuilt one from the memory path (`D--Projects-tcreal-build-1-sand` read as `build/1-sand`) and wrote files to the wrong folder. The block is now cut to the working directory, extra directories, git flag, platform and shell.
- *Supervisor bug, fixed (e6f5a7d)*: llama-server stopped answering `/health` for 41 s while the whole machine stalled (the Qt thread blocked 6-11 s at the same time), the watchdog restarted it, `taskkill /F` timed out after 5 s and the old process held the GPU for 8 min, refusing every load. Telecode now ends its own child directly when taskkill fails and tries again before refusing. The cause of the stall itself is not known (no server log line; all slots had just been released); not seen again in 4 later runs.
- *Accuracy* (scored build workload, 0-10 per task, 3 reps): before the fixes 2.3 (files in the wrong folder, rep 3 refused); after, 8.2 with the first scorer, 8.8 with the scorer that no longer marks down pages that only move on input (base run of 05:22: sand 9 / 7 / 5, voxel 5 / 9 / 9, dungeon 10 / 10 / 9, particles 10 / 10 / 9, intervals 18 / 18 hidden tests x 3). Failures are the model's: a WebGL shader that does not compile, a sand page that ignores the mouse.
- *Practical speed* (base, 5 sessions, 45 W): 9.5 tok/s per session while decoding (104.8 ms per token per slot, draft acceptance 57.8 %), prompt 3.4 ms per token (mostly short appends behind a cached prefix), 27 generated tok/s over the whole wall time (tool runs, scoring and idle tails included). Full-power real-work numbers are still to be taken.
- *ngram-suffix drafter* (same workload, back to back): decode 138.5 vs 104.8 ms per token, acceptance 49.4 vs 57.8 %, same scores: it loses on real traffic too. Kept in the code, off (owner, 2026-12-17).
- *Investigation answer quality* (a read-only copy of another repo, one question, a follow-up, one listing task): the first answer was right, including that the code had already been changed past the version the question described; the follow-up's headline claim was wrong (it said an auto-created reference is saved without its `system_part`, but the DTO defaults it), so follow-ups that ask for "more causes" invite invented ones.

**2026-12-17 follow-ups (items from the open list).** Bench slot cache (`moe_cache_bench --slot-cache`, knob_bench `SLOTCACHE`): restore bit-exact, ~6 min less per 5 x 150k run. Watchdog stall snapshot (`llamacpp/stall_diag.py`). Proxy: the compact environment block and Claude Code's memory folder now go to the end of their message, so a new conversation reuses another session's cache further: first-request reuse 9,495 of ~12.5k tokens (76 %) before, 10,321-10,646 (83-85 %) after, on the same build workload. Researched and not built (catalogue rows): SSD expert tier, CPU share of short prompt batches (measure `--moe-hybrid-prompt-max` first), MTP window, lazy / elastic KV. The incompatible-graph item was already closed on 2026-12-14 (`GGML_CUDA_MMID_CHUNK`).

**2026-12-17 full power (140 W).** 5 x 150k with the slot cache (4 runs after the priming one; a priming run is not comparable, its numbers include the 150k prefill): `--moe-hybrid-prompt-max 1024` -8 to -10 % decode step time in two pairs, nothing worse: live in the profile. `--moe-hybrid-fused-cpu`: equal to base (the -6 % at 45 W does not carry over): stays off. Real work with prompt-max live (tools/realwork, 1 rep of 5 build sessions): 48.6 tok/s per session while generating, 103 tok/s over all five for the whole run (7.5 min, against 20-30 min at 45 W), prompt 1.25 ms per token, acceptance 60.5 %, 94.5 % cached, scores 10 / 10 / 9 / 10 / 5 (voxel: a WebGL error again).

**2026-12-17 voxel with the full toolset (tools/realwork/full_round.sh).** The build rounds gave the games only file tools, so the model never saw its page run. With every Claude Code tool, the chrome-devtools MCP and a page check, 5 parallel voxel sessions scored 9 / 9 / 9 / 8 / 9 (no page errors in any; build rounds averaged ~6 with most pages failing at run time); all five ran the check, several wrote their own puppeteer probes and read their screenshots. Speed on the shared machine (the owner's other jobs at 2-15 cores, headless Chrome rendering WebGL in software): 23.7 tok/s per request (48.6 in last night's quiet build run); prompts of 257-1024 tokens 6.7 ms per token (1.8 quiet). A/B `--moe-hybrid-prompt-max` 256 on the same workload: 257-1024 prompts 5.5, decode 25.2 tok/s, but 1025-4096 prompts 1.22 vs 1.04 ms (p90 6.1 vs 2.7 s): no clear win, 1024 stays. The slow short prompts come from CPU contention in both paths, not from prompt-max. Found with an xperf DPC / ISR trace: all GPU interrupts (one MSI vector) land on core 0, a llama P-core: ~12,500 / s, dxgkrnl ISR 12.9 % + nvlddmkm / dxgkrnl DPC 4.5 % of that core, while the 8 decode threads wait for each other every step. The GPU's interrupt affinity now targets E-cores 2-3 (registry Affinity Policy, backup and revert script in data/irq/, untracked); takes effect at the next reboot, to be measured then. After the reboot (fix on): core 0 under load 4,900 irq/s, ISR 1.9 % + DPC 1.6 % (was 12.9 % + ~4.5 %); E-core 2 took the GPU's interrupts. Same workload, 15 min: steady state (after the first 3 min) decode 29.0 tok/s vs 21.9 base / 24.2 R1, long prompts 0.92 ms/token vs 0.84 / 0.97 (other processes 2.4 cores mean vs 4.8, so part of the decode gain is the lighter load). Long prompts looked slower over the whole window (1.45-1.67) only because of the first 3 minutes after a cold boot (2.30 ms/token there; base 1.24, R1 1.49). Kept.


**2026-12-16 removed: `--spec-adaptive` (all modes) and `--moe-hybrid-fill` / `--moe-hybrid-fill-spec`.** `--spec-adaptive budget`
at 5 x 150k (`data/bench/d1216/bf`, `base budget base`): generation 25.0 t/s vs base 38.8 / 39.7 (-36 %), prefill 1,328 vs 1,346 /
1,374, GPU 15.08 vs 14.20 Wh; accept / cost (2026-12-04) and joint (2026-12-11/12) had lost before. Patch 0006 drops
`common/spec-adaptive.*` (cost table, joint allocator, budget cutter), `--spec-adaptive`, `--spec-budget-cap`, the server's
generation-batch timing (`n_gen_batch`, `common_speculative_observe_batch`); the ngram-suffix tests moved to
`tests/test-spec-suffix.cpp`; the per-sequence last draft length stays for the ngram-suffix request stats. Fill on Miss: fill 8 was
much worse (2026-12-05); fill 2 + fill-spec 0.5 aborted in the first steps at `llama-moe-hybrid.cpp:246`
`GGML_ASSERT(l.exp_in_slot[m.s] == m.y && l.slot_of[m.x] < 0)` (fill admission and the rebalance plan made from the same pre-state).
Patch 0002 drops the flags, `fill_missed()`, the miss list and `last_use`. Telecode: settings, tray rows, knob_bench variants
(`sacc`, `sjoint`, `budget`, `fill2s`) removed. Rows in CAT "Tried and rejected".

**2026-12-15 in-place quantized K / V in the MMA attention kernel (patch 0003, `GGML_CUDA_FA_QLOAD`, default 0) and the DFlash
tap fix (patch 0006).** The prompt compute buffer is 2,629 MiB, about 1.95 GB of it the f16 copy of the q4_0 K / V that flash
attention converts before the MMA kernel runs (reserved behind dst by `get_alloc_size`). `fattn-qload.*` gives the MMA kernel q4_0 /
q8_0 tile loaders (head size 256, same K and V type, Turing+; anything else falls back to the conversion), so nothing is reserved.
`GGML_CUDA_FA_QLOAD=2` runs both and checks every call bit for bit. Checks: test-backend-ops FLASH_ATTN_EXT 4851/4851 with 0 / 1 / 2;
real model (1 slot, 60k, greedy) QLOAD=2 bit-exact on every call. Turning it on first overflowed the lent buffer ("layout of
1087598720 bytes does not fit the external buffer of 1033117696 bytes", fallback buffer, peak 11,595 MiB): the DFlash taps kept up
to 5 layer activations alive to the end of the graph, after the lend planner had measured, hidden until now by the f16 margin. Fix
(0006, `src/llama-spec-tap.cpp`): each tapped layer input is written into the target-feature buffer at the tap. Exact (greedy hash
45107d8e, acceptance 312/595 unchanged, VRAM 10,567). With the fix QLOAD=1 fits (VRAM 10,571). With lending on, QLOAD=1 changes the
greedy hash (124065b9) because the smaller graph changes which layers are lent; with `moe_hybrid_lend=false` base and QLOAD=1 give
the same hash (35eca84d) and the same acceptance (492/494), at 10,541 vs 8,741 MiB, i.e. about 1.8 GB freed. Speed A/B (and ubatch
4096 on the freed memory) waits for full power; kept off until then.

**2026-12-15 post-fix 5 x 150k profile, live ceiling check, and `pd` A/B (`b13258`, installed 7-patch build).**
- **Fresh op + scheduler profile (`data/bench/d1215/opprof`, `d1215/sprof`, `SAMPLING=agent`, `PROMPTS=2`, `5,952 MiB` slots):**
  - Op profile (`GGML_CUDA_OP_PROFILE=2 GGML_CUDA_DISABLE_GRAPHS=1`, `slots=5, ntok=20`, `n=29`): GPU op sum dropped from **255.6 → 120.6 ms** (`target_med = 188.9 ms`). Top ops: `FLASH_ATTN_EXT[256,16,1,20]` **17.10 ms** (down from 52.5; includes the ~14 ms K/V host copy + attention), `LIGHTNING_INDEXER[187584,20,1,1]` **7.95 ms**, `GET_ROWS[128,187584,1,1]` **5.60 ms** (down from 53.1 via compact pooled keys), `MUL_MAT:q8_0[8192,20,1,1]` **5.50 ms**, GPU MoE `MUL_MAT_ID` (`iq3_s` + `iq2_s`) **10.50 ms** (`iq1_m` no longer appears in decode).
  - Scheduler profile (`GGML_SCHED_PROF=20`, CUDA graphs on, `round2 66.8 t/s`, `n=20` step **99.9 ms** `n=24`, `n=65` **269.4 ms**, `VRAM 11,127 MiB`, `RAM 27,977 MiB`): at `slots=5, ntok=20` (20 graphs of 82 splits, 41 CPU), `sched_prof` spent **75.63–85.75 ms** inside the graph = **CPU compute 27.95–35.36 ms + waits 22.45–35.05 ms + device launch 11.27–22.40 ms + input copies 1.85–2.53 ms + device tail 0.92–1.50 ms**. With K/V gather/attention shrunk to ~17 ms GPU, missed CPU experts + CPU/GPU waits + graph re-captures now dominate the graphed step alongside the remaining ~14 ms K/V copy.
- **Live ceiling check (`data/bench/d1215/live`):** `moe_cache_bench.py` does not invoke `llamacpp.auto_cache.plan()`, so overriding `moe_hybrid_mib=6600` passed the full ceiling and hit the `11,650 MiB` VRAM limit during slot 3 prefill (`peak 11,719 MiB`). At `5,952 MiB`, all today's runs stayed under both limits (`11,127–11,319 MiB` VRAM, `27,977–28,497 MiB` RAM, ~1.5 GB below the 30 GB guard with `lmcache_ram_mb=4096`). Separately, `auto_cache.plan("qwen4-35b-a3b")` returned `896` because `preflight` saw weights start loading (`5,341 MiB`) and stopped `--fit on`.
- **Probabilistic drafts + block verification (`data/bench/d1215/pd`: `base pd base`, `SAMPLING=agent`, `PROMPTS=2`, `NPRED=768`, `~116 W`):** clear win on throughput, acceptance, slowest slot, CPU time, and energy at equal prefill/memory:
  - `r1_base`: `pp 993.1`, `round2 78.5 t/s` (`3,073` tok — slot 3 hit EOS on token 1, `slots 0.0..85.4 med 27.0`), `accept 53.5%` (len `5.17`), `VRAM 11,201 MiB`, `RAM 28,345 MiB`, `116.9 W / 15.19 Wh`, `CPU 1,199 s (0.17 s/tok)`.
  - `r2_pd`: `pp 1,111.1`, `round2 94.5 t/s` (`3,840` tok, **+18.9%** vs `r3_base`, `slots 23.9..60.0 med 34.6`, slowest slot **+26.5%**), `accept 69.8%` (len `7.29`), `steps <= 24: 99.3 ms (n=16)`, `n=65: 257.6 ms (n=9)`, `VRAM 11,259 MiB`, `RAM 28,497 MiB`, `116.1 W / 14.58 Wh (-4%)`, `CPU 1,085 s (-13%, 0.16 s/tok)`.
  - `r3_base`: `pp 1,103.4`, `round2 79.5 t/s` (`3,840` tok, `slots 18.9..66.3 med 29.5`), `accept 55.8%` (len `5.97`), `steps <= 24: 95.8 ms (n=22, n=20: 94.5 ms)`, `n=65: 263.7 ms (n=13)`, `VRAM 11,319 MiB`, `RAM 28,356 MiB`, `115.6 W / 15.22 Wh`, `CPU 1,249 s (0.16 s/tok)`.
  - The +3.5 ms step cost at `n<=24` is outweighed by +14–16 percentage points of acceptance (fewer steps per token).
- **2026-12-15 chunked K/V copy + attention overlap, rejected (`data/bench/d1215/ov_exact`, `d1215/kvov`, temporary `GGML_CUDA_KV_HOST_COPY_OVERLAP`, reverted from `fattn-kv-host.cu`):**
  - Split `ggml_cuda_flash_attn_ext_mapped` into 2 or 4 group chunks along `Q->ne[3]` with global dedup (`bounds[]` recorded on device), copying chunks `0..C-1` via a bounded warp-per-row kernel on a non-blocking side stream (`cudaStreamNonBlocking` + `cudaEventDisableTiming`, CUDA-graph safe) while launching `FLASH_ATTN_EXT` on earlier chunks on `main_stream`.
  - Exactness (1 slot, 60k, greedy, `d1215/ov_exact`): `0`, `2`, and `4` chunks all produced identical `outputs_sha256` (`35eca84d...`, `peak VRAM 10,565 MiB`).
  - 5 x 150k (`base kvov2 kvov4 base`, `SAMPLING=agent`, `PROMPTS=2`, `NPRED=512`, `~119–120 W`, `pd` enabled):
    - `base` (`r1_base` / `r4_base`, pooled `n=27`): `steps <= 24`: **93.5 ms** (`93.5` / `92.45`), `n=65`: **252.4 ms** (`291.65` / `211.9`), `round2`: **83.4 / 83.1 t/s**, `CPU 1,005 / 950 s`.
    - `kvov2` (`2` chunks): `steps <= 24`: **99.2 ms** (**+5.7 ms slower**), `n=65`: **248.5 ms**, `round2`: **84.6 t/s**.
    - `kvov4` (`4` chunks): `steps <= 24`: **95.5 ms** (**+2.0 ms slower**), `n=65`: **262.1 ms**, `round2`: **79.5 t/s**.
  - Why it lost: at `n=20`, attention compute across all 10 QSA layers is only ~3 ms total (~0.3 ms/layer vs ~14 ms copy), so splitting into 2–4 kernel launches + stream event barriers + `dst_tmp` pool allocations per layer adds more overhead than the ~1.5–2 ms of attention that can overlap. Reverted.

- **2026-12-15 kv-host stage buffer vs CUDA graphs, crash fixed (`0003`, `data/bench/d1215/crash_*`, `fix_*`, `fixexact_*`, `fixspeed_*`):**
  - Symptom: `CUDA error: an illegal memory access` in `cudaStreamSynchronize` on the step after a mixed prompt + decode step (5 slots, 8k pads, e.g. `step: 4096 tokens ... per slot 4 4 4 p p`). Present in the installed build since kv_host; at 150k pads it did not show because decode there takes the pooled row path, not the whole-cache stage copy.
  - Bisect (installed build, 5 slots, 8k, agent sampling): crashed with token verify + greedy drafts, with `spec_type=none`, with `GGML_CUDA_MMID_CHUNK=0`, `GGML_CUDA_KV_HOST_DEDUP=0`, `kv_index_vram=off`, `kv_index_unshared=false`, `moe_hybrid_lend=false`, at 1M and at 100k context (10 of 11 runs). Passed with `kv_host=false` (3 of 3), with `GGML_CUDA_DISABLE_GRAPHS=1` and with `CUDA_LAUNCH_BLOCKING=1`. compute-sanitizer memcheck only showed the normal `cudaGraphExecUpdate` fallbacks (too slow to reach the crash).
  - Cause: `fattn_stage_get()` (the device copy of a whole mapped K / V) grows a static buffer and frees the old one at the next growth outside a capture. A CUDA graph captured earlier keeps the old address in its kernel parameters, and ggml replays a graph whose ggml tensors did not change without capturing it again, so the first decode after a prompt step that grew the copy read freed memory.
  - Fix: a generation counter bumped whenever a stage buffer moves; `ggml_cuda_fattn_stage_moved(graph)` (in `fattn-kv-host.cu`) is called by a two-line hook in `ggml_cuda_graph_update_required()` and makes each graph captured before the move capture again (once).
  - Result: 4 of 4 repro runs pass (1M with DFlash2 + ngram-mod, 100k without drafts). 1 slot 60k greedy `35eca84dcfc52f78` on both builds. 5 x 150k (agent, `NPRED=512`, back to back): installed vs fixed pp 1,085.6 / 1,067.1, round2 71.5 / 71.7 t/s, `n=20` 112.3 / 109.3 ms, `n=65` 235.2 / 260.0 ms (few steps), VRAM 11,159 / 11,157 MiB, RAM 27,070 / 27,066 MiB: equal within noise. `patch_series.py independent`: 127 subsets, 0 failed.
- **2026-12-15 four-row IQ2_S CPU kernel, rejected:** hand-written AVX2 `ggml_vec_dot_iq2_s_q8_K_x4` (shares the activation loads and scale shuffles over four rows), bit-identical in `test-vec-dot-x4` (432 cases). `--bench 1 1` (1 thread, 1 token): 645 / 621 us with it vs 542 / 542 without; 8 threads 72 / 76 vs 82 / 66. Not faster on both runs, so not added (the rule in `tools/gen_vec_dot_x4.py`). The model's CPU experts are mostly IQ3_S (has the four-row kernel) and the IQ2 types, and with 5 slots plus drafts most experts get several tokens per step, which the multi-token `xn` kernels already cover for all 25 types.

- **2026-12-15 in-place indexer test (`0003`, `data/bench/d1215/inpl_exact`):** `test_lightning_indexer_rows` in test-backend-ops: a shuffled row list into a larger k, I32 range masks (as qwen4exp uses them, empty ranges included) and dense f16 masks, k f32 / f16 / q4_0 / q8_0, 1 / 7 / 20 / 33 / 65 tokens (the vector kernel below 8 tokens, the tile kernel from 8) and a 64-head case: 40 cases, CUDA matches the CPU reference. The 4-head indexer has no tensor-core path, so reading q4_0 rows in place uses the same f32 kernels as the gathered f32 copy: 1 slot 60k greedy gives `35eca84dcfc52f78` with `LLAMA_INDEXER_INPLACE` off and on. The run was at the 45 W cap, so its speed is not a result; the 5 x 150k A/B waits for full power. Only the test changed in the patch; the installed binaries are unchanged.

**DFlash2 acceptance, 2026-12-12 (patch 0006):** DFlash2 alone accepted 26-30 % on text the n-gram drafter cannot copy (MTP 44-72 % on the same slots), and greedy at 4k code gave 3.0-3.25 tokens per step with 7 drafted, no more than MTP with 3. Cause: qwen4exp handed the draft the plain mean of the 4 hyper-connection streams; the Qwen4 DFlash2 drafts were trained on the gated stream each tapped layer's attention reads (`attn_mix.cur`; vLLM measured 3.26 against 2.36 tokens per step for the two taps). The tap is now that stream (the old one, `LLAMA_QWEN4_DFLASH_TAP=mean`, was removed 2026-12-16); the layer ids were right (file `[20, 24, ...]` = HF `[19, 23, ...]` + 1, captured as the input of layer 20). New `--spec-verify block` (`spec_verify`, tray Draft Verification): block verification (Sun et al. 2025, Algorithm 2) for a sampled draft (`spec_draft_sampling=probabilistic`), exact; tests/test-spec-block.cpp on a Markov target: 3.24 vs 3.13 tokens per step at 3 drafted, 5.36 vs 4.69 at 7, transitions within 0.2 %, equal to token rejection for a greedy draft. Open: the device-buffer feature path (`LLAMA_DFLASH_DEV`, upstream) crashed with an illegal memory access at 7 drafted, 1 slot; host copies (`LLAMA_DFLASH_DEV=0`) ran. Measured on the model 2026-12-12 (140 W, `SAMPLING=agent` unless noted; A = old tap, B = new tap, C = B + probabilistic, D = B + `--spec-verify block`), tok/s per slot: 1 slot 4k greedy A 198.6, B 271.5 (C, D equal to B: greedy); 1 slot 4k agent A 75.5, B 97.9, C 95.0, D 102.0; 5 x 4k A 42.9, B 57.3, C 50.6, D 42.2; 5 x 150k A 19.5 (acceptance 37.5 %), B 26.1 (52.3 %), D 32.3 (64.8 %, median accepted length 11.8). The 5 x 4k test spreads ~35 % run to run (B 58.5 and 38.2 in one session), so it needs ABABAB medians. Existing `--spec-adaptive cost` / `joint` on 5 x 4k: 38.3 / 26.2 (joint prefill 460 vs 556).

**2026-12-16 full power, everything together (`data/bench/d1216/fp_all`, `fp_all2`; new build f8b2ea0be; 5 x 150k, greedy,
`tools/bench_analyze.py`).** On request one combined variant instead of one run per feature: QLOAD + ubatch 4096 + small pools
(+384 MiB slots, 5,952 -> 6,336) + trim + lazy token table + in-place indexer, against base (run 1), then repeated (run 2):

| | base | all, run 1 | all, run 2 |
|---|---|---|---|
| prefill (overall) | 1,102 t/s | 1,393 | 1,389 |
| prefill per slot, early / mid / late in the 150k | 1,827 / 1,888 / 1,800 | 2,104 / 2,167 / 2,018 | 2,109 / 2,145 / 2,008 |
| prompt step (4096 tokens) | 2,076 ms (two ubatches) | 1,786 (one) | 1,789 |
| generating slots wait during a prompt step | 2,014 ms | 1,752 | 1,750 |
| decode 1-24 token steps, p50 / p90 target | 42.7 / 89.0 ms | 30.2 / 74.3 | 30.5 / 74.9 |
| decode 25-48 / 49-80 token steps, p50 | 153 / 174 ms | 162 / 162 | 162 / 166 |
| step medians n=20 / n=65 (step_times) | 94.3 / 253.3 ms | 82.6 / 244.2 | 80.2 / 242.5 |
| experts on the GPU (median per request) | 89.6 % | 89.3 % | 89.3 % |
| acceptance / mean length | 78.8 % / 8.6 | 77.7 % / 9.6 | 77.7 % / 9.6 |
| VRAM peak (margin to 11,650) | 11,196 (454) | 11,432 (218) | 11,424 (226) |
| server RAM | 28,362 MiB | 25,362 | 25,340 |
| run time sampled | 462 s | 420 | 418 |
| GPU energy (integrated) / per 1k tokens | 15.05 Wh / 71 J | 13.91 / 64 | 13.95 / 65 |
| GPU W avg, SM MHz, thermal-limited samples | 116.9, 2,538, 0 % | 118.9, 2,558, 0 % | 119.6, 2,569, 7.7 % |
| CPU package Wh (CPU load at start) | 10.36 (70 %) | 7.72 (12 %) | 8.97 (6 %) |

Reading: the repeat matches run 1 within 0.3 % prefill and 3 % per step, so the gains are real. Prefill +26 % overall and +12-15 %
per slot: a 4096-token prompt step is one ubatch (each CPU expert read once, QLOAD no f16 copy) and takes 14 % less time; the
overall figure gains more because the generating slots also wait 13 % less per prompt step. Decode gains only on small steps
(1-24 tokens: -29 % p50, -16 % p90), the steps that dominate generation (814 of ~900); larger steps are unchanged, as expected when
the batch is compute bound. The small-step gain is most likely the in-place indexer (it removes the per-layer f32 gather of every
pooled key, ~5.6 ms per step at 5 x 150k by the op profile) - inferred, not separated. The 384 MiB of extra slots did not raise the
GPU expert share (89.6 vs 89.3 %): with small pools the prompts lend 15 instead of 13 layers, so the slots gained are partly lent
away, and VRAM margin fell to ~220 MiB. GPU energy -7.5 % for the same work (9 % shorter run at +2 W). CPU energy is not comparable:
CPU package power is the whole machine, and another job had the CPU 70 % busy when the base run started. Live (installed
2026-12-16): all six features, ubatch 4096; the live profile sizes slots itself (`moe_hybrid_auto`, 600 MiB headroom), so the
fixed +384 MiB of this test is not part of it. Which feature carried which part is not separated; bisect only if something regresses.

**2026-12-16 slot pool size and ubatch 8192 (`data/bench/d1216/slots`, `ub`; same build and profile, all six features on, 5 x 150k,
greedy, full power).** Two questions after the combined run: does the extra slot memory pay, and can freed memory carry ubatch 8192?

| | 6,336 MiB (fp_all2) | 5,952 MiB | 5,600 MiB | 5,600 MiB + ub 8192 |
|---|---|---|---|---|
| prefill (overall) | 1,389 t/s | 1,268 | 1,284 | 1,289 |
| prefill per slot, early / mid / late | 2,109 / 2,145 / 2,008 | 1,986 / 2,167 / 2,008 | 1,886 / 2,111 / 2,018 | 2,194 / 2,113 / 1,981 |
| prompt step, tokens / p50 | 4,096 / 1,789 ms | 4,096 / 1,798 | 4,096 / 1,820 | 8,192 / 3,494 |
| generating slots wait during a prompt step | 1,750 ms | 1,754 | 1,800 | 3,445 |
| decode 1-24 token steps, p50 / p90 | 30.5 / 74.9 ms | 34.6 / 76.9 | 31.9 / 80.8 | 46.0 / 110.2 (*) |
| experts on the GPU (median, range) | 89.3 % (60.7-96.2) | 89.0 (58.8-92.9) | 88.3 (54.8-95.8) | 86.1 (56.2-91.2) |
| acceptance / mean length | 77.7 % / 9.6 | 72.9 / 9.4 | 71.6 / 7.1 | 74.2 / 10.5 |
| VRAM peak (margin to 11,650) | 11,424 (226) | 11,012 (638) | 10,738 (912) | 11,068 (582) |
| GPU energy | 13.95 Wh | 13.79 | 14.10 | 14.13 |
| CPU load (machine, average) | 52 % | 48 % | 69 % | 68 %; other work 36 % of the bench's 8 cores |

(*) not used: other work took 36 % of the server's pinned cores during that run (first run with the CPU split, see
docs/dev/bench-record.md); prefill is GPU-bound and was compared.

Reading, slot pool: each ~370 MiB of slots buys 0.3-0.7 points of GPU expert share. The prefill and acceptance gaps between sizes
are the lend layout effect: a different slot size lends different layers, the greedy text changes and acceptance with it (77.7 %
for both 6,336 runs, 71.6-72.9 % for the others), so more decode steps run; the per-chunk prompt rates are equal. Not a reason to
run at a ~220 MiB margin; the live auto-size (6,144, 600 MiB headroom) stays.

Reading, ubatch 8192: split by how many slots read in one step, 8192 is +3.4 / +4.2 / +2.4 % per token with 1 / 2 / 3 slots
reading and -1.9 % with 5 (8192 run against the fp_all2 4096 run). Overall prefill is equal (1,289 vs 1,284 at the same slot size):
the larger prompt arena lends fewer slots (experts on GPU -2.2 points), which takes back the per-step gain, and generating slots wait
twice as long per prompt step. At 4096 the step is dominated by per-token work (attention over 100k+ tokens, experts), so doubling
the chunk spreads little fixed cost (2048 -> 4096 was +14 %). 4096 stays. An adaptive chunk (larger only when no slot generates)
would gain at most these few percent; its value is the other direction, smaller chunks while slots generate.

**2026-12-16 memory audit and three memory switches (0002 / 0003 / 0007, all default off).** One load of the 5 x 150k profile
with `GGML_ALLOCATOR_DEBUG` (`data/bench/d1216/memaudit2`). Full-precision or unused memory found:
- VRAM: prompt compute buffer 2,629 MiB (f16 K / V copy ~1.95 GB, see QLOAD); generated-batch graph 714 MiB, of which one 488 MB f32
  tensor: the raw index keys of every pool, because the lend planner measured small batches with `init_full()`, where every pool is
  new (a small batch rebuilds a handful; all of them only after a sequence edit); recurrent state 349 MiB f32 (not changed: it
  accumulates); BF16 / F32 weights ~200 MiB (not changed: output would move).
- RAM: index cache 1,374 MiB q4_0, half of it the pooled key that `kv_index_vram=pooled` never reads there; token table 970 MiB BF16
  read one row per token; checkpoints ~75 MiB each (f32 state, up to 8 per slot; not changed).
Switches: `LLAMA_MOE_LEND_SMALL_POOLS` (0002: the small-batch measure uses the pools a 64-token batch can complete; a full rebuild
lends slots for that step through the existing lend path), `LLAMA_KV_INDEX_TRIM` (0003: the idx hparams drop the pooled column,
so state save / restore stay consistent; refuses to start without the device copy), `LLAMA_TOK_EMBD_LAZY` (0007: marks the token
table for the lazy read below upstream's 4 GiB auto limit, only with a separate output head). Checks (1 slot, 60k, greedy, back to
back): trim and lazy table give the base hash `35eca84d`, RAM -1,125 / -938 MiB; small pools: decode room 819 -> 433 MiB, VRAM
-410 MiB, hash moves because prompts lend 15 instead of 13 layers (graphs unchanged). Speed A/B with the freed VRAM pending full power.

**Rebased on upstream master 571cefad8 (b13368 + 4), 2026-12-16.** 19 upstream commits after f8b2ea0be. All seven patches
applied alone with `git apply --3way` and no conflict; each was regenerated on the new base from its own worktree apply
(`--full-index`), and 0001 / 0002 / 0003 / 0004 / 0006 / 0007 are line for line the same as before (only index lines and hunk
offsets moved): nothing of ours was merged upstream, no hunk became a no-op. Upstream changes next to ours:
- #32303 server disk cache (`--cache-disk PATH`, `--cache-disk-max-size`, `--cache-disk-min-tokens`; off unless `--cache-disk`
  is given, and it needs `--cache-ram`): a prompt the RAM prompt cache drops, and at shutdown / sleep every idle slot, is written
  to `{compat}-{sha256}.cache` (tokens, state, draft state, a checkpoint subset picked by the new `server_prompt::n_system` /
  `last_user_pos`); the slot scheduler's `has_better` / `load` also look at the disk entries; new `llama_state_seq_compat_id`
  (a layout-only state write; the 0003 index memory is a `llama_kv_cache`, so it takes the layout path too). In 0005 the
  `--lmcache-*` options and params now sit after upstream's `cache_disk_*` ones, and LMCache's shutdown flush runs after
  upstream's `flush_prompt_cache()` (union of insertions, both guarded). No flag or env name is shared (`--lmcache-disk*` /
  `LLAMA_ARG_LMCACHE_DISK*` vs `--cache-disk*` / `LLAMA_ARG_CACHE_DISK*`; checked for every flag the series adds). Two
  insertions in 0005's own blocks: a start warning when `--cache-disk` and `--lmcache-disk` are both on (the same conversation
  may be written twice, once per cache, as the existing warning says for `--cache-ram` in RAM), and an LMCache slot lend keeps
  the borrowing task's `n_system` / `last_user_pos` (`copy_prompt_to` clones the lender's; only upstream's disk save reads them,
  so nothing changes while `--cache-disk` is off). Telecode never emits `--cache-disk`. Overlap: upstream's disk cache does what
  the LMCache disk tier does (finished conversations on disk across restarts, LRU size cap); ours differs in writing at idle
  time from LMCache entries (lazy, one entry per conversation, LMCache checkpoints, speculative state), upstream's writes on RAM
  eviction / shutdown from the prompt cache. Kept as is; a later A/B could retire one of them.
- #34805 MUL_MAT_ID tiles contiguous per expert (`mmid.cu`, not touched by us; the 0004 MMID chunk path calls MMVQ per chunk
  and does not read `tile_spec`). #33381 BF16 residual fused into MMVQ / MMVF (`x_bias_type`, default F32; our 0004 mmvq / mmvf /
  fusion hunks merged next to it; the 0004 small-k MMVF path is F32-output only, so it never sees a BF16 bias). #33130 MoE cache
  dedupe of physical expert banks across looped layers (`llama-moe-cache.cpp`, upstream's MoE cache, still excluded by the
  hybrid): not our `--moe-hybrid-dedup` (host copy without the slotted experts). #34215 BF16 SSM_CONV / GATED_DELTA_NET,
  #33664 quantized KV in the CPU tiled flash attention (`ops.cpp`; our 0003 hunks there are the lightning indexer only),
  #34791 DFlash draft vocabulary in the converter (Python only).
`patch_series.py independent`: 127 subsets, 0 failed. Not built yet (build, unit tests and the 1-slot 60k greedy hash check
pending).

**Rebased on upstream master f8b2ea0be (after b13338), 2026-12-15.** 95 upstream commits. 0001 / 0005 / 0006 applied with
`git apply --3way` and no conflict; 0002 / 0003 / 0004 / 0007 needed hand merges and adaptations:
- 0002: upstream (#34202) now shares a target's compute buffers with its draft contexts (MTP / DFlash / draft model). With lend
  that buffer is the lent expert-slot memory, so a draft graph would compute over resident experts: a lending context no longer
  shares (`moe_hybrid_lends_compute()`, insert in `sched_shared_parent()`), the allocator pool generation is bumped when the
  external buffer changes, and `set_external_buffer` refuses a shared pool. Found on the way (already in b13258): `share_arena`
  only flagged a reserve, so the draft never really computed in the lent memory while `lend()` still evicted slots per draft
  graph; it now sets the external buffer on the existing scheduler. Upstream's MoE cache (#33473, #34635) is off by default and
  already excluded by hybrid mode. `moe-doorbell.cuh` included `common-context.cuh` (common.cuh split, #34725; the doorbell was removed 2026-12-16).
- 0003: upstream's q4_0 / q8_0 tile kernel (#31234) owns `ggml_cuda_fattn_kv_dtype` now (block types); the QLOAD loaders use
  those block types (strides in blocks). That tile kernel is picked only on RDNA3/4, so on NVIDIA the MMA path still reserves the
  f16 scratch and QLOAD still matters. Upstream moved the Qwen4 index scoring into a shared `build_qsa_mask` (#34533): the
  in-place indexer hands its cell list over through `qsa_inplace_cells` (models.h). Include fixes for the header split.
- 0004: our graph key moved to `common-context.cuh`; the MMID chunk hunks to `mm.cu` (#34513); the scale-view-silu fusion is
  called from `fusion.cu` after upstream's inkling2 dispatch; mmvf small-k only for f32 output (BF16 outputs, #33024); the chunk
  loop clears `src1->extra` (pre-quantized RMS_NORM q8_1 rows, #34122, cover all tokens); the stable-layout reserve calls the
  realloc callback when the buffers grow. Upstream's wider Blackwell MoE MMQ tiles (#34769) are kept (mmq-few is still tried first
  up to 24 tokens).
- 0007: `ggml_cuda_host_malloc` moved upstream (HIP staged uploads); the multi-token MUL_MAT_ID kernel stores through
  `from_float` so a BF16 dst is right.
All 127 subsets apply. Checks (low power, so no speed numbers): test-backend-ops FLASH_ATTN_EXT 4911/4911 with QLOAD 0 / 1 / 2,
MUL_MAT_ID 1576/1576, MUL_MAT 2932/2932, lightning indexer 332/332, test-moe-hybrid-fused, test-vec-dot-x4 (432, 0 different),
test-quantize-q8k, test-spec-adaptive all pass. Real model (1 slot, 60k, greedy, drafter on, back to back): installed b13258 build
and the new build give the same hash for base (79d7991e, acceptance 61 %, 189 steps) and for the in-place indexer (1d6bdf6d);
QLOAD=2 = base. With lend on the in-place indexer moved the hash
(1d6bdf6d, acceptance 43 %) on both builds; with lend off (2026-12-16) base and in-place give the same hash (11d2ba28, acceptance
71 % both): the indexer is exact, the difference is the lend layout of its smaller graph, as with QLOAD. The 5 x 150k speed A/B old vs new waits for full power
before the new build is installed.

**Rebased on b13258, 2026-12-14.** The seven group diffs applied to b13258 with `git apply --3way` and no conflict, each the same size as on b13186 (nothing of ours was merged upstream meanwhile); all 127 subsets apply; the series builds with CUDA and the unit tests pass. Upstream changes in files we patch: #34597 (FA mask scan with one mask shared by several sequences: a correctness fix), #34348 (MMVF for small F32 matrices), #34398 (scheduler grows in place), #34461 (Qwen4 hyper-connection norm on the layer's device: matters with a layer split only), #34449 (prompt running hash removed: we do not use it); none does what a patch of ours does. New the same day, all built and unit-tested, model A/B pending: `GGML_CUDA_KV_HOST_ROWCOPY` (0003: a decode / verify batch at depth copies only the K / V rows it claims; the chunked path copied each layer's whole mapped K and V, ~4.3 GB per step at 5 x 150k, which is why a 20-token step took 144 ms there against ~40 ms at 4k), `--prompt-share-min` (0005), the AVX2 Q8_K quantiser and the MUL_MAT_ID unused-row skip (0007).

**2026-12-14 compact pooled keys (patch 0003, `kv_index_vram=pooled`).** The op profile of a 5 x 150k decode step (graphs off,
`GGML_CUDA_OP_PROFILE=2`) put GET_ROWS first: 53.1 of 255.6 ms GPU, one ~1.0 ms call per slot and QSA layer, the indexer gathering
every pooled key (q4_0, 72 bytes, rows 576 bytes apart) from mapped RAM at ~2.7 GB/s. The device copy of the pooled keys existed but
held one row per cache cell while only the last cell of each pool (its rep) is used: 720 MiB at 1M cells, which is why it passed
11,650 MiB. Now it holds one row per pool slot (cells / kpool + 1/8 slack + 1,024, a zero row last): `pool_cells` and the scatter rows
carry slots, a slot is given to a rep cell when its pool is (re)pooled and reclaimed when the free list runs dry (every cell that is
no longer a rep gives its slot back); padded scatter rows take distinct unassigned slots. +190 MiB instead of +704. Measured at
5 x 150k, 5,952 MiB of slots, agent sampling, ~115 W, two pairs in both orders (`data/bench/d1214/kvc`, `kvc2`): steps at 20 tokens
126.5 / 118.7 vs 150.6 / 148.4 ms (-18 %), round 2 42.3 / 45.1 vs 41.9 / 40.6 t/s, prefill 1,056 / 1,105 vs 1,084 / 1,085 (the first
pair's -2.6 % was run order), peak VRAM 11,107 vs 10,911 MiB, CPU 0.35 vs 0.37 s per token, 14.1 vs 14.3 Wh. Greedy output identical
(1 slot, 60k); agent-sampled output differs from host mode but is the same as with the old full-size copy, so it is the placement,
not the slot map. 1 slot at 60k: steps 36.1 / 40.5 vs 36.7 / 34.9 ms, ranges overlap. On in the profile. Options not taken: q8_0
pooled keys (the cache is q4_0 already, so this would double them) and a faster gather kernel from RAM (maybe 3x, moot now).

**2026-12-14 K/V dedup (patch 0003, `GGML_CUDA_KV_HOST_DEDUP`, default on).** Timing the mapped attention per path
(`GGML_CUDA_KV_HOST_TIME`, graphs off) at 5 x 150k showed the copy from RAM is ~90 % of it: 2.9 ms copy vs 0.3 ms attention for a
20 MiB gather (~7 GB/s). The overlap trace (now logged at WARN) showed a 20-token batch names ~17k distinct rows in 36.9k list
entries (the 4 tokens of a slot pick mostly the same cells), ~60 % of them gathered the step before. The gather now claims each
distinct row once (`fattn_rows_claim` / `fattn_rows_remap` / `fattn_copy_claimed`, all on the device, so the batch stays in a CUDA
graph) and the list names the packed copies in the same order. In-server A/B, 5 x 150k, agent sampling: steps 109.7 -> 92.6 ms at
20 tokens, 303 -> 264 ms at 65; round wall 51.9 -> 53.4 t/s; VRAM, RAM equal. 1-slot greedy at 60k: output hash equal (35eca84d).
5-slot greedy outputs differ run to run with or without it (batch make-up follows timing), so exactness is checked on one slot.
Next: keep last step's rows on the device (the other 60 %).

**2026-12-14 K/V row cache, rejected** (scratch only, `GGML_CUDA_KV_HOST_RESCACHE`, code in r-all of the scratch bundle). The
last decode gather's packed rows stayed on the device per cache tensor (`slot_of[cell]` -> slot), served again next step, dropped on
every write. Exactness took five fixes, each found by `GGML_CUDA_KV_HOST_RESCACHE_CHECK` (compares served rows with host memory):
the K of the sliding-window layers is written by the fused RMS_NORM+MUL+ROPE+VIEW+SET_ROWS kernel, which bypasses
`ggml_cuda_op_set_rows`; writes through views need per-tensor keys (`view_src`) and cell offsets; `ggml_backend_tensor_copy` from
a device tensor memcpys into mapped memory (`is_host`) past every hook; buffers grown by free + malloc were still named by captured
graphs (illegal access on replay); the K-shift's in-place ROPE / CPY never dropped (found by review). Final build exact (1-slot greedy
hash 35eca84d, checker 0 stale rows). In-server A/B, 5 x 150k, `moe_hybrid_mib` 5632, LMCache 2048 MiB: uncapped (40,960 rows)
20-token steps 108.9 -> 103.2 ms, 65 284 -> 283, 110 662 -> 632; capped at 20,480 rows (half the memory) 102.9 -> 97.8, 65
261.6 -> 289.5 (+11 %), 110 629.7 -> 635.7; the 65-token slowdown showed in all three runs with the cache. Cost ~150-300 MiB VRAM,
which the profile can only take from expert slots. Not a win (one batch size better, one worse). Also learned: at 5,952 MiB of slots
the profile has no VRAM headroom left (run-to-run peak spread ~250 MiB); extra device allocations showed up as RAM (30.1-30.2 GB
guard kills, likely WDDM demoting device memory to system memory) before they hit the VRAM limit.

**2026-12-14 CUDA graph variants, rejected** (scratch only, `GGML_CUDA_GRAPH_VARIANTS=N`, r-graph 448f97625). Cause of the
"changed" graphs: the recurrent-state views start at the ubatch's first cell (`llama_memory_recurrent::find_slot`), which follows
the busy-slot set, and drafts of different lengths change that set every step (`split_equal` / `n_keep_tail`), so one key per
shape was captured again on every change. Index inputs instead of views would break three GDN / conv fusions and copy ~1.2 GB of
state per step, so the fix cached one graph per fingerprint of every node (op, shape, data pointer), LRU-capped. Exact (1-slot
greedy hash equal). Graph stats: up to 462 replays / 20 changed per 500 computes vs ~210 / 280. In-server A/B, 5 x 150k, 5 pairs,
forward (B = on, full power) and reversed (A = on, low power): 20-token steps faster in both (102.4 -> 95.5; 500 -> 419 ms),
65-token steps slower in both (269 -> 305; 700 -> 1,439 ms), whole-round wall t/s lower in both (91.6 -> 90.0; 32.9 -> 29.5).
Each new slot set is first run direct, then instantiated as a new executable before it can replay; the larger batches meet new
sets often. Not a win. The reversed run also showed the 65-token slowdowns follow the feature, not the A/B layout.

**Knob batch 2026-12-11 / 12** (b13186, 7 patches, `tools/knob_bench.sh`, 5 slots x 150k, `moe_hybrid_mib` 5952 fixed, Vantage
quiet on AC, `data/bench/d1211/p5`; `base` first and last: prefill 573.8 / 574.3 t/s, so prefill is repeatable to ~0.1 %. Round 2
(all slots decoding at depth) is not: 42.7 vs 27.4 t/s aggregate for the two `base` runs, so decode was judged on ms per step and
CPU / energy, never on a single round-2 number.)

- **`0003` fix, `GGML_CUDA_KV_HOST_DISTINCT` (default 1): the win of the night.** With `--kv-host` the prompt attention of a QSA
  layer copies the mapped K / V into device memory whole while that is under 320 MiB; past it (the unified cache holds every slot,
  so from ~330k cells filled = the 3rd slot) nothing was copied and the f16 conversion read host memory a few bytes at a time. The
  MTP draft context's prompt step went from ~0.4 s to ~2.1 s per 4096 tokens, and slot 3 prefilled at 645 t/s against 1083 for
  slot 1. Now such a batch claims the rows its lists name (its own sequence's cells), copies them with wide reads and remaps the
  lists. Per-slot prefill 1078 / 921 / 846 / 893 / 852 t/s (was 1083 / 922 / 645 / ...); whole run 574 vs 481 t/s with it off
  (`nodist`, same session) = +19 %; server CPU 0.34 vs 0.40 s per generated token; VRAM 11,307 vs 11,287 MiB; energy 10.1 vs
  10.3 Wh. Mode 2 (also instead of the whole copy) 537 t/s: off.
- No other knob won: `moe_doorbell` (+ dedup off) prefill 581 (+1 %, noise) but RAM +3.5 GB and CPU 0.42 s/token; `moe_swap_steps
  4` prefill 508; `ubatch 4096` 559; `prompt_defer_steps 16` prefill equal, CPU 0.55 s/token and 12.1 Wh; `spec_adaptive joint`
  prefill equal, CPU 0.45 s/token; `spec_ngram_mod_n_max 16` prefill 510 (steps where one slot drafts 48 ngram tokens take 600+ ms
  for all five slots, capped at 16 they take 377-491 ms, but prefill dropped). `kv_index_vram=pooled` passed the 11,650 MiB limit
  at 5952 MiB of experts (guard kill at 11,666).
- **`LLAMA_INDEXER_INPLACE` never ran:** `ggml_lightning_indexer_rows` asserted `ggml_nrows(rows) == rows->ne[0]` on the 1-D
  `pool_cells` list (true only for one pool), so the server aborted at load. Fixed to a 1-D check; there is no test-backend-ops
  case for the rows variant yet, so it stays off until one compares it with the gathered path.
- Decode at depth is the open problem: an all-generating step of 5 x 3 tokens at 5 x 150k takes ~210-330 ms (9-14 t/s per slot).
- **The greedy bench flatters speculative decoding.** `moe_cache_bench.py` sent temperature 0 / top_k 1: the outputs loop, and
  the ngram drafter had slots at 742 of 742 drafts accepted (mean run 30). Claude Code's requests run at temperature 1.0 / top_p
  0.95 / top_k 20. `--sampling agent` (`SAMPLING=agent` in `knob_bench.sh`) sends those; `step_times.py` now prints the draft
  acceptance and the round-2 aggregate.
- **Agent sampling, 5 x 150k** (`data/bench/d1212/s1`, round 2 aggregate / accepted / slowest..fastest slot): MTP 2 + ngram-mod 48
  (the profile) 42.4 t/s / 70 % / 10.0..26.3; ngram max 16 41.1 / 73 % / 10.0..23.4; MTP 3 36.2 / 74 % / 8.6..13.7; MTP alone
  33.1 / 69 % / 7.7..9.7; DFlash2 Inco AI (long-context fine-tune, `D:/.models/qwen4-35B/dflash2-incoai`, Q8_0, n_max 4) 35.5 /
  28 % / 8.3..10.0 with prefill +9 % (no MTP context to fill), VRAM -440 MiB, RAM -2.5 GB; DFlash2 RadixArk (Q8_0, n_max 4) 19.0 /
  26 % / 4.1..5.5. The local 106 MB `dflash2/` file is not the 411 MiB RadixArk Q8_0 (stripped or incomplete): not used.
- **Drift over hours:** the same `base` gave 42.4 t/s first and 22.9 last (the 15-token step 215 -> 280 ms, GPU load 78 -> 71 %,
  CPU 0.38 -> 0.45 s/token, battery 53 -> 34 % on AC in quiet mode; p5 drifted the same way, 42.7 -> 27.4). Round-2 numbers of
  runs hours apart do not compare; candidates are now run next to a `base` (ABAB).
- **Power:** quiet mode enforces 45 W on the GPU (not 70), it sits at the cap (throttle reason SW power cap) at 1.1-1.3 GHz of
  3.09 GHz. GPU-bound parts (prefill, attention, experts in VRAM) should gain most at full power.
- Live check (Claude Code x 5 through the proxy, ~22k contexts, 25 / 20 / 20 min dungeon / physics / research): every agent hit
  the time limit with partial work; generation 4-9 t/s per request (median 4.7). Turn 2 kept only ~64 % of the slot cache because
  Claude Code's MCP servers connect after the first request (26 -> 60 tools); from turn 3 the cache keeps 98-99.5 %.
- **Winner, now the Qwen4 profile (2026-12-12): `spec_type draft-dflash2,ngram-mod`, `draft_model` = the Inco AI DFlash2 Q8_0,
  `draft_n 3`** (was `draft-mtp,ngram-mod`, `draft_n 2`). Interleaved with `base` (`data/bench/d1212/s2`, agent sampling, 5 x
  150k): round 2 27.3 t/s vs 24.6 (the two neighbouring `base` runs) = +11 %, prefill 601 vs 554 = +8.5 %, median slot 8.3 vs
  5.7 t/s, slowest..fastest 6.0..15.7 vs 5.1..24.8, VRAM 10,973 vs 11,349 MiB, RAM 28.3 vs 30.0 GB, CPU 0.33 vs 0.44 s per
  generated token, 9.96 vs 10.75 Wh. `draft_n 4` with ngram: 26.7 t/s (+2 %), the rest about the same. A DFlash draft replaces
  MTP (one draft context per server). settings.json was backed up to `data/settings.json.bak-20261212-dflash`.
- **Each group builds alone (CUDA, 2026-12-12): all seven pass** after three fixes in `0003`, which had only ever built with the
  others: its host buffer release reads `0007`'s registered-buffer table (now behind `GGML_CUDA_HOST_REGISTERED_TABLE`, defined by
  `0007`; without it nothing is registered, so nothing is released), it carried one of `0004`'s pool-trace log lines (removed),
  and it called `ggml_cuda_tensor_is_mapped`, defined by `0002` (`0002` now defines `GGML_CUDA_HAS_MAPPED_BUFT` in `common.cuh`;
  `0003` alone falls back to "not mapped", there being no mapped buffer type without `0002`).

Old `0006` (QSA through K/V row lists) left the series: upstream merged it in b13186 as `ggml_internal_top_k_rows`; the chunked
indexer path of `0003` calls upstream's `qsa_top_k_rows`. Rebase conflicts with b13186: the scheduler's split inputs became structs
(`0002`'s early CPU inputs keep the input index for `ggml_backend_sched_split_input_copy`), upstream fused the hc weights (BF16)
and added a `merged` hc_post test that covers the old `gated=2` case, `sched_copy_experts` now bails on `n_copies > 1`.
The sections below keep the old numbering of the measurements.

Previous base b13119 (rebased 2026-12-09 from b13043, 76 upstream commits: GDN conv state /
prologue fusion, MMQ stream-k tile order, sparse FA decode for a q8_0 cache. Two textual conflicts, both kept on both sides:
`fusion.cu` (upstream's GDN fusions next to our `scale_view_silu` in `0002`) and `test-backend-ops.cpp` (upstream's F8_E4M3 kv_rows
cases next to our chunked-conversion cases in `0008`); `quants-x4.inc` regenerates identical.)
Measured on b13043 the same day, not kept: (1) router lookahead (layer L+1's router on layer L's input, predicted experts moved into
slots ahead): 37.2 vs 37.6 and 62.1 vs 62.5 t/s generation (off / 4), no gain; (2) no host wait before the expert copy callback of a
prompt batch: the wait only moved to the next host sync, prompt steps 795 -> 770 ms, within noise. A prompt batch at 30k depth is
device bound (~770 ms of device work per 2048 tokens; ~6.7 GB of expert uploads per batch overlap it on PCIe 5 x16). A larger slot
pool does not fit: 5952 MiB peaks at 11,001 MiB at 5 x 150k (vs 9,923 at 5 x 8k), 6900 MiB passed the 11,650 limit.
`0010` (2026-12-10): nine standalone CUDA kernel commits from the qwen4-5090-stack fork (potto007/llama.cpp, issue
ggml-org/llama.cpp#34126; none upstream), plus an MSVC fix (C2719, the 128-byte aligned radix top-k state goes by reference).
test-backend-ops: TOP_K 534, ARGMAX, ARGSORT, MUL_MAT 2883, MUL_MAT_ID 1518, FLASH_ATTN_EXT 4735 pass. Kernel times vs b13119:
TOP_K on many rows 45-90% faster (e.g. [1000,64] k=16 148.7 -> 14.4 us, [1024,8192] k=32 717 -> 470 us), single-row [1000] k=4
+16%; ARGMAX unchanged. Left out: five commits that depend on fork commits in files of `0001`-`0008` (mmvf reduce, mmq-few
clusters and wide Q8_0, device buffer copy kernel, PDL in fattn/concat/mmvf) and the swiglu q8_1 write (needs the fork's q8_1
registry). The fork's QSA work is a port of the same upstream design as `0006` (#33007, merged upstream 2026-12-10): after the
next rebase `0006` leaves and the fork's QSA speed commits can go on upstream's code.
**Fix in `0002` (2026-12-10): b13119 crashed at warmup** (`unspecified launch failure` in the SET_ROWS of `cache_idx_k_l7`,
the K index input held float data). Cause: `0002`'s stable layout rounds every allocation to 256 KiB
(`ggml_gallocr_layout_size`), but `ggml_gallocr_free_extra_space` freed a reused parent's tail from the unrounded node size. The
node's own free later releases its rounded size, so part of the tail was freed twice and handed to two tensors (`hc_gate-3` landed
on the `attn_inp_k_idxs` copy). Dead code until upstream #34030 (b13119, "ggml-alloc: reuse view parents in place") made a smaller
view at offset 0 (e.g. `attn_pregate`, a view of the q+gate matmul) reuse its parent; which run crashed depended on the layout
(top-k MoE fusion alloc deps on or off moved it). `free_extra_space` now uses the layout sizes. Not a reason to disable fusion.
`0011` (2026-12-11, ideas from a source review of Strata / PolyStrata / Basalt / FreeToken / Betelgeuse; every part off unless
switched on, and the tray (`llamacpp/config.py` `PATCHED_ENV_KNOBS`) turns the model page's settings into these variables only while
the patch is enabled): **doorbell** (`LLAMA_MOE_DOORBELL=1`, EXPERIMENTAL; measured no gain and removed 2026-12-16, see the catalogue's Tried and rejected): a hybrid MoE generated
batch runs as one device graph. `GGML_OP_MOE_DOORBELL` (one CUDA block, `ggml-cuda/moe-doorbell.cuh`) copies the layer input, ids
and router weights into a mailbox in mapped host memory and bumps a sequence word; a poller thread in `llama_moe_hybrid` runs
`route()` and the fused CPU kernels on its own spin-then-park pool and sets the done word; `GGML_OP_MOE_DOORBELL_WAIT` adds the answer
after the device's own experts. One layer is in flight at a time, so one mailbox serves all. `graph_compute` queries the stream
once after launching a graph that rings (WDDM may otherwise hold the work back); the wait gives up after 1.5 s (below the 2 s TDR),
sets an error word and llama.log says the output was wrong. Not with `--moe-hybrid-dedup` (route may wait for the device there).
**Index**: `LLAMA_KV_INDEX_VRAM=pooled|full` with `--kv-host` (the idx cache was built with the tag `idx_` but never
`is_indexer`, so under `--kv-host` it lived in mapped RAM; the line above is about the DSA cache): the gather of every pooled key
measured 2.75 ms per layer from RAM, 0.66 ms from VRAM (5 x 150k). `pooled` adds a device tensor holding only the pooled half
(`kv_layer::k_aux`); a restore or a seq edit stales the pools, so they are re-pooled into it. `LLAMA_INDEXER_INPLACE=1`:
`ggml_lightning_indexer_rows` scores the keys through `pool_cells`, no f32 copy. **Rebalance**: `LLAMA_MOE_SWAP_DECAY / FLOOR /
MARGIN / RATIO / STEPS` exposed the constants (0.7 / 2.0 / 1.5 / off / by tokens; removed 2026-12-16, the defaults stay as constants). With 5 slots `swap_every 4` (tokens) meant a
rebalance every step, decaying the scores by 0.7 each time. **`--spec-adaptive joint`**: cost mode with acceptance per sequence and
the draft rows of a step handed out greedily across sequences (Basalt). Not done: a grouped expert kernel (the second read of an
expert in one step mostly hits L2) and GPU reads of missed experts from RAM (would pin ~16 GB).

Earlier base b13043 (rebased 2026-12-07 from b12973: upstream took over the skip of expert id -1
in MUL_MAT_ID / ADD_ID (#33618) and the SIGMOID -> SCALE -> DSV4_HC_POST fusion (#33707), so those parts left `0001` / `0002`; the
build script now counts a run whose only step is "Provisioning UI assets" as up to date, a step that runs on every build since then.
**Cleanup 2026-12-08** (audit: nothing of ours is merged upstream as such): our own CUDA layer for expert id -1 (`mm_ids_fix_neg`,
`ggml_set_skip_neg`, the fusion guards) left `0001`, upstream #33618 skips -1 in every MUL_MAT_ID path itself; the hybrid's "hit
poke" in the scheduler runs only with early CPU inputs; the resident K/V pool left `0007`; five LMCache flags that set nothing
(blend / compress / async save) left `0003`.
b12973 was rebased 2026-12-04 from b12891 for Qwen4, upstream #33626: arch `qwen4exp`,
`--shard` / `--ple`, `--lazy-mode`; only `mmvq.cu` conflicted, where upstream's Pascal DP4A table and our Blackwell table are both kept).
The series is nine patches (`patches/llama.cpp/series.json`; `0007` is described under 2026-12-05 below, `0008` - `0009` under 2026-12-07). Added at b12973: `0001` qwen4exp hooks (shared expert overlaps the CPU
experts; the layer skip spares the per-layer-embedding layers and the last one); `0002` SIGMOID -> SCALE -> DSV4_HC_POST as one kernel
(Qwen4 GGUFs ship a merged `hc_*_down_inject` weight; upstream b13043 fuses that shape itself, so this part is gone); `0004` CPU MUL_MAT_ID
kernels: a leaner IQ4_XS row kernel (+16% on one P-core) and generated four-row Q4_0 / Q4_1 / Q5_0 (`arch/x86/quants-x4.inc`, written by
`tools/gen_vec_dot_x4.py`: run it again after a rebase), all bit-identical (`tests/test-vec-dot-x4.cpp`, `--bench [threads]`),
`GGML_CPU_VEC_DOT_X4=0` = off; **the four-row Q4_K / Q5_K kernels were removed, measured 13-29% slower than single-row** (the single-row
kernels are bound by instructions per weight, so more rows per call only adds register pressure: time a kernel pinned to a P-core and
with 8 threads before keeping it); `0006` upstream draft #33007 (Qwen4 sparse attention reads the selected K/V cells through row lists;
on only with a unified KV cache or a single slot, so keep `kv_unified` on a multi-slot Qwen4 profile; leaves when upstream merges it).
The five area patches:
`0001` MoE hybrid + head subset (+ `--moe-hybrid-fill-spec`), `0002` CUDA graph per batch size + MMVQ sm_120 rows + vec-FA GQA head packing +
`GGML_CUDA_DISABLE_VMM` + opt-in async decode, `0003` LMCache + tool checkpoints + defer_loading, `0004` fast load + CPU kernels, `0005`
speculative decoding: `--spec-adaptive none|accept|cost` (accept = MTP length +1/-1 by acceptance; cost = length with the most expected
tokens per second from per-position acceptance and measured verify-batch times, which makes it expert-aware on a CPU-offloaded MoE) and the
`ngram-suffix` drafter (SuffixDecoding: request + history of earlier outputs, `--spec-suffix-*`), unit test `tests/test-spec-adaptive.cpp`.
**2026-12-04 (speculative decoding next to the hybrid):** `0002` CUDA graphs are keyed by the shape of the first and last node (the old key
collided across batch sizes on MoE expert outputs) and `ggml_backend_sched_set_stable_layout` gives every rebuilt batch of <= 64 tokens a
layout of its own (sizes in 256 KiB steps), so the verify batches of varying draft lengths stop re-capturing (13% captured / 27-39% run
directly -> 1.4-1.9% / 3-4%). `0005` the `cost` mode caps model drafters only (it had cut n-gram drafts to 3). The draft context inherits
the main ubatch: set `spec_draft_n_ubatch` small (256) or MTP costs a 2,100 MiB compute buffer at ubatch 2048. Qwen4-35B profile: MTP
depth 2 + ngram-mod (code +45%, prose/deep +10%, edit equal, prefill -13% against n-gram only); depth 1 / 3, p_min 0.5 / 0.75, a q8_0
draft KV and both adaptive modes were worse. Decode is CPU-bound on the missed experts: other processes on the P-cores halve it.
**2026-12-05 (`0007` slot lending + K/V cache in RAM; both off by default, both bit-exact: same greedy hash as without them at
`moe_hybrid_swap_every=1000000`):** `--moe-hybrid-lend` (`moe_hybrid_lend`, tray "Lend Slots to Prompts"): the scheduler's CUDA compute
buffer is a view into the hybrid's slot buffer (`ggml_backend_buffer_new_view` + `ggml_backend_sched_set_external_buffer`), laid out
`[tables + fixed banks][small scratch][lendable banks of the last layers]`; a prompt batch takes the banks its layout reaches
(`lend_mark`) and they are refilled after (`lend_refill`); the draft / MTP context computes in the same memory
(`llama_moe_hybrid_share_arena`), so neither context owns a compute buffer. `--kv-host` (`kv_host`, tray "KV Cache in RAM"): K/V
tensors live in pinned host memory mapped into the device (a CUDA buffer type reached with
`ggml_backend_reg_get_proc_address(reg, "ggml_backend_dev_mapped_host_buffer_type")`; the DSA indexer cache stays in VRAM, the Qwen4 one moves too unless
`0011`'s LLAMA_KV_INDEX_VRAM keeps it on the device). A kernel
reads mapped memory at 25-40 GB/s in 16-byte words and ~3 GB/s byte by byte, so flash attention stages what it reads in device memory
first (the listed rows packed when the list is at most half the cache, else one copy of the prefix into a grow-only buffer capped at
320 MiB per tensor, else in place) and SET_ROWS builds rows in device scratch and scatters them with wide stores; the q4_0 -> f16
conversion converts only the listed rows (it converted the whole cache on every MTP verify batch). `print_timing` logs
`moe hybrid = X of the selected experts on the GPU` (`llama_moe_hybrid_stats`). Measured (weak charger, one session, 200k context,
MTP depth 2): 3,520 MiB slots without either = 61-75% hits, 87 tok/s average, peak 11,127 MiB; both on with 6,800-7,300 MiB slots =
87-92% hits, 114-120 tok/s, same peak. 500k context loads and runs (5,500 MiB slots, 96 tok/s, 25.8 GB server RAM). Cost: with
~100k tokens in the cache decode is ~20% slower than K/V in VRAM at equal slots (the per-token row gather crosses PCIe; a resident-row
cache would remove it, not done). MTP depth 3 / 4 and a q4_0 draft cache were worse again at the larger slots. The gate's calibration
key carries `|lend` / `|kvhost`, and with either on an unmeasured setup may grow the slots up to the configured size from the server's
dry-run plan. **MSVC trap:** the linker folds identical functions (ICF), so a buffer type must not be identified by a `get_name`
pointer; `ggml_backend_buft_is_cuda_mapped` compares `alloc_buffer`. Tray: a row's help text now spans the row under the
label | control line instead of wrapping inside the 280 px label column (`qt_sections._row`).
**Same day, second pass (ideas from Basalt, a Strata fork):** `--moe-hybrid-prompt-seed N` (`moe_hybrid_prompt_seed`, tray "Prompt
Weight"): after the rebalance of a prompt each layer's routing counts are scaled down to what N tokens select. A 135k-token prompt
left counts so large that generated tokens could not re-rank the slots for ~150 tokens: 3 prompts after a full 135k prefill went
133 / 34 / 37 tok/s (hits 91 / 74 / 82%) -> 114 / 95 / 123 (92 / 90 / 92%) with N = 64. Exact (placement only). With the larger slots
the rebalance wants to run more often: `moe_hybrid_swap_every` 4 / `swap_max` 48 gave 94 / 93 / 95 / 93% hits where 8 / 32 gave
93 / 92 / 85 / 74% (2 / 64 and 4 / 96 were worse, fill-on-miss 8 much worse). Profile now: 6,800 MiB slots, lend, kv_host, seed 64,
swap 4 / 48, MTP depth 2; installed profile after a 135k prefill: 155 / 125 / 87 tok/s, prefill 1,200 tok/s, peak 10,873 MiB.
**Resident K/V pool, tried and removed 2026-12-08** (was `ggml-cuda/kv-pool.cu`, `GGML_CUDA_KV_POOL=1`; in git history before the
cleanup commit): device row slots for K/V in RAM, exact but not faster (GPU-bound decode at 135k 217-229 tok/s with it, 220-223
without, ~250 MiB). Two things it uncovered stay fixed: SET_ROWS on a mapped tensor with 8-byte-aligned rows (the Qwen4 indexer
keys, 144 B) takes the wide-store path, and upstream's ROPE + VIEW + SET_ROWS fusion writes an f16 cache directly.
**Benchmarks here are not deterministic run to run** (the slots are refilled and rebalanced on a timing that varies, and CPU-computed
experts round differently from GPU ones), so two output hashes differing proves nothing: compare hit rates, and time the GPU side
with `--set moe_hybrid_gpu_only=true`. `moe_cache_bench.py --cache-prompt` keeps the cached prefix between prompts (one long prefill,
then decode at that context). Looked at and not taken from Basalt: int8 K/V (lossy, larger than our q4_0), elastic K/V in VRAM (moot
with K/V in RAM), next-layer router warm-up and the cumulative draft rule (our foresight and `--spec-adaptive` equivalents measured
slower here).
**Same day, third pass (own ideas, judged by hit rate on a real 123k-token prompt: README + docs + source as the filler, chat turns):**
kept: `--moe-hybrid-prompt-all` (`moe_hybrid_prompt_all`, tray "Refill All Slots After a Prompt"): the rebalance after a prompt may
change every slot, where it changed only the colder half of each layer's slots and 2,048 experts at most (the rest followed at
`swap_max` per `swap_every` tokens); hits 87.8 / 86.7 / 88.1 / 87.0% -> 88.4 / 88.5 / 90.3 / 88.0%, exact. `LLAMA_MOE_HYBRID_LEND_TRACE=1`
logs every loan and refill of slot memory. **Tried and removed (no gain, so not in the series):** slots per layer shared out by
long-run routing (67..133 slots instead of 101 each: same hits), a half-life on the prompt's routing counts (2048 .. 32768 tokens:
noise, and nothing on top of prompt-all), routing counts kept per phase of the output (`<think>` / answer / tool call markers:
87.3% against 87.4%). Not built, by arithmetic: K/V writes of a prompt batch are ~50 MB against 1.7 s (0.3%), so one copy per
batch cannot be the 10% prefill cost of K/V in RAM; the QSA index is 1,584 B per cell (302 MiB at 200k, 755 MiB at 500k) and only
its raw-key half could leave VRAM without a PCIe read per token, 151 MiB at 200k where more slots measured no gain. The same
configuration gives the same output hash run to run; two configurations differ because CPU and GPU experts round differently, so
texts drift apart and only the first replies compare. **Bench:** `moe_cache_bench.py --pad-file F [--pad-chars N]` (real text as
the long prompt: the one repeated sentence of `--pad` routes to the same experts all along and hides prompt effects), `--chat`
(chat turns, thinking + answer), and Remember Slots there needs an explicit `moe_hybrid_state` path (the bench's settings live in
a temp folder). **500k:** profile `qwen4-35b-a3b-500k` (same GGUF, `ctx_size` 500000, `moe_hybrid_mib` 5500: peak 10,025 MiB,
25.8 GB RAM, 89-90% hits on short prompts). Raising `ctx_size` alone on the 200k profile does not load: the gate has no peak for
the new context, grows the slots to the 6,800 MiB ceiling from the dry-run plan, and the server exits. **Power:** on a weak charger
the GPU sat at ~44 W and decode fell from ~300 to 40-60 tok/s inside one run at unchanged hit rates: compare hit rates, not speeds,
unless `nvidia-smi` shows 130+ W.
**2026-12-06 (three conversations, smaller file):** three Claude Code conversations in the 3 slots overflowed the unified 200k
cache (`Context size has been exceeded` -> 502 -> the client retried from zero), so the profile is `ctx_size` 600000 shared by
3 slots (200k each when all are full), 5,000 MiB slots, `kv_unified` on, ubatch 2048, batch 4096. Micro-batch 4096 does not fit
there (plan 15.5 GB, 3072 = 12.6 GB); batch 8192 costs no VRAM and read no faster than 4096. The model file is now
`Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS` (experts 11.7 GiB against 16.8): same session, short prompts, 93-96% hits against 80-90%, peak
10,109 against 10,487 MiB, 23.5 against 28.0 GB RAM, load 14.6 against 28.8 s. Its part 1 ships without the lookup table
(`per_layer_token_embd`, the one tensor of part 2), so `D:\.models\35B-IQ3` holds hard links: its part 1 and the IQ4 file's part
2 under the matching name. Measured full (3 slots x 193k tokens of real text, weak charger, GPU at 46 W): no error, peak
10,671 MiB, 29.3 GB RAM, cold prefill 840-945 tok/s per slot one after another (11 minutes for all three), decode 7-25 tok/s
per slot and 24 tok/s combined; one slot alone at 193k: prefill 1,095 tok/s, decode 24-31 tok/s on text the n-gram drafter
does not know (87 when it does) at 88-92% hits. So at that depth and power the GPU side is the limit, not the experts, and
three slots share one throughput. `moe_cache_bench.py --slots N --pad-tokens T` is that test (N conversations at once, each
with its own filler). **Tray quit crash:** the Qt thread returned after its loop, the interpreter dropped the application and
its widgets in any order (access violation in Qt6Gui.dll, in the middle of the shutdown); the thread now parks and `main`
leaves with `os._exit(0)` after a clean shutdown while the tray thread is alive (log line `Telecode stopped.`).
**2026-12-07 (`0008`, memory with several slots; every option off by default):** the pooled index reserved its graph once per
sequence although the unified cache is shared (`--kv-index-unshared`, `kv_index_unshared`, tray "Index Memory by Cache Size": plan at
600k 10,395 -> 9,436 MiB for 3 slots, 12,248 -> ~9,500 for 4). The worst prompt graph is not the full index: it grows with the pools
the batch's sequences hold and drops 1.2 GB just before full (1,575 MiB at 1k pools, 3,280 at 144k, 2,107 at all 150k), so the
lent memory is now sized by walking 48 fill levels at start (~0.5 s; without it a second round at 3 x 190k failed with "layout does
not fit the external buffer"). Generation batches above 8 tokens per slot share a cell list per 8 tokens, a layout ~1 GB larger
than per-token lists (27 tokens: 1,190 vs 201 MiB): `--kv-rows-per-token 258` (`kv_rows_per_token`) cut the generated-batch
reserve 1,466 -> 558 MiB; why the shared form lays out larger is not known. Long answers at depth grew the CUDA temporary pool
200 -> 1,199 MiB (each outgrown attention buffer stays cached): `cuda_pool_trim_mib` -> `GGML_CUDA_POOL_TRIM_MIB`. Together at
3 x 190k, 400-token answers: peak 11,447 -> 10,028 MiB. Speed of per-token lists and of the trim (each trim re-captures CUDA
graphs) is unmeasured (GPU at 60-80 W that day). Diagnostics in 0008: `LLAMA_SERVER_STEP_TRACE=1` (per decode step: tokens, slots,
draft / target / draft-context ms), `GGML_CUDA_OP_PROFILE=1|2` with `GGML_CUDA_DISABLE_GRAPHS=1` (time per op, 2 = per shape),
`GGML_CUDA_POOL_TRACE=1`. Seen and open: a slot generating while another reads a 190k prompt runs at 1-2 tok/s; the MTP context
re-reads every prompt in 256-token batches; its K/V is f16 (1,172 MiB RAM at 600k). Full-power numbers (IQ3, 600k / 3 slots,
5,000 MiB slots): short prompts 333 tok/s one slot, ~215 total for three; at 193k prefill 1,601 tok/s, decode 38-129.
`0009` `--prompt-defer-steps N` (`prompt_defer_steps`, tray "Generation Steps between Prompt Chunks", per model, 0 = off): while
slots generate, another slot's prompt chunk joins the batch only every N+1 steps, for the 1-2 tok/s above. Measured
(GPU ~81 W, compare within that session): decode while another slot reads 193k went 20.9 -> 33.3 tok/s with N = 8, that prompt
1,685 -> 1,654 tok/s; profile value 8.
**Tried and removed 2026-12-07: a 2-bit `q2_1` V cache type** (layout of upstream PR 33243, 2.5 bits per value against
4.5 for q4_0). Text stayed fluent but token probabilities moved far beyond run-to-run noise (mean top-token probability
0.634 -> 0.432; at 60k leads of 0.08-0.16 flipped where noise flips 0.004-0.05), and with `kv_host` it saves only RAM (~735 MiB
at 600k), not VRAM: not worth ~20 touched files and a new ggml type id on every rebase. It lives in git history (3401f3a).
CUDA note from it: ggml-cuda builds with -use_fast_math, so an exact quantizer needs `__fdiv_rn` / `__frcp_rn`.
**2026-12-07 session results** (installed profile on both Qwen4 profiles: `kv_index_unshared`, `kv_rows_per_token` 258,
`cuda_pool_trim_mib` 32, `prompt_defer_steps` 8): 3 x 190k peak 9,565 MiB (was 10,028), 27.4 GB RAM; 800k / 4 slots peak 10,145 MiB,
30.2 GB RAM; 5 slots plan 9,260 MiB VRAM but need ~32 GB free RAM. Rebase trap: upstream #33698 calls `moe_cache->upload_experts` in
the expert copy loop, which the hybrid reaches without a MoE cache (access violation on the first prompt): guarded in `0001`.
Profiled a 193k prefill (`GGML_CUDA_OP_PROFILE`): 79 of 124 s in GPU ops (attention + indexer + top-k ~23 s, expert matmuls ~24 s),
so layer-major prompt reading could save ~10% at most: not built. `spec_draft_n_ubatch` 1024 read prompts no faster and took
+400 MiB: keep 256. Second pass the same day (GPU heat-limited to 72-88 W at 85 C, so within-session only): slots 6,200 vs
5,000 MiB = short prompts +5% (86-88 vs 81-84 tok/s), 3 x 190k peak 10,493 MiB at 5,800 and 10,865 at 6,200 with equal speed;
the 600k profile's slot ceiling is now 5,800 (6,200 leaves ~300 MiB under the WDDM budget). 3 x 60k, two rounds each:
per-token lists off and pool trim off were within the spread of repeats (49-55 tok/s for all three) while lists off took
~900 MiB more: both stay on.
**2026-12-08 `--image-min-tokens 1024`** (the server warns that Qwen-VL grounding needs it): `tools/ocr_bench.py --thinking
--levels hard,very_hard,extreme,page`, 32 images: exact 13 / 32 both ways, mean character error 0.032 -> 0.064, 10 -> 25 s per image;
full pages improved (CER 0.009 -> 0.001), small hard images got worse (blown up to 1,024 tokens). Left unset; the warning is about
bounding-box grounding, which nothing here uses.
At b12891 upstream took over the Inkling 2 elementwise fusions (`ggml-cuda/fusion.cu`: l2_clip / situ / loop_ctrl / short_conv), so our
SITU / clip / control / conv fusions (`fused-elementwise.cu`) were dropped; fusion checks moved to `fusion.cu`. **Rule: whatever upstream merges leaves the series at the next rebase.** Patches are regenerated per patch from tree
objects with `--full-index` (rebase in a scratch worktree, `git apply --3way`, `--reject` where the preimage blobs are missing).
History before b12891 (rebased 2026-11-26 from b12723, which was rebased 2026-11-25 from b11923; every patch regenerated from per-patch commits
with `--full-index`, so the next rebase can 3-way merge). What landed upstream in between and left our patches: deferred tools +
`tool_reference` (#31256, most of 0001), the MoE MMQ tile list sized rows/J + n_expert (`mmq.cu`, our former `GGML_CUDA_MMQ_TILE_MAP`),
batched async reads for state saves (`ggml_backend_tensor_get_n`, our former save coalescing). Upstream's scheduler input prefetch
(#30966/#32100) runs except when our early CPU inputs (hybrid) are on, which copy those inputs themselves.
Current series: `0001-common-add-defer_loading-to-tool-definitions.patch` (ggml-org/llama.cpp#28179): upstream (#31256) passes
`defer_loading` and `tool_reference` through to the template; 0001 keeps the part upstream lacks: caps probes for templates that handle
either (GLM-5.x) and, for the others (Qwen), the server-side fallback (deferred tools filtered from the rendered prompt, references
expanded to JSON text) - without it the proxy's caps probe answers "unsupported" on Qwen. All-deferred is allowed only on templates that
handle the flag.

**Add-on series 0002-0004** (the Strata port, docs/strata-port.md; every flag is off by default and a stock build behaves as before):
`0002` ggml (mul_mat_id skips expert ids < 0 on CPU and CUDA, scheduler CPU overlap, `event_query`, batched copies), `0003` the
`--moe-cache-*` modes (CPU compute on a cache miss, promotion, prewarm, foresight, tail skip, PCIe share, rounds, prompt-batch CPU share),
`--moe-expert-reduce-*` (fewer experts per token, lossy), the adaptive speculative draft length and `--spec-draft-head-subset[-ids]`,
`0004` two open upstream PRs (#29509 draft KV out of checkpoints, #30449 4 GiB pinned host buffers) taken as they are proposed there.
**`0007` fast model load** (exact patch, Windows + CUDA, on by default): `llama_fast_read` (new public `include/llama-fast-read.h`) reads the weights
with parallel FILE_FLAG_NO_BUFFERING workers (nothing left in the file cache, so unload frees all RAM), used by `load_all_data` (host + CUDA device
buffers) and the mtmd projector; mlock no longer VirtualLocks CUDA_Host memory (already pinned: that was ~10 s per 19 GB); large CUDA host buffers
are VirtualAlloc + parallel page touch + cudaHostRegister. 35B 34 s -> ~11 s, 27B ~5.5 s (D: Micron 2450, ~2.6 GiB/s = the drive). One warning-level
line per file (`read X GiB ... MiB/s, N readers x M MiB`) is what telecode parses. Env: LLAMA_FAST_READ=0 / _THREADS / _CHUNK_MB, set per model from
`llamacpp.models.<m>.{fast_load, load_readers, load_chunk_mb}` (0 = llama-server tunes readers while loading, 32 MiB). `llamacpp/load_bench.py`
(tray model page -> Model Load -> Benchmark & tune, or `python -m llamacpp.load_bench MODEL --apply`) loads the model for real per candidate
(2/4/8 readers x 16/32/64 MiB, top 2 again) and stores the best: a file-only stand-in mispredicted the loader, so only real loads are used.
Results + the last real load per model: `data/load-bench.json`. The patch is generated as an exact diff against the 0001-0006 tree (it shares
`ggml-cuda.cu` / `src/CMakeLists.txt` with 0002, which regen keeps clean because exact patches are reversed first).
**2026-11-24 additions** (ideas from inferzero / FreeToken; every one off by default, no extra VRAM; [docs/moe-hybrid.md](docs/moe-hybrid.md) section 8):
in 0002 `--moe-hybrid-fill` (missed experts enter the slots at once, score-admitted), `--moe-hybrid-prompt-max` (short prompts run hybrid,
exact), `--moe-hybrid-prefetch` (second CUDA stream copies the next expert tensor; staging taken from the slot memory), `--moe-hybrid-fused-cpu`
(`src/llama-moe-hybrid-cpu.h`, tested by `tests/test-moe-hybrid-fused.cpp`), `--moe-hybrid-state` (tray "Remember Slots" ->
`data/moe-hybrid/<model>.state`), hit-rate log lines and `LLAMA_MOE_HYBRID_DUMP` for
`tools/moe_route_sim.py`; **`0009`** `--ctx-checkpoint-tool-call` (setting `llamacpp.ctx_checkpoint_tool_call`, tray card "Agent Turn
Checkpoints"): a checkpoint while generating, before `</think>` and the first tool call, so agent turns on Qwen3.x stop re-processing the reply.
**`0010`-`0013` (2026-11-25, ideas from PolyStrata, every one checked exact or off by default):** `0010` MMVQ table for consumer
Blackwell (sm_120): upstream b12723 narrowed the GB10 table to DGX Spark, which made IQ2_S / IQ3_S decode 15-17% slower here (27B -13%);
generic table + two rows per block for those two types (K quants keep upstream's faster generic warps). `0011` vec flash attention packs
the query heads of a K/V head into one block for single-token decode with a q4_0 / q8_0 cache (each row dequantized once instead of per
head): 2.0-2.3x on the 27B attention at 32k-96k, `GGML_CUDA_FATTN_VEC_PACK=0` = off, 48 new test-backend-ops cases. `0012`
`--moe-hybrid-cache-bias F` (setting `moe_hybrid_cache_bias`, tray "Prefer GPU Experts", lossy, 0 = off): generated tokens prefer the
experts in the GPU slots (+F on their router logit for the choice only). `0013` AVX2 four-row Q4_K / Q5_K dot products in CPU
MUL_MAT_ID (bit-identical; the hybrid's CPU experts are plain host tensors, which repack does not cover). Not done: PolyStrata's
layer-major prompt reading (a decode-loop rewrite); a larger ubatch is the cheap stand-in to measure.
**`0008` VMM switch** (exact, off unless `GGML_CUDA_DISABLE_VMM=1`, which `llamacpp/config.extra_env` sets on Windows): WDDM gives a
process a video-memory budget below the card's free memory (DXGI QueryVideoMemoryInfo: 11,176 of 11,944 MiB here); the VMM pool's
`cuMemSetAccess` returns NOT_READY ("device not ready", the server aborts) once the process is over it, `cudaMalloc` does not. The 27B at
100k context loads at 11,333 MiB and needs ~300 MiB of pool on its first prompt batch, so every real prompt killed it. Same speed measured
on both pools. `nvidia-smi` free memory is not the limit on Windows: the DXGI budget is.

**2026-12-08 IQ3_S CPU row kernel (`0004`).** The GSQ-RCO IQ3_XXS file keeps most expert layers in IQ3_S (down 30 of 41, gate/up 18),
which ran on upstream's single-row AVX2 kernel: 16 grid lookups per 64 weights through a vector stored to memory and read back, then
8-way `pinsrd` chains. The new row kernel builds the 9-bit indices in scalar registers from qs / qh, joins grid entries in 64-bit pairs
(4 inserts per 8 entries) and builds the 8 scales once per block; lanes and the float step are the single-row kernel's, so results are
bit-identical (test-vec-dot-x4: 144 cases, 0 different). MUL_MAT_ID call (8 experts of 2048 -> 512): one P-core 1,132-1,140 -> 757-762 us;
8 threads on the P-cores (c03c03), six rounds alternating: 102.5-104.3 -> 96.2-105.2 us (medians ~103.5 -> ~100; one 137 us outlier
without it). A `vpgatherdd` variant was slower than upstream (1,221 us on one core), as upstream's comment found on Zen 4. Not
measured in a model run yet. Nothing else in the series covers this file's other expert types (IQ2_S / IQ2_XS / IQ2_XXS / IQ3_XXS /
IQ1_M); IQ2_S (13 gate/up layers) would be the next candidate.

**2026-12-08 LMCache with a draft context, LMCache with an mmproj, exact skip settings (`0003`, `0001`).** `0003`: an LMCache entry
and each of its checkpoints now also carry the draft context's sequence state and the speculative decoder's state
(`common_speculative_get_state`: MTP's pending hidden row), so a server with MTP / draft-* / a draft model saves and restores
conversations; disk format `LMC3` (header: tokens, state, draft, spec sizes; per checkpoint target, draft and spec blobs), `LMC2` still
loads, an entry restores only into a server of the same kind (with or without a draft). The gate also used `has_mtmd`, which is true for
every slot once `--mmproj` is loaded, so LMCache was off on every vision model; it now checks the prompt for media chunks
(`server_tokens::has_media()`), and a restored slot keeps `has_mtmd`. `argv` no longer leaves `--lmcache` out with a draft context.
`0001`: the hybrid forced `skip_weight >= 0.06` and `tail_skip <= 3` on every generation batch of more than one token row (MTP verify,
several slots: a Strata "parallel throttle" carry-over), so `--moe-hybrid-skip-weight 0` was lossy on exactly those batches; the
configured values now hold for all generation batches (prompt batches never skip); speed not measured yet (both skip options were removed 2026-12-16: the hybrid is always exact). `server_tokens::get_tokens()` asserted `!has_mtmd`; it now asserts that the list holds no media chunk, which is what it needs. Measured (one slot, 64k context, A 14.9k tokens, B 15.1k evicts it, then A + a follow-up): restored with its MTP state, 140 tokens read instead of ~15k (2.2 s instead of ~10 s), draft acceptance 0.79 on the restored turn; an entry is 171 MiB + 37 MiB draft at 15k tokens (~2.5 KiB per token for the draft), 361 MB on disk with its checkpoints; after a restart the disk entry restored (4 tokens read).

**2026-12-08 generation hint, short prompt tails (`0007`, `0009`).** `llama_moe_hybrid_set_generation(ctx, bool)`: the server marks a
decode that holds only generated tokens (sampled + drafts), and the hybrid never takes such a batch for a prompt; before, two slots'
n-gram drafts (49 tokens each) made a step of 65-104 tokens that triggered a rebalance of every slot (10 of 612 generation steps in a
5-slot run, ~450 ms each against 46 ms). With MTP the output count cannot tell the two apart (MTP asks for outputs at every prompt
position), so the hint comes from the server. `--prompt-defer-steps` no longer defers a prompt whose remaining tokens plus the
generated ones fit in 64 (the 4-token chunks around checkpoints, short follow-ups). Measured old/new alternating, 5 x 8k, 8 rounds:
prompt 401/401 -> 416/424 tok/s, decode within noise (60/63 vs 58/53), hits 0.89 both, same peak; no regression.
Also measured that day: experts in pageable memory (`--no-host`) read prompts 40% slower (403 -> 245 tok/s): no-go for an
unpinned expert dedup; a q8_0 MTP draft cache took 1,350 MiB more VRAM and decoded 14% slower: f16 stays.

**2026-12-08 smaller prompt arena: chunked indexer, range mask (`0008`).** The memory a 2048-token prompt batch computes in decides
how many layers' expert slots are lent to it (`--moe-hybrid-lend`), and a lent layer needs its experts in RAM too. Two tensors
dominated it at 1M cells (250k pools): the indexer score `[n_pool, n_tokens]` f32 (1,954 MiB) and the pool mask input
`[n_pool, n_tokens]` f16 (977 MiB, built on the CPU and copied into the arena). The indexer now scores and picks in chunks of 256
tokens (`LLAMA_INDEXER_CHUNK`, 0 = off), each chunk's score freed before the next; the row lists are joined by group, so every token
picks as before. `ggml_lightning_indexer` also takes the mask as I32 `[2, n_tokens]`, one range of keys per token (CPU and the three
CUDA kernels; the dense f16 form still works), and Qwen4 passes its pool mask that way: a token's visible pools were always one
range of its sequence's pools. Measured (one slot, 1M, 29k prompt): arena 4,290 -> 3,523 (chunks) -> 2,770 MiB (range), lent layers
22 -> 17 -> 14; prompt 1,924 -> 1,931 tok/s; first-token top-8 logprobs within the run-to-run spread. What remains is mostly the
staging copies of the expert weights uploaded for a prompt batch (330 MiB per layer) and ~550 MiB of working tensors. Chunking the
re-pooling gather (488 MiB when all pools are new) did not lower the peak and was dropped.

**2026-12-08 experts once in memory, `--moe-hybrid-dedup` (`0008`).** Host memory held every expert of every layer although the
slots already hold a copy of the resident ones (5,952 MiB of slots: ~110 of 256 experts per layer). With the flag, each layer whose
slots are never lent (26 of 40 with the smaller arena) keeps only its experts outside the slots: at allocation they move to the
first rows of each host tensor in expert order, one spare row follows, and the pages after it go back to the OS
(`ggml_backend_cuda_host_buffer_release`: the registered host buffers are now a VirtualAlloc region, so pages inside it can be
decommitted and the rest re-registered; the tensor keeps its shape). A swap is an exchange on the device's stream: the evicted
expert is copied from its slot into a free row, then the new one from its row into the slot, whose row becomes free, so host memory
stays constant. With a copy stream (the prefetch's) a swap is done in two steps so the copy out never waits in front of a graph: the
evicted expert's slot is copied into a free row on the copy stream while the current graph runs (its slot still serves it), and at the
next batch the new expert goes in and the tables change; 4 spare rows per layer, one always kept for the immediate exchange. `route()`
hands the CPU branch rows instead of ids; the prompt copies (`sched_copy_experts`, which never falls back to a plain copy of a
compacted tensor) and the prefetch read through the row table; the CPU waits for an immediate exchange's copy only when it needs that
expert's row. Lent layers keep full copies (a lent layer reads all its experts from host memory). Needs pinned host experts (no mmap).
Measured (5 slots, 1M, 6 x 8k rounds, rebalance every 4 tokens, 3 alternating pairs, CPU / GPU sampled every second): server RAM
32.3 -> 28.6 GB; prompt 433 -> 435 tok/s, decode 41.3 -> 45.9, wall 59.9 -> 61.3 (single runs vary ~10%); llama-server CPU 20.7 ->
19.7% of 24 threads, GPU 79.9 -> 79.3 W average, utilization 52 -> 51%; first-token logprobs within the run-to-run spread. A first
version that copied the evicted expert out on the device's stream in front of the next graph was 3-5% slower. On in the profile.

**2026-12-08 chunked f16 conversion for QSA attention (`0008`, CUDA).** After the indexer fixes the prompt arena was still 2.6 GB,
almost all of it one reservation: FLASH_ATTN_EXT with kv_rows over a q4_0 cache converts K and V to f16 for the MMA / tile kernels,
and with 257 slices x 18,432 entries (more entries than the 1M cells) that conversion is the whole cache, 1,953 MiB of scratch. The
CUDA backend now runs such an op in chunks of slices (`GGML_CUDA_FA_CHUNK_ROWS` entries per chunk, default 147,456 = 8 slices; 0 =
off, the old whole conversion): per chunk the distinct rows are claimed on the GPU (atomics, no host sync), converted packed into a
chunk-sized f16 buffer after dst (from the staged copy when K/V are mapped host memory), and the chunk's lists are remapped to the
packed rows; the rows converted add up to about one whole conversion. `get_alloc_size` uses the same predicate (q4_0 / q8_0 K and V,
row layout, slice counts of q / dst / mask equal to the lists', more than one chunk, a chunk smaller than the cache), so a smaller
cache at run time falls back to the whole conversion, which then fits the chunk's reservation. Only Qwen4's QSA prompt graphs (and
multi-slot kv_rows attention over a cache past one chunk) take this path. test-backend-ops gained q4_0 / q8_0 kv_rows cases with
more entries than cells (run with `GGML_CUDA_FA_CHUNK_ROWS=2048` to make chunks of 2 slices); they match the CPU with the path on
and off. Measured (5 slots, 1M): arena 2,629 -> 964 MiB, lent layers 13 -> 2, dedup gives back 3,626 -> 5,274 MiB, server RAM
-1.65 to -1.85 GB. Speed is not free: 3 alternating pairs (6 x 8k rounds) gave prompt 417 -> 403 tok/s and decode 31.8 -> 30.4 tok/s
(server timings), CPU and GPU power unchanged; with dedup off on both sides (low-power mode) prompt was 7-12% slower too, so the
cost comes from lending 2 layers instead of 13, not from the compaction (the chunked kernels do not run at 8k: the cache view is
below one chunk). At depth the chunked kernels cost more: 5 x 170k prompts prefilled at 636 vs 725 tok/s (-12%, one pair; 32 small
attention launches per op leave the GPU underused). **So the path is off by default** (`GGML_CUDA_FA_CHUNK_ROWS` unset = 0, the old
whole conversion and arena); set it to 147456 in the server's environment to trade that prefill for ~1.65 GB of RAM.

**2026-12-24 review fixes (`0002`..`0007`).** Found by reading the series, then run on the model (`tools/cache_scenario.py`, runs
`data/bench/cache_scenario/rev1224-*`).
- `0002`: dedup refuses fewer than 4 slots per layer.
- `0002`, tried and removed: counting the routing of prefetched prompt batches (the old contiguity test skipped them all). The slots then
  follow the prompt instead of the text generated after it: hits 89.7 -> 87.4 % and 33 -> 40 experts per token on the CPU, over the same
  18 requests. Bringing back the full refill after every prompt gained nothing (89.5 %). The dead counting code is gone.
- `0003`: a mapped row write to a view of part of each row no longer overwrites the rest of the row (`kv_host` with
  `kv_index_vram` off). Stream copies and K-shift commit every cell of a mapped cache first.
- `0004`: the pool trim waits until no CUDA graph is being captured. Top-k with an empty last block no longer repeats an index.
- `0005`: a failed decode drops the slot's state instead of saving it to LMCache; idle work runs while the server is idle (LMCache
  flush); rollback states are exact; one slot's prompt error no longer ends the others. LMCache files carry a fingerprint of model, draft
  model, KV types and adapters (`LMC5`; older files still load), a damaged entry is dropped, hits carry over to
  the next turn, unfinished `.tmp` files older than an hour are deleted, and a prefetched entry nobody took is freed after 60 s.
- `0005`: a waiting prompt is ranked by what it will really read (tokens another slot lends count as read) and gains 64 tokens per pass it
  waits, so prompts of about the same length run in the order they came. Before, two of ten requests on four slots sat ~30 s behind later
  ones; after it (`rev1224-queue10b`, same shape, a heavily loaded machine) a later request finished at most ~5 s before an earlier one.
  Prompt sharing needs equal adapters and `cache_prompt`.
- `0005`, second review round: only proven damage deletes an LMCache file. A restore the context refuses (no free cells) first frees idle
  slots and tries again; an entry on disk refused three times leaves the index, its file stays. No memory during a save or a restore is
  logged instead of ending the server. A task that is refused at launch leaves the slot's conversation marked unsaved. LMCache is used only with
  the adapters the server started with. A second save of a conversation that is only on disk keeps the old entry until the new one is ready.
- `0004`, second review round: the pool trim asks whether any stream is capturing (`ggml_cuda_capture_active`), not only the current one
  (matters with `GGML_CUDA_GRAPH_OPT=1`, which telecode does not set).
- `0005`, from the prefix log of 2026-12-16..24 (7,690 prompts, 437.8M tokens, 6.6 % read again; 3.3M of them shared with the slot but
  before the nearest checkpoint):
  - a prompt that reads 256 or more shared tokens again gets a checkpoint exactly where it branches off, the first time (before: once the
    spot had scored twice). 173 of the 434 branches that lost over 1,000 tokens were at a spot seen before (0.7M tokens at most). Four chats
    branching at 13,232: the second reads 913 shared tokens again, the third and fourth none (old build: the third 913 too).
  - `POST /lmcache/flush` saves the idle slots' conversations and writes what waits for a quiet period to disk. Telecode calls it before every
    planned stop (switch, unload, install, quit), because on Windows the server is killed. A 15k chat after kill and restart: 20 tokens
    read instead of 15,388, the flush took 0.5 s. The size limits of the disk tier still apply (`lmcache_disk_min_tokens`).
- `0006`: block verification also runs for requests with tools: a lazy grammar that still waits for its trigger restricts nothing, and
  the output is cut after the token that triggers it (`llama_sampler_grammar_awaiting`; exactness in `test-spec-block`). Samplers that
  change state when applied (XTC, mirostat, adaptive-p) use token rejection.
- `0007`: `LLAMA_FAST_READ_CHUNK_MB` is capped at 1024 (a read of 4 GiB never advanced).
- Tried and removed (`0005`): keeping an earlier turn unless the newer entry can resume within 4096 tokens of its end (to protect forks). With 2
  checkpoints per entry it kept every turn of a plain conversation, because the answer is rendered again in the next request, and the RAM
  budget then evicted other conversations (6 rotating: 3 misses instead of 2). A fork rule needs the prompt length of each entry.
- `0002` and `0005` both carry the block around `llama_process` in `server-context.cpp`: keep it identical in both, or the union merge
  writes it twice.
- **2026-12-26 Wave 12 RAM hardening (`0002`, `0005`):**
  - `0002`: `LLAMA_MOE_HYBRID_ADAPTIVE` defaults off (opt-in `moe_hybrid_adaptive`), restoring IQ3_XXS `n5_190k` decode speed (`51.34 -> 56.05 tok/s`, `pp 388.6 -> 406.8 tok/s`).
  - `0005`: LMCache `raw_bytes` > 1 MiB uses `VirtualAlloc`/`VirtualFree` (returns memory directly to the OS instead of UCRT heap retention), `recompute_ram_bytes()` counts `e.spilling`, `effective_max_bytes()` respects `LLAMA_WS_LIMIT_MIB` (default `24576`), `spill_queue` limits concurrent `>= 32 MiB` entries, `save_queue` throttles >= 512 MiB pending saves, `commit_save_job()` pre-evicts, and disk compression uses 4 MiB streaming LZ frames (`LMCACHE_FLAG_STATE_FRAMED` / `DFT_FRAMED`) without a full-entry scratch buffer. `save_slot_trunk()` skips unshared trunks when no sibling/queued prefix peer exists, and `enforce_ws_limit()` trims working set (`HeapCompact` + `SetProcessWorkingSetSizeEx` soft limit).
  - Measured (`qwen4-35b-a3b`): `exact_w12` bit-exact SHA (`9d215399...`) at `11,506 MiB` peak; `n5_190k_w12` `server_ram_mib 23,627 -> 22,339 MiB` (`-1,288 MiB`); `par20_190k_g5_w12` `server_ram_peak_mib 34,528 -> 28,605 MiB` (`-5,923 MiB`), `server_ram_mib 32,676 -> 25,797 MiB` (`-6,879 MiB`), `ttft_mean 399,836 -> 398,106 ms`, `lmc_disk_writes` `13 -> 15`, `0` render mismatches.
