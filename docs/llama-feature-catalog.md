# llama.cpp feature catalogue (Telecode patch series)

One list of every llama.cpp feature, knob and experiment of the Telecode patch series: what exists, what is on, what was
measured, what was tried and dropped, and what is still only an idea. It is an index. The full story stays in the linked docs.

**How to use it.**

- Before proposing or building anything, search this file by keyword (flag name, env variable, setting key, idea name).
  If a row exists, read its Details link first. Many ideas were already measured and dropped.
- When a feature is added, measured, changed or removed, update its row in the same commit. A new measurement goes into
  the Measured result cell with its date, and the full record still goes into llama-patch-series.md.
- Numbers come from the linked sources. "not measured" means no source gives a number.
- Speeds only compare inside one session and power mode (see PS "Measuring a tweak" below). Round-2 decode numbers of runs
  hours apart do not compare.
- Tuning a new model: [llama-tuning-guide.md](llama-tuning-guide.md) is the playbook (limits, where memory and step time go,
  the profilers, the measuring method, the procedure, pitfalls). It links rows here instead of copying them.

**Status values.**

| Status | Meaning |
|---|---|
| on (profile) | set in the `qwen4-35b-a3b` profile (or the global llamacpp settings it inherits) |
| on (default) | built in and active without any setting (an env variable or flag can turn it off) |
| off (default) | in the build, off unless set |
| off (profile) | on by default in the build, but the profile turns it off |
| experimental | in the build, off, known to be incomplete or unproven |
| upstream | upstream llama.cpp has it (ours left the series, or we only set it) |
| removed (date) | was in the series or the profile, taken out |
| written, untested | code exists in the scratch repo `D:/q9`, never compiled or measured |
| built, A/B pending | in the patch series and the installed build (each group builds alone, unit tests pass), off unless set; no model A/B yet |

**Source keys** used in the Details column:
PS = [llama-patch-series.md](llama-patch-series.md) (dated bold paragraphs, quoted by their opening words),
MH = [moe-hybrid.md](moe-hybrid.md), DEV = [dev/llamacpp.md](dev/llamacpp.md), SP = [strata-port.md](strata-port.md),
SPAR = [strata-parity.md](strata-parity.md), SDB = [strata-default-behaviours.md](strata-default-behaviours.md),
PWR = [laptop-power-tuning.md](laptop-power-tuning.md), RX = [research-expert-offload.md](research-expert-offload.md),
RD = [research-dense-offload.md](research-dense-offload.md), RM = [research-moe-engines.md](research-moe-engines.md),
OWNER = the owner's 2026-12-12 notes (not yet in PS), Q9 = a branch of the scratch repo `D:/q9`.

Base: upstream master 571cefad8 (b13368 + 4, 2026-12-16), seven independent patches (`patches/llama.cpp/series.json`). Group letters follow the scratch
branches `g-A` .. `g-G`. Rules for writing a group patch and for measuring: PS
[Writing a group patch](llama-patch-series.md#writing-a-group-patch-rules-owner-2026-12-11) and
[Measuring a tweak](llama-patch-series.md#measuring-a-tweak-rules-owner-2026-12-11).

---

## 0001 pruning (group G)

| Feature | Flag / setting / env | Status | Measured result (with date) | Details |
|---|---|---|---|---|
| Output-head subset in VRAM (dense models) | `--head-subset N`, `--head-subset-ids` / `head_subset`, `head_subset_ids` | off (default) | not measured | 0001 header |
| Output-head subset for MTP / draft steps | `--spec-draft-head-subset N`, `-ids` / `spec_draft_head_subset*` | off (default) | dense 27B with MTP +48 % (date not given) | [MH 3](moe-hybrid.md#3-what-was-dropped-and-why), MH 7 row 11 |
| Layer prune at run time (never PLE layers or the last one) | `LLAMA_PRUNE_LAYERS` / `prune_layers`, `layer_drop_range` | off (default) | not measured (lossy) | 0001 header, PS "Earlier base b13043" |
| Keep ratio of layers | `LLAMA_KEEP_RATIO` / `layer_prune_ratio`, `keep_ratio` | off (default) | not measured (lossy) | 0001 header |
| MoE routing threshold: fused routing drops low-weight experts (ids -1) | `GGML_CUDA_MOE_THRESHOLD` / `moe_threshold` | off (default) | not measured (lossy) | 0001 header |
| SWA layers truncated to the window | `--no-swa-full` / `swa_full: false` | on (profile) | not measured | 0001 header (global setting) |
| Own CUDA skip of expert id -1 (`mm_ids_fix_neg`) | none | upstream | upstream #33618 skips -1 in every MUL_MAT_ID path; ours removed 2026-12-08 | [PS: Earlier base b13043, Cleanup 2026-12-08](llama-patch-series.md) |

## 0002 moe-hybrid (group A)

| Feature | Flag / setting / env | Status | Measured result (with date) | Details |
|---|---|---|---|---|
| Hybrid core: per-layer expert slots in VRAM, CPU computes the misses at the same time | `moe_hybrid` -> `--cpu-moe` + `--moe-hybrid-mib` | on (profile) | 35B exact 62.0-62.9 tok/s (2026-11-26); old upstream cache 36.2 vs static split 54.6 (2026-10-14) | [MH 2](moe-hybrid.md#2-what-the-patch-does-piece-by-piece), [MH slot policy](moe-hybrid.md#slot-policy-and-other-polystrata-ideas-2026-11-26) |
| Auto Slot Memory (memory gate; configured size = ceiling) | `moe_hybrid_auto`, `moe_hybrid_mib` (6,600 ceiling), `vram_budget_mib` | on (profile) | gate picks 6,144 MiB on an empty GPU (date not given) | DEV "Expert-slot auto size = the memory gate" |
| Early CPU inputs: GPU split copies a CPU split's inputs early, event wait | none (scheduler) | on (default) | not measured alone | MH 2 table, 0002 header |
| Shared expert overlaps the CPU experts (qwen4exp / qwen35moe) | none | on (default) | not measured alone | MH 2, PS "b12973 was rebased" |
| Shared expert overlap in more models: qwen3next, qwen2moe (sigmoid gate kept), deepseek, deepseek2, glm4moe, dots1, hunyuan-moe, ernie4.5-moe, bailingmoe, bailingmoe2, kimi-linear, exaone-moe (trunk layers; same ops, only the build order changes) | none (`moe_overlap`) | built, check pending (2026-12-16) | not measured; output must be identical (graph order only) | 0002 header |
| Largest batch run in hybrid form | `--moe-hybrid-max-tokens` / `moe_hybrid_max_tokens` (64) | on (profile) | not measured | MH 2 "Flags" |
| Rebalance cadence | `--moe-hybrid-swap-every`, `--moe-hybrid-swap-max` (4 / 48) | on (profile) | 4/48: hits 94/93/95/93 % vs 8/32 93/92/85/74 % (2026-12-05); 8/32 vs 32/32 43.9 -> 47.5 tok/s (2026-11-26) | PS "Same day, second pass", MH slot policy |
| Rebalance constants (score decay 0.7, candidate floor 2.0, margin 1.5) | none (constants in `llama-moe-hybrid.cpp`; the `LLAMA_MOE_SWAP_*` env knobs were removed 2026-12-16, see Tried and rejected) | on (default) | `moe_swap_steps 4`: prefill 508 vs base 573.8 t/s (2026-12-11/12) | [PS: Knob batch 2026-12-11 / 12](llama-patch-series.md), PS "`0011`" |
| Prefer GPU experts in routing (+F on their logit, lossy) | `--moe-hybrid-cache-bias F` | off (default) | not measured | PS "`0010`-`0013`" |
| GPU-only timing mode (no CPU branch) | `--moe-hybrid-gpu-only` | off (default) | diagnostic | PS "Benchmarks here are not deterministic" |
| Short prompts run hybrid | `--moe-hybrid-prompt-max N` | off (default) | not measured | MH 8 |
| Prefetch prompt experts on a second stream | `--moe-hybrid-prefetch N` (1024) | on (profile) | not measured | MH 8 |
| Fused CPU experts (two ops) | `--moe-hybrid-fused-cpu` | off (default) | bit-exact 48/48 tests (2026-11-24); speed not measured | [MH verified](moe-hybrid.md#verified-without-a-model-2026-11-24) |
| Remember Slots across restarts | `--moe-hybrid-state` / `moe_hybrid_remember` | on (profile) | not measured here (inferzero's claim: first prompt 3.4 -> ~1 s) | MH 8 |
| Lend slot memory to prompt batches | `--moe-hybrid-lend` | on (profile) | with kv_host: 61-75 % hits / 87 tok/s -> 87-92 % / 114-120 tok/s, same peak (2026-12-05) | PS "2026-12-05 (`0007` slot lending" |
| Lend sizing walks 48 index fill levels at start (needs 0003) | `LLAMA_KPOOL_RESERVE_WALK` (macro) | on (default) | ~0.5 s at start; without it 3 x 190k failed (2026-12-07) | PS "2026-12-07 (`0008`" |
| Prompt Weight: prompt routing counts scaled to N tokens | `--moe-hybrid-prompt-seed N` (64) | on (profile) | after 135k prefill: 133/34/37 -> 114/95/123 tok/s (2026-12-05) | PS "Same day, second pass" |
| Refill all slots after a prompt | `--moe-hybrid-prompt-all` | on (profile) | hits 87.8/86.7/88.1/87.0 -> 88.4/88.5/90.3/88.0 % (2026-12-05) | PS "Same day, third pass" |
| Experts once in memory (host keeps only non-slot experts) | `--moe-hybrid-dedup` | on (profile) | RAM 32.3 -> 28.6 GB, decode 41.3 -> 45.9 tok/s (2026-12-08) | PS "2026-12-08 experts once in memory" |
| Hybrid tracks only the MoE layers the graph runs in the hybrid form (one predicate, `llama_moe_hybrid_unsupported`: weights before the FFN, expert biases, post-expert norm, Hadamard-rotated or scaled experts); the others get no slots and no dedup (before: dedup compacted them while the ordinary MUL_MAT_ID read them by expert id). Load log counts skipped layers; dedup + LoRA aborts | none (correctness) | built, check pending (2026-12-16) | Qwen4 / qwen35moe: all layers plain, nothing changes | 0002 header |
| Generation hint: generated-only batches never treated as prompts | `llama_moe_hybrid_set_generation` (server) | on (default) | prompt 401/401 -> 416/424 tok/s, decode within noise (2026-12-08) | PS "2026-12-08 generation hint" |
| Diagnostics: hit-rate log, routing dump, lend trace, scheduler timing | `LLAMA_MOE_HYBRID_DUMP`, `LLAMA_MOE_HYBRID_LEND_TRACE`, `GGML_SCHED_PROF` / `trace_sched_prof` | off (default) | logs only | 0002 header, MH 8 |
| Upstream MoE cache (excluded while hybrid is on) | `--moe-cache-mib` / `moe_cache_mib` | upstream | 36.2 tok/s vs static 54.6 (2026-10-14) | SP "Revision after reading our base" |

## 0003 qwen4-attention-memory (group B)

| Feature | Flag / setting / env | Status | Measured result (with date) | Details |
|---|---|---|---|---|
| K/V cache in pinned host memory mapped into the device | `--kv-host` / `kv_host` | on (profile) | 500k loads (96 tok/s, 25.8 GB RAM); decode ~20 % slower at ~100k vs VRAM (2026-12-05) | PS "2026-12-05 (`0007` slot lending"; crash fix: PS "2026-12-15 kv-host stage buffer vs CUDA graphs" |
| Rows-only q4_0 -> f16 conversion, wide staged reads, SET_ROWS via scratch | part of `--kv-host` | on (default) | not measured alone | PS "2026-12-05" |
| Distinct-rows copy for prompt batches on a RAM cache | `GGML_CUDA_KV_HOST_DISTINCT=0/1` (default 1) / `kv_host_distinct` | on (default) | whole run 574 vs 481 t/s off (+19 %); mode 2 (always): 537, removed 2026-12-16 (2026-12-11/12) | [PS: Knob batch 2026-12-11 / 12](llama-patch-series.md) |
| Index graph sized by the cache alone | `--kv-index-unshared` / `kv_index_unshared` | on (profile) | plan at 600k, 3 slots 10,395 -> 9,436 MiB (2026-12-07) | PS "2026-12-07 (`0008`" |
| Cell list per token for batches up to N | `--kv-rows-per-token 258` / `kv_rows_per_token` | on (profile) | gen-batch reserve 1,466 -> 558 MiB (2026-12-07); off = same speed, +~900 MiB | PS "2026-12-07", PS "2026-12-07 session results" |
| Chunked indexer + range mask per token | `LLAMA_INDEXER_CHUNK` (256, 0 = off) / `indexer_chunk` | on (default) | arena 4,290 -> 3,523 -> 2,770 MiB, prompt 1,924 -> 1,931 tok/s (2026-12-08) | PS "2026-12-08 smaller prompt arena" |
| Chunked f16 conversion for QSA attention | `GGML_CUDA_FA_CHUNK_ROWS` (0 = off) / `fa_chunk_rows` | off (default) | arena 2,629 -> 964 MiB, RAM -1.65..-1.85 GB, but 5 x 170k prefill 636 vs 725 (-12 %) (2026-12-08) | PS "2026-12-08 chunked f16 conversion" |
| MMA attention reads q4_0 / q8_0 K / V in place (no f16 scratch); head size 256, and 128 since 2026-12-16 | `GGML_CUDA_FA_QLOAD` (0 / 1 / 2 = verify) / `fa_qload` | on (profile, 2026-12-16); head size 128: check pending | 2026-12-16 head size 128 added (K and V both 128: llama 3.x, qwen3, qwen3moe, glm4, mistral; same dispatch and MMA configs as the f16 path, whose 128 tiles hold whole rows; 8 instance files `fattn-qload-<type>-d128-ncols2_<n>.cu`; test-backend-ops cases at D = 128), not built yet: test-backend-ops FLASH_ATTN_EXT with QLOAD 0 / 1 / 2 pending, 256 unchanged; exact (verify mode, lend-off hash equal); about 1.8 GB VRAM freed with lend off; speed not measured yet (low power) (2026-12-15); 5 x 150k full power, all six together vs base (new build, back to back): prefill 1,102 -> 1,393 t/s (+26 %), step n=20 94.3 -> 82.6 ms, n=65 253.3 -> 244.2, RAM 28,362 -> 25,362 MiB, CPU 10.4 -> 7.7 Wh, acceptance 79 / 78 %; repeat 1,389 t/s, 80.2 / 242.5 ms; GPU energy -7.5 %; small decode steps p50 42.7 -> 30.3 ms (2026-12-16, `data/bench/d1216/fp_all`, `fp_all2`, PS "2026-12-16 full power"); live since | PS "2026-12-15 in-place quantized K / V" |
| Index cache rows without the pooled key (RAM) | `LLAMA_KV_INDEX_TRIM` / `kv_index_trim` (with `kv_host` + `kv_index_vram=pooled`) | on (profile, 2026-12-16) | exact (1 slot 60k greedy `35eca84d` on and off); server RAM 20,867 -> 19,742 MiB (expected ~690 MiB: the pooled half of the 1,374 MiB q4_0 index cache) (2026-12-16); 5 x 150k full power, all six together vs base (new build, back to back): prefill 1,102 -> 1,393 t/s (+26 %), step n=20 94.3 -> 82.6 ms, n=65 253.3 -> 244.2, RAM 28,362 -> 25,362 MiB, CPU 10.4 -> 7.7 Wh, acceptance 79 / 78 %; repeat 1,389 t/s, 80.2 / 242.5 ms; GPU energy -7.5 %; small decode steps p50 42.7 -> 30.3 ms (2026-12-16, `data/bench/d1216/fp_all`, `fp_all2`, PS "2026-12-16 full power"); live since | PS "2026-12-16 memory audit" |
| Lend measures the decode room with the pools a small batch rebuilds | `LLAMA_MOE_LEND_SMALL_POOLS` / `moe_lend_small_pools` | on (profile, 2026-12-16) | generated-batch graph 714 -> 371 MiB, free room 819 -> 433 MiB, VRAM 10,589 -> 10,179 at the same slots; prompts lend 15 instead of 13 layers, so the greedy hash moves (layout effect, graphs unchanged); speed A/B (with the freed VRAM as slots) pending full power (2026-12-16); 5 x 150k full power, all six together vs base (new build, back to back): prefill 1,102 -> 1,393 t/s (+26 %), step n=20 94.3 -> 82.6 ms, n=65 253.3 -> 244.2, RAM 28,362 -> 25,362 MiB, CPU 10.4 -> 7.7 Wh, acceptance 79 / 78 %; repeat 1,389 t/s, 80.2 / 242.5 ms; GPU energy -7.5 %; small decode steps p50 42.7 -> 30.3 ms (2026-12-16, `data/bench/d1216/fp_all`, `fp_all2`, PS "2026-12-16 full power"); live since | PS "2026-12-16 memory audit" |
| Token table read on demand | `LLAMA_TOK_EMBD_LAZY` / `tok_embd_lazy` | on (profile, 2026-12-16) | exact (`35eca84d`); server RAM 20,868 -> 19,930 MiB (970 MiB BF16 table) (2026-12-16); 5 x 150k full power, all six together vs base (new build, back to back): prefill 1,102 -> 1,393 t/s (+26 %), step n=20 94.3 -> 82.6 ms, n=65 253.3 -> 244.2, RAM 28,362 -> 25,362 MiB, CPU 10.4 -> 7.7 Wh, acceptance 79 / 78 %; repeat 1,389 t/s, 80.2 / 242.5 ms; GPU energy -7.5 %; small decode steps p50 42.7 -> 30.3 ms (2026-12-16, `data/bench/d1216/fp_all`, `fp_all2`, PS "2026-12-16 full power"); live since | PS "2026-12-16 memory audit" |
| Decode / verify gather copies each distinct K / V row once | `GGML_CUDA_KV_HOST_DEDUP` (default 1; 0 = one copy per list entry) / `kv_host_dedup` | on (default) since 2026-12-14 | the copy from RAM was ~90 % of mapped attention (5 x 150k: 2.9 ms copy vs 0.3 ms attention per call, 20 MiB at ~7 GB/s, `GGML_CUDA_KV_HOST_TIME`); a 20-token batch names ~17k distinct rows in 36.9k entries, ~60 % of them gathered the step before (`GGML_CUDA_KV_HOST_OVERLAP`). In-server A/B at 5 x 150k: steps 109.7 -> 92.6 ms at 20 tokens (-16 %), 303 -> 264 ms at 65, round wall 51.9 -> 53.4 t/s, VRAM / RAM equal; 1-slot greedy output identical | PS "2026-12-14 K/V dedup" |
| Index keys kept in VRAM under kv-host | `LLAMA_KV_INDEX_VRAM=pooled/full` / `kv_index_vram` | **pooled: on (profile) since 2026-12-14** | 2026-12-14, `pooled` is now a compact copy (one row per pool slot, slots kept by the pool's rep cell, reclaimed when the free list runs dry): +190 MiB at 1M cells instead of +704. 5 x 150k, 5,952 MiB slots, two pairs in both orders: steps 126.5 / 118.7 vs 150.6 / 148.4 ms (-18 %), round 2 42.3 / 45.1 vs 41.9 / 40.6 t/s, prefill 1,056 / 1,105 vs 1,084 / 1,085, peak 11,107 vs 10,911 MiB, CPU 0.35 vs 0.37 s per token, 14.1 vs 14.3 Wh. Greedy output equal; agent-sampled output differs from host mode but equals the old full-size copy (placement changes numerics). 1 slot at 60k: steps 36.1 / 40.5 vs 36.7 / 34.9 ms (overlapping). Before: gather 2.75 vs 0.66 ms/layer, the full-size copy passed 11,650 MiB at 5,952 (2026-12-11/12); at 5,600 MiB it gave 165 vs 183 ms but prefill 989 vs 1,032 | PS "`0011`", PS "Knob batch", PS "2026-12-14 compact pooled keys" |
| In-place indexer (`ggml_lightning_indexer_rows`) | `LLAMA_INDEXER_INPLACE` / `indexer_inplace` | on (profile, 2026-12-16) | 2026-12-15: test-backend-ops case added (40 row-list cases, CUDA = CPU); exact (1 slot 60k greedy: `35eca84d...` on and off; 2026-12-16 with lend off `11d2ba28...` on and off, acceptance 71 % both; with lend on the hash moves, 79d7991e -> 1d6bdf6d, because the smaller graph changes the lend layout, as with QLOAD); 5 x 150k speed A/B pending (needs full power); 5 x 150k full power, all six together vs base (new build, back to back): prefill 1,102 -> 1,393 t/s (+26 %), step n=20 94.3 -> 82.6 ms, n=65 253.3 -> 244.2, RAM 28,362 -> 25,362 MiB, CPU 10.4 -> 7.7 Wh, acceptance 79 / 78 %; repeat 1,389 t/s, 80.2 / 242.5 ms; GPU energy -7.5 %; small decode steps p50 42.7 -> 30.3 ms (2026-12-16, `data/bench/d1216/fp_all`, `fp_all2`, PS "2026-12-16 full power"); live since | PS "2026-12-15 in-place indexer test" |
| Non-CUDA backends refuse the indexer variants their kernels cannot read | always (0003, supports_op in `ggml-vulkan.cpp`, `ggml-metal-device.m`, `ggml-sycl.cpp`, `ggml-opencl.cpp`, `ggml-hexagon.cpp`) | on | correctness: the Vulkan, Metal, SYCL, OpenCL and Hexagon LIGHTNING_INDEXER kernels read a dense f16 mask and k rows in order; 0003 adds the I32 range mask (every qwen4exp batch with memory) and the row list (`src[4]`, in-place indexer). Vulkan accepted both and would have scored them wrongly; the other four refused the I32 mask but accepted `src[4]` with an f16 mask (only test-backend-ops builds that). All five now refuse what they cannot read, so the scheduler runs it on the CPU (2026-12-16; none of these backends is built here) | PS "2026-12-15 in-place indexer test" |
| QSA through K/V row lists (old `0006`) | none | upstream | merged in b13186 as `ggml_internal_top_k_rows` | PS "Old `0006`" |

## 0004 cuda-graphs-and-kernels (group C)

| Feature | Flag / setting / env | Status | Measured result (with date) | Details |
|---|---|---|---|---|
| CUDA graphs keyed by first and last node shape | none | on (default) | with stable layout: captured 13 % -> 1.4-1.9 %, run direct 27-39 % -> 3-4 % (2026-12-04) | PS "2026-12-04 (speculative decoding next to the hybrid)" |
| Stable layout for batches up to 64 tokens (256 KiB steps) | `ggml_backend_sched_set_stable_layout` | on (default) | same as above (2026-12-04) | PS "2026-12-04", PS "Fix in `0002` (2026-12-10)" |
| MMVQ rows for consumer Blackwell (sm_120) | none | on (default) | upstream table was 15-17 % slower on IQ2_S / IQ3_S (27B -13 %) (2026-11-25) | PS "`0010`-`0013` (2026-11-25" |
| Vec flash attention packs query heads of one K/V head | `GGML_CUDA_FATTN_VEC_PACK=0` off / `fattn_vec_pack` | on (default) | 2.0-2.3x on 27B attention at 32k-96k (2026-11-25) | PS "`0010`-`0013`" |
| SCALE -> VIEW -> SILU fused for the merged qwen4exp hc weight | none | on (default) | not measured | 0004 header |
| VMM pool off (cudaMalloc instead; WDDM budget) | `GGML_CUDA_DISABLE_VMM=1` (telecode sets it on Windows) | on (default) | same speed on both pools; fixes NOT_READY abort (date not given) | PS "`0008` VMM switch" |
| CUDA pool trim | `GGML_CUDA_POOL_TRIM_MIB` / `cuda_pool_trim_mib` (32) | on (profile) | with other 0008 options: 3 x 190k peak 11,447 -> 10,028 MiB; trim off within spread (2026-12-07) | PS "2026-12-07 (`0008`", PS "2026-12-07 session results" |
| Op profile and pool trace | `GGML_CUDA_OP_PROFILE=1/2`, `GGML_CUDA_POOL_TRACE` / `trace_op_profile`, `trace_cuda_pool` | off (default) | diagnostic (193k prefill: 79 of 124 s in GPU ops, 2026-12-07; 5 x 150k decode pre-fix: GET_ROWS 53.1, FLASH_ATTN_EXT 52.5, q8_0 matmul 24.2, MUL_MAT_ID 22.2, indexer 9.8 ms of 255.6, 2026-12-14; post-fix `slots=5, ntok=20`: FLASH_ATTN_EXT 17.10, LIGHTNING_INDEXER 7.95, GET_ROWS 5.60, q8_0[8192,20] 5.50, GPU MUL_MAT_ID 10.50 ms of 120.6, graphs off, 2026-12-15) | PS "2026-12-07 session results", PS "2026-12-15" |
| CUDA graph counters and change reasons | `GGML_CUDA_GRAPH_STATS=N`, `GGML_CUDA_GRAPH_WHY=N` | off (default), scratch | diagnostic: replay / capture / changed / warmup / incompatible counts and times; the first node property that changed (2026-12-14) | Q9 7d4f8c64a, 745cd6e4f |
| In-server A/B: one server, one prefill, variant B's env per batch | `GGML_AB="NAME=VAL,..."` + request field `ab`; `knob_bench.sh AB=N ABV=variant` | off (default), scratch (C + D hooks) | graphs on vs off at 5 x 150k: 186.4 vs 210.8 ms per step, round 2 33.3 vs 31.1 t/s (2026-12-14) | Q9 7d4f8c64a; ggml/include/ggml-ab.h |
| IQ1_M MUL_MAT_ID above the MMVQ batch as MMVQ chunks (no stream sync, the split stays in CUDA graphs) | `GGML_CUDA_MMID_CHUNK=0` off / `mmid_chunk` | on (default) since 2026-12-14 | exact (test-backend-ops 1,524 MUL_MAT_ID cases); the model's one IQ1_M layer synced the stream in every 20-token decode step (~15 ms "incompatible" graphs). In-server A/B at 5 x 150k, 3 runs: steps -9 % / -1.7 % / +0.7 %, the decode stalls gone; prompt batches above 64 tokens still take the fallback (<1 % of prefill) | Q9 `r-C2` |
| Nine qwen4-5090-stack fork kernels (argmax, top-k, mmq-few, mmvf, sparse FA) | none | on (default) | TOP_K many rows 45-90 % faster, single row +16 %, ARGMAX unchanged (2026-12-10) | PS "`0010` (2026-12-10)" |
| MoE MMQ tile list (old `GGML_CUDA_MMQ_TILE_MAP`) | none | upstream | ours was Q4_K -2..-10 %, IQ4_XS -8..-20 % kernel time (2026-11-24); upstream since b12723 | MH 8, MH verified |
| Inkling 2 elementwise fusions, SIGMOID -> SCALE -> DSV4_HC_POST | none | upstream | taken over at b12891 / b13043 (#33707) | PS "At b12891", PS "Earlier base b13043" |

## 0005 server-cache-and-scheduling (group D)

| Feature | Flag / setting / env | Status | Measured result (with date) | Details |
|---|---|---|---|---|
| LMCache: finished conversations in RAM, restore by prefix or checkpoint | `--lmcache`, `--lmcache-ram-mb` (4096), `-chunk-size`, `-checkpoints` | on (profile) | restore read 140 tokens instead of ~15k (2.2 s vs ~10 s) (2026-12-08) | PS "2026-12-08 LMCache with a draft context", [MH 3](moe-hybrid.md#3-what-was-dropped-and-why) |
| LMCache entries carry draft and speculative state (format LMC3) | same | on (default) | draft acceptance 0.79 on the restored turn; +37 MiB draft at 15k (2026-12-08) | PS "2026-12-08 LMCache with a draft context" |
| LMCache gate by media chunks (works with mmproj) | same | on (default) | not measured | PS "2026-12-08 LMCache with a draft context" |
| LMCache disk tier (idle-time writes) | `--lmcache-disk`, `-disk-dir`, `-disk-max-mb`, `-disk-idle-sec` | off (profile) | after a restart the disk entry restored (4 tokens read) (2026-12-08) | MH 3.1 "LMCache, old 0005" |
| Upstream disk prompt cache (#32303, in the base since 2026-12-16): prompts the RAM prompt cache drops, plus idle slots at shutdown / sleep, go to one file per prompt (`{compat}-{hash}.cache`), loaded back by the slot scheduler when they gain over `--cache-disk-min-tokens`; needs `--cache-ram`; overlaps the LMCache disk tier (both keep finished conversations on disk across restarts) | `--cache-disk PATH`, `--cache-disk-max-size`, `--cache-disk-min-tokens` (no telecode setting, never emitted) | upstream, off | not measured; with `--lmcache-disk` too, 0005 warns at start (the same state may be written twice); an LMCache slot lend keeps the borrowing task's `n_system` / `last_user_pos`, which only that cache reads | PS "Rebased on upstream master 571cefad8" |
| LMCache lazy save: copy a finished conversation only when its slot is about to lose it (a new prompt drops more than max(1024, checkpoint min step) tokens, prompt clear), not on every release; with the disk tier, slot-held conversations are written when the server goes idle and at shutdown | `--lmcache-lazy` / `lmcache_lazy` | on (profile) | cache round 2026-12-16 (`data/bench/d1216/cs2`, `cs3`, chat endpoint, 28 requests over continue / compact / toolchange / rotate / parallel): v3 = lazy + one entry per conversation + placement + prompt share 4096 re-read 32.9k tokens vs 27.5k live, server RAM peak 19.9 vs 22.7 GB; checkpoint resume and slot lending bit-exact in deterministic mode (tuning guide, Pitfalls). On (profile) since 2026-12-16 | `server-lmcache.*`, slot `lmcache_flush` |
| LMCache one entry per conversation: a new save drops the earlier turns of the same conversation | `--lmcache-no-previous` / `lmcache_no_previous` | on (profile) | cache round 2026-12-16 (`data/bench/d1216/cs2`, `cs3`, chat endpoint, 28 requests over continue / compact / toolchange / rotate / parallel): v3 = lazy + one entry per conversation + placement + prompt share 4096 re-read 32.9k tokens vs 27.5k live, server RAM peak 19.9 vs 22.7 GB; checkpoint resume and slot lending bit-exact in deterministic mode (tuning guide, Pitfalls). On (profile) since 2026-12-16 | `drop_earlier_turns` |
| LMCache: an idle slot holding the best-resuming copy lends it to the slot that needs it (slot-to-slot copy instead of an LMCache restore) | with `--lmcache` | on (with lazy) | cache round 2026-12-16 (`data/bench/d1216/cs2`, `cs3`, chat endpoint, 28 requests over continue / compact / toolchange / rotate / parallel): v3 = lazy + one entry per conversation + placement + prompt share 4096 re-read 32.9k tokens vs 27.5k live, server RAM peak 19.9 vs 22.7 GB; checkpoint resume and slot lending bit-exact in deterministic mode (tuning guide, Pitfalls). On (profile) since 2026-12-16 | `launch_slot_with_task`, log `LMCache: slot N lends` |
| Checkpoint before reasoning end and first tool call | `--ctx-checkpoint-tool-call` / `ctx_checkpoint_tool_call` | off (default) | not measured | MH 8 |
| `defer_loading` tools (grammar only, left out of the prompt; caps probe) | request field | on (default) | not measured | PS "Current series: `0001-common-add-defer_loading`" |
| Generation steps between prompt chunks | `--prompt-defer-steps N` (8) / `prompt_defer_steps` | on (profile) | decode beside a 193k prompt 20.9 -> 33.3 tok/s, prompt 1,685 -> 1,654 (2026-12-07) | PS "`0009` `--prompt-defer-steps`" |
| Short prompt tails (<= 64 tokens with generated) never deferred | same | on (default) | prompt 401/401 -> 416/424 tok/s, decode within noise (2026-12-08) | PS "2026-12-08 generation hint" |
| Async decode (deferred decode sync) | `LLAMA_SERVER_ASYNC_DECODE` / `async_decode` | off (default) | not measured | 0005 header |
| Step trace (one line per decoded batch) | `LLAMA_SERVER_STEP_TRACE` / `trace_steps` | off (default) | diagnostic | PS "2026-12-07 (`0008`" |
| Host-RAM prompt cache and idle-slot save | `--cache-ram` (profile 0), `--cache-idle-slots` (profile off) | upstream | idle-slot save with kv_unified lost 4 conversations at 5 x 193k (2026-12-08) | DEV "Keep `cache_ram` non-zero", "One conversation cache per model" |

## 0006 speculative (group E)

| Feature | Flag / setting / env | Status | Measured result (with date) | Details |
|---|---|---|---|---|
| ngram-suffix drafter (SuffixDecoding) | `--spec-type ngram-suffix`, `--spec-suffix-*` | off (default) | not measured | PS "b12973 was rebased" (old `0005`) |
| Qwen4 DFlash2 tap = gated stream at the attention input | always (0006, `src/models/qwen4exp.cpp`; the old mean tap, `LLAMA_QWEN4_DFLASH_TAP=mean`, was removed 2026-12-16, see Tried and rejected) | on | +33-37 %: 5 x 150k 19.5 -> 26.1 tok/s per slot, acceptance 37.5 -> 52.3 % (2026-12-12) | OWNER, [PS: DFlash2 acceptance, 2026-12-12](llama-patch-series.md) |
| DFlash tap written at the tap, not at the graph end | always (0006, `src/llama-spec-tap.cpp`) | on | exact; tapped activations no longer live to the graph end (fixed the QLOAD=1 lend overflow) (2026-12-15) | PS "2026-12-15 in-place quantized K / V" |
| Block verification of a sampled draft (exact) | `--spec-verify block` / `spec_verify` (with probabilistic drafts) | **on (profile) since 2026-12-15** | 5 x 150k 26.1 -> 32.3 tok/s (acc. 64.8 %, 2026-12-12); 2026-12-15 `base pd base` at 5 x 150k (~116 W): round 2 94.5 vs 78.5 / 79.5 t/s (+19 %), med slot 34.6 vs 27.0 / 29.5, accept 69.8 vs 53.5 / 55.8 %, CPU 1,085 vs 1,199 / 1,249 s | OWNER; unit test in PS "DFlash2 acceptance", PS "2026-12-15" |
| Probabilistic draft sampling (token rejection) | `--spec-draft-sampling probabilistic` | **on (profile) since 2026-12-15** | with block verify: 2026-12-15 `base pd base` +19 % round 2 (see row above); alone: 1 slot T=1 95.0 vs 97.9, 5 x 4k 50.6 vs 57.3 (2026-12-12) | OWNER, PS "2026-12-15" |
| Profile drafter: DFlash2 Inco AI Q8_0 + ngram-mod, `draft_n 3` | `spec_type draft-dflash2,ngram-mod`, `draft_model` | on (profile) | vs base: 27.3 vs 24.6 t/s (+11 %), prefill 601 vs 554, VRAM 10,973 vs 11,349 MiB, CPU 0.33 vs 0.44 (2026-12-12) | PS "Winner, now the Qwen4 profile" |
| MTP depth 2 + ngram-mod (previous profile) | `spec_type draft-mtp,ngram-mod`, `draft_n 2` | upstream | code +45 %, prose +10 %, prefill -13 % vs n-gram only (2026-12-04); replaced 2026-12-12 | PS "2026-12-04", PS "Winner" |
| ngram-mod lengths | `spec_ngram_mod_n_min/max/match` (16 / 48 / 24) | on (profile) | max 16: prefill 510 (2026-12-11/12); agent sampling 41.1 vs 42.4 t/s (2026-12-12) | PS "Knob batch", PS "Agent sampling, 5 x 150k" |
| Draft context micro-batch | `--spec-draft-n-ubatch` (256) | upstream | 1024: no faster, +400 MiB (2026-12-07) | PS "2026-12-07 session results" |
| DFlash device-buffer feature path | `LLAMA_DFLASH_DEV` (upstream) | upstream | crashed (illegal memory access) at 7 drafted, 1 slot; `=0` runs (2026-12-12) | PS "DFlash2 acceptance" |

Note: the 5-slot 4k test has a ~35 % run-to-run spread (B measured 58.5 and 38.2 t/s in one session, OWNER 2026-12-12), so
the 5 x 4k block-verify and probabilistic results above are weak evidence.

## 0007 fast-load-and-cpu-kernels (group F)

| Feature | Flag / setting / env | Status | Measured result (with date) | Details |
|---|---|---|---|---|
| Parallel unbuffered GGUF reads into the tensors | `LLAMA_FAST_READ`, `_THREADS`, `_CHUNK_MB` / `fast_load`, `load_readers` (8), `load_chunk_mb` (64) | on (default) | 35B 34 s -> ~11 s, 27B ~5.5 s (date not given) | PS "`0007` fast model load" |
| mlock skips already pinned CUDA_Host memory | none | on (default) | saved ~10 s per 19 GB (date not given) | PS "`0007` fast model load" |
| Large CUDA host buffers: VirtualAlloc + parallel touch + cudaHostRegister | `GGML_CUDA_HOST_REGISTER_ALLOC` / `host_register_alloc` | on (default) | not measured alone | 0007 header, PS "Each group builds alone" |
| Leaner IQ4_XS row kernel | `GGML_CPU_VEC_DOT_X4=0` off / `cpu_vec_dot_x4` | on (default) | +16 % on one P-core (2026-12-04) | PS "b12973 was rebased" |
| Generated four-row Q4_0 / Q4_1 / Q5_0 kernels (bit-identical) | same; `tools/gen_vec_dot_x4.py` | on (default) | speed not given; bit-identity test passes | PS "b12973 was rebased" |
| IQ3_S row kernel (bit-identical) | same | on (default) | 1 P-core 1,132-1,140 -> 757-762 us; 8 threads ~103.5 -> ~100 us; no model run (2026-12-08) | PS "2026-12-08 IQ3_S CPU row kernel" |
| Four-row Q4_K / Q5_K kernels | none | removed (2026-12-04) | 13-29 % slower than single-row | PS "b12973 was rebased" |
| Four-row IQ2_S kernel (hand-written, bit-identical) | none | rejected (2026-12-15) | 1 thread 621-645 vs 542 us (slower both rounds); 8 threads mixed | PS "2026-12-15 kv-host stage buffer vs CUDA graphs" |

## Outside the patches (telecode settings that shape the profile)

| Feature | Flag / setting / env | Status | Measured result (with date) | Details |
|---|---|---|---|---|
| Lookup-table memory (disk / ram / locked) | `table_memory` (disk) -> `--load-mode none --lazy-mode on` | on (profile) | mmap prompts 3.3x slower (690 vs 2,250); disk 18.8 GB RAM vs 29.8 (2026-12-04) | DEV "Lookup-table models" |
| VRAM kill ceiling | `llamacpp.vram_ceiling_mib` (11,700) | on (profile) | safe whole-GPU limit 11,650 MiB | DEV "GPU safety", CLAUDE.md |
| Load benchmark (readers x chunk) | `python -m llamacpp.load_bench MODEL --apply` | on (default) | only real loads used; file stand-in mispredicted | PS "`0007` fast model load" |

---

## Tried and rejected

Every experiment that was measured and dropped, removed, or kept off by default because of a number.

| Experiment | Patch / area | Date | Number that decided it | Details |
|---|---|---|---|---|
| Recurrent checkpoint state in f16 (`LLAMA_STATE_RS_F16` 0 / 1 = checkpoints / 2 = also full sequence states such as LMCache entries; tray "Checkpoint State in f16", `state_rs_f16`) | 0003 | built and measured 2026-12-16, removed the same day | Re-test in deterministic mode (MoE hybrid off, `cpu_moe`, same batches and history; `data/bench/d1216/f16`): f16 off vs off 10 / 10 identical, |delta p(top1)| 0.0; f16=1 and f16=2 vs off 2 / 10 identical, mean |delta p(top1)| 0.020, max 0.26: every request that resumed from a rounded checkpoint shifted (also new conversations reusing the shared system-prompt checkpoint). The error is real but of the same order as the MoE hybrid's own run-to-run variation (~0.03 mean). The first test (7 / 28 identical, 0.69 -> 0.41) used identical-output counts against a different cache path, which the hybrid's layout effect alone also fails. RAM: would have saved at most 5 slots x 8 checkpoints x 34 MiB = ~1.36 GB (the server peaked at 20-22 GB of the 30 GB cap). Lossy for memory that is not the limit: removed | Why lossy: a Qwen4 checkpoint is almost all S, the recurrent state of the 40 linear-attention layers (~67 of 68 MiB; R, the short conv window, is under 1 MiB; the attention K / V is not in a checkpoint). S is the running summary every later token is computed from, so f16's ~3 significant digits (vs f32's ~7) shift every token after a restore; bf16 (~2 digits) would be worse, f16 for R alone saves under 1 MiB. Exact alternatives taken instead: fewer checkpoints placed at user-message starts, LMCache lazy save, one LMCache entry per conversation. Code removed; retry only for a setup where RAM decides whether it fits at all, and judge it with `cache_scenario.py --compare` |
| Four-row IQ2_S CPU kernel (`ggml_vec_dot_iq2_s_q8_K_x4`, never in the series; the scratch diff was deleted 2026-12-16) | 0007 area | 2026-12-15 | bit-identical (432 cases); `test-vec-dot-x4 --bench 1 1`: 645 / 621 vs 542 / 542 us (on / off, two rounds), 8 threads 72 / 76 vs 82 / 66 us: not faster on both runs | PS "2026-12-15 kv-host stage buffer vs CUDA graphs" |
| Chunked K/V copy + attention overlap (`GGML_CUDA_KV_HOST_COPY_OVERLAP=2/4`, reverted) | 0003 area | 2026-12-15 | exact (`35eca84d...` at 1 slot 60k); 5 x 150k `base kvov2 kvov4 base` (~120 W, `pd` on): `steps <= 24` **99.2 / 95.5 vs 93.5 ms** (slower), `n=65` 248.5 / 262.1 vs 252.4 ms, `round2` 84.6 / 79.5 vs 83.4 / 83.1 t/s; attention across 10 layers (~3 ms total) is smaller than the 2–4x split launch/event overhead | PS "2026-12-15" |
| CUDA graph variants: one graph per fingerprint of every node (`GGML_CUDA_GRAPH_VARIANTS=N`, scratch) | 0004 area | 2026-12-14 | exact; re-captures mostly became replays, 20-token steps -7 %, but 65-token steps slower and whole-round wall t/s lower in a forward and a reversed in-server A/B (91.6 -> 90.0, 32.9 -> 29.5) | PS "2026-12-14 CUDA graph variants, rejected" |
| K/V row cache: last decode gather's rows kept on the device (`GGML_CUDA_KV_HOST_RESCACHE`, scratch; re-try of the pool below after dedup) | 0003 area | 2026-12-14 | exact after five fixes; 5 x 150k in-server A/B: 20-token steps -5 %, 65-token steps +11 % (all three runs), ~150-300 MiB VRAM the profile can only take from expert slots | PS "2026-12-14 K/V row cache, rejected" |
| Resident K/V pool (`GGML_CUDA_KV_POOL=1`, device row slots for K/V in RAM) | 0003 (old `0007`) | removed 2026-12-08 | exact but not faster: 217-229 vs 220-223 tok/s at 135k, ~250 MiB | PS "Resident K/V pool, tried and removed" |
| 2-bit `q2_1` V cache | old `0008` | removed 2026-12-07 | top-token prob 0.634 -> 0.432; saves only ~735 MiB RAM at 600k, no VRAM | PS "Tried and removed 2026-12-07" |
| Router lookahead (`--moe-hybrid-lookahead N`) | 0002 | 2026-11-26 | residency 62 -> 81-88 %, but decode 3-8 % slower in every pairing | MH "Router lookahead" |
| Router lookahead again on b13043 | 0002 | 2026-12-09 | 37.2 vs 37.6 and 62.1 vs 62.5 t/s (off / 4): no gain | PS "Measured on b13043 the same day" |
| No host wait before the prompt expert copy callback | 0002 | 2026-12-09 | prompt steps 795 -> 770 ms, within noise | PS "Measured on b13043" |
| Larger slot pool 6,900 MiB at 5 x 150k | profile | 2026-12-09 | passed the 11,650 MiB limit (5,952 peaks 11,001) | PS "Measured on b13043" |
| Doorbell: decode step as one device graph, CPU experts via a mailbox in mapped host memory (`LLAMA_MOE_DOORBELL`, `_THREADS` / `moe_doorbell`; + dedup off) | 0002 | 2026-12-11/12; code removed 2026-12-16 | prefill 581 (+1 %, noise), RAM +3.5 GB, CPU 0.42 s/token | PS "Knob batch", PS "`0011`" |
| Rebalance tuning env knobs (`LLAMA_MOE_SWAP_DECAY / FLOOR / MARGIN / RATIO / STEPS`, setting `moe_swap_*`), measured as `moe_swap_steps 4` | 0002 | 2026-12-11/12; code removed 2026-12-16 | `moe_swap_steps 4`: prefill 508 vs base 573.8 / 574.3 t/s; no other value won. The defaults stay as constants (decay 0.7, floor 2.0, margin 1.5); ratio (off) and steps (off = every `swap_every` tokens) went with the knobs | PS "Knob batch" |
| Lossy skip of low-weight / low-rank CPU experts (`--moe-hybrid-skip-weight F`, `--moe-hybrid-tail-skip N`, settings `moe_hybrid_skip_weight` / `moe_hybrid_tail_skip`; the build default was 0.04 / 6, the profile ran 0 / 0) | 0002 | 2026-11-26; code removed 2026-12-16 | skip 0.04/6: 61.4-66.6 vs exact 62.0-62.9 tok/s: no gain for a changed answer. 2026-12-08: a forced 0.06 / 3 floor on multi-row generation batches (MTP verify, several slots) had made 0 lossy there, fixed before the removal. With the code gone the hybrid is always exact | MH "Exact mode costs nothing now", PS "2026-12-08 LMCache with a draft context" |
| Qwen4 DFlash2 mean tap (target features = mean of the residual streams at the top of the layer, `LLAMA_QWEN4_DFLASH_TAP=mean`, setting `dflash_tap`) | 0006 | 2026-12-12; code removed 2026-12-16 | 5 x 150k: 19.5 vs 26.1 tok/s per slot, acceptance 37.5 vs 52.3 % against the gated attention-input tap (the default, kept) | OWNER, PS "DFlash2 acceptance, 2026-12-12" |
| `ubatch 4096` | profile | 2026-12-11/12 | prefill 559 vs base 573.8 / 574.3 t/s, measured in Vantage Quiet (GPU power capped, prefill ~1/3 of full power) on b13186: retest at full power, alone and with `GGML_CUDA_FA_QLOAD=1` | PS "Knob batch"; 2026-12-16 retest at full power together with QLOAD and the memory switches: kept, live (profile `ubatch_size` 4096) |
| `ubatch 8192` (batch 8192) at full power, with QLOAD and the memory switches | profile | 2026-12-16 | 5 x 150k at 5,600 MiB experts, against ub 4096 at the same size: prefill 1,289 vs 1,284 t/s (equal); per prompt step +3..4 % with 1-2 slots reading, -2 % with 5; generating slots wait 3,445 vs 1,800 ms per prompt step; experts on GPU 86.1 vs 88.3 % (the larger prompt arena lends fewer slots); VRAM peak +330 MiB. At 4096 the step is dominated by per-token work (attention over 100k+ context, experts), so doubling the chunk spreads little fixed cost. Kept 4096 | `data/bench/d1216/ub`, `slots` |
| Larger expert slot pool than 5,952 MiB (the room `moe_lend_small_pools` frees) | profile | 2026-12-16 | 5 x 150k, all features on: experts on GPU 88.3 / 89.0 / 89.3 % at 5,600 / 5,952 / 6,336 MiB, VRAM peak 10,738 / 11,012 / 11,428 (margin 912 / 638 / 222). The prefill and acceptance gaps between sizes come from the lend layout changing the greedy text (acceptance 71.6 / 72.9 / 77.7 %), not from the slots; prompt chunk rates were equal. Not worth the thin margin: the live auto-size (6,144) stays | `data/bench/d1216/slots`, `fp_all2` |
| `prompt_defer_steps 16` | 0005 | 2026-12-11/12 | prefill equal, CPU 0.55 s/token, 12.1 Wh | PS "Knob batch" |
| Prompt chunk while other slots generate: a prompt batch capped at the generated tokens + N (`--prompt-gen-chunk N` / `prompt_gen_chunk`, tray "Prompt Chunk while Others Generate") | 0005 | 2026-12-16; code removed 2026-12-16 | 5 x 150k: N = 2048 cut the wait per prompt chunk 1764 -> 1034 ms (-41 %) and lifted the slowest slot in round 1 from 11.6 to 19.2 t/s (+65 %), but prefill 1076 -> 1010 t/s (-6 %); N = 2048 with prompt_defer_steps 4 was worse on all three. Total job: off 467 s for 7,373 tokens, gc2048 474 s for 6,998, gc2048 + defer 4 498 s for 7,680: off is fastest in total, gc2048 only evens out the slots; the owner wants the fastest total | `server-context.cpp` n_batch_fill (removed) |
| Decode / verify at depth: copy only the claimed K / V rows from RAM in the chunked conversion (`GGML_CUDA_KV_HOST_ROWCOPY` / `kv_host_rowcopy`, tray "RAM Cache: Copy Claimed Rows Only") | 0003 | 2026-12-13; code removed 2026-12-16 | the chunked path runs only with `GGML_CUDA_FA_CHUNK_ROWS` set (off), so the knob changed nothing (5 x 150k steps 144.4 vs 143.2 ms off); the mapped path's padded decode gather (Q9 317244da2) was exact (greedy hash equal) and no faster either (steps 141.4 / 143.0 vs 141.6 / 141.8 ms, round 2 58.0 / 57.7 vs 57.8 / 54.2). The path trace showed decode at 150k already gathers ~10 MiB; `GGML_CUDA_KV_HOST_DEDUP` (on) is what cut the decode gather later | Q9 `g-B` e07d2e8 |
| Adaptive draft length, all modes (`--spec-adaptive accept / cost / joint / budget`, `--spec-budget-cap N`; the verify cost table, the joint row allocator and the budget cutter in `common/spec-adaptive.*`; settings `spec_adaptive` / `spec_budget_cap`, tray "Adaptive Draft Length" / "Budget Max Rows per Slot") | 0006 | 2026-12-04..16; code removed 2026-12-16 | budget at 5 x 150k (`data/bench/d1216/bf`, 2026-12-16): generation 25.0 t/s vs base 38.8 / 39.7 (-36 %), prefill 1,328 vs 1,346 / 1,374 t/s, GPU 15.08 vs 14.20 Wh; budget round 1 at 5 x 4k: 27.2 vs 54.2 t/s per slot (2026-12-12); joint: prefill equal, CPU 0.45 vs 0.34 s/token (2026-12-11/12); accept / cost: worse than fixed-length MTP 2 + ngram-mod (2026-12-04, no number given). The fixed-length path (`--spec-draft-n-max`) stays | PS "Knob batch", PS "2026-12-04" |
| `spec_ngram_mod_n_max 16` | profile | 2026-12-11/12 | steps faster (377-491 vs 600+ ms) but prefill 510 | PS "Knob batch" |
| `kv_index_vram=pooled`, full-size copy | 0003 | 2026-12-11/12 | over the VRAM limit at 5,952 MiB experts (guard kill at 11,666); replaced by the compact copy 2026-12-14 (on) | PS "Knob batch" |
| `GGML_CUDA_KV_HOST_DISTINCT=2` (always, not only past 320 MiB) | 0003 | 2026-12-11/12; mode 2 code removed 2026-12-16 | 537 vs 574 t/s (mode 1) | PS "`0003` fix" |
| Cost mode cutting n-gram drafts | 0006 | 2026-12-04 | cut n-gram drafts to 3; fixed to cap model drafters only (the mode itself was removed 2026-12-16, row above) | PS "2026-12-04" |
| MTP depth 1 / 3, p_min 0.5 / 0.75, q8_0 draft KV, accept / cost modes | profile, 0006 | 2026-12-04 | all worse than MTP 2 + ngram-mod (numbers not given) | PS "2026-12-04" |
| MTP depth 3 / 4 and a q4_0 draft cache at larger slots | profile | 2026-12-05 | worse again (numbers not given) | PS "2026-12-05" |
| q8_0 MTP draft cache | profile | 2026-12-08 | +1,350 MiB VRAM, decode 14 % slower | PS "2026-12-08 generation hint" |
| MTP 3 / MTP alone / DFlash2 RadixArk (agent sampling) | profile | 2026-12-12 | 36.2 / 33.1 / 19.0 t/s vs 42.4 for MTP 2 + ngram-mod | PS "Agent sampling, 5 x 150k" |
| `draft_n 4` with DFlash2 + ngram | profile | 2026-12-12 | 26.7 t/s (+2 %), the rest about the same; kept 3 | PS "Winner" |
| `draft_n 4` / `5` re-tested with probabilistic drafts + block verify | profile | 2026-12-15 | 5 x 150k (agent, 768 tok, `data/bench/d1215/dn`, `base dn4 dn5 base`): round2 77.4 / 76.3 vs base 88.7 / 77.9 t/s, acceptance 48 % / 44 % vs 60 %, mean accepted run 5.3 / 5.1 vs 5.8, CPU and energy equal: the extra draft tokens are mostly rejected; kept 3 | this row |
| Local 106 MB `dflash2/` file | profile | 2026-12-12 | not the 411 MiB RadixArk Q8_0 (stripped or incomplete): not used | PS "Agent sampling" |
| `spec_draft_n_ubatch 1024` | profile | 2026-12-07 | read prompts no faster, +400 MiB | PS "2026-12-07 session results" |
| Fill on Miss (`--moe-hybrid-fill N`, with `--moe-hybrid-fill-spec D` weighing draft-token misses by D^t; settings `moe_hybrid_fill` / `moe_hybrid_fill_spec`, tray "Fill on Miss" / "Fill: Draft Position Decay") | 0002 | 2026-11-24..2026-12-16; code removed 2026-12-16 | sim: LRU fill 64.3 -> 58.7 % resident, score admission 64.3 -> 65.1 % (2026-11-24); fill 8 "much worse" (2026-12-05); 2026-12-16 fill 2 + fill-spec 0.5 at 5 x 150k aborted in the first steps at `llama-moe-hybrid.cpp:246` `GGML_ASSERT(l.exp_in_slot[m.s] == m.y && l.slot_of[m.x] < 0)` (the fill admission and the rebalance plan were made from the same pre-state and conflicted); fill-spec never measured. `tools/moe_route_sim.py` keeps the fill policy as a simulation | [MH 8](moe-hybrid.md#8-additions-of-2026-11-24-ideas-from-inferzero-and-freetoken), PS "Same day, second pass" |
| Fill on Miss 8; swap 2/64 and 4/96 | 0002 | 2026-12-05 | worse hit rates than 4/48 (fill 8 "much worse") | PS "Same day, second pass" |
| Swap every 32 / max 32 (old setting) | 0002 | 2026-11-26 | 43.9 vs 47.5 tok/s for 8/32 | MH slot policy |
| Slots per layer shared out by long-run routing (67..133) | 0002 | 2026-12-05 | same hits | PS "Same day, third pass" |
| Half-life on prompt routing counts (2048..32768) | 0002 | 2026-12-05 | noise, nothing on top of prompt-all | PS "Same day, third pass" |
| Routing counts per output phase (think / answer / tool) | 0002 | 2026-12-05 | 87.3 % vs 87.4 % hits | PS "Same day, third pass" |
| First dedup version (copy-out on the device stream) | 0002 | 2026-12-08 | 3-5 % slower | PS "2026-12-08 experts once in memory" |
| Experts in pageable memory (`--no-host`) | upstream flag | 2026-12-08 | prompts 40 % slower (403 -> 245 tok/s) | PS "2026-12-08 generation hint" |
| Chunked f16 conversion as default | 0003 | 2026-12-08 | prompt 417 -> 403, decode 31.8 -> 30.4; 5 x 170k prefill -12 %: kept off | PS "2026-12-08 chunked f16 conversion" |
| Chunked re-pooling gather | 0003 | 2026-12-08 | did not lower the peak: dropped | PS "2026-12-08 smaller prompt arena" |
| Per-token lists off / pool trim off | 0003, 0004 | 2026-12-07 | same speed (49-55 tok/s), lists off +~900 MiB: both stay on | PS "2026-12-07 session results" |
| `--image-min-tokens 1024` | upstream flag | 2026-12-08 | CER 0.032 -> 0.064, 10 -> 25 s per image: left unset | PS "2026-12-08 `--image-min-tokens 1024`" |
| `cache_idle_slots` with several slots on one unified cache | upstream flag | 2026-12-08 | lost four conversations, each re-read for 3.5 min: keep off | DEV "One conversation cache per model" |
| Batch 8192 / ubatch 4096 at 600k, 3 slots | profile | 2026-12-06 | 8192 read no faster than 4096; ubatch 4096 plan 15.5 GB does not fit | PS "2026-12-06" |
| mmap weights for the lookup-table model | profile | 2026-12-04 | prompts 3.3x slower (690 vs 2,250 tok/s) | DEV "Lookup-table models" |
| Four-row Q4_K / Q5_K CPU kernels | 0007 | removed 2026-12-04 | 13-29 % slower than single-row | PS "b12973 was rebased" |
| `vpgatherdd` IQ3_S variant | 0007 | 2026-12-08 | 1,221 us on one core, slower than upstream | PS "2026-12-08 IQ3_S CPU row kernel" |
| Sign-mask lookup tables in IQ CUDA dot products | 0004 | 2026-11-26 | exact, but 10 % slower on every IQ type | MH slot policy |
| Fused add + norm + q8_1 quantize | 0004 | 2026-11-26 | upstream fuses most; rest ~1 %: dropped | MH slot policy |
| Message-boundary checkpoints | 0005 | 2026-11-26 | upstream b12723 already checkpoints at the last user message | MH slot policy |
| LMCache blend / compress / async-save flags | 0005 | removed 2026-12-08 | set nothing (never implemented) | PS "Cleanup 2026-12-08", MH 3.1 |
| Old LMCache (zstd, restores past `n_past`) | old `0005` | replaced ~2026-10-19 | wrong text possible on recurrent models; rewritten | MH 3.1 |
| Old MoE cache modes: CPU-miss, promotion, foresight, PCIe share, tail skip, route bias, prewarm | old `0003` | dropped ~2026-10-19 | 35.6-38.2 tok/s vs static 54.6 (2026-10-14); none measured faster | SP "Revision after reading our base", MH 3 |
| Draft KV out of checkpoints (upstream PR #29509) | old `0004` | dropped ~2026-10-19 | no MTP in use then (no number) | MH 3 |
| Basalt: int8 K/V, elastic K/V, next-layer router warm-up, cumulative draft rule | ideas | 2026-12-05 | lossy / moot with kv_host / equivalents measured slower | PS "Benchmarks here are not deterministic" |
| NVIDIA driver profile settings (max performance, Force P2 off) | environment | 2026-11-24..26 | no measurable effect; the power budget matters | [PWR](laptop-power-tuning.md#the-finding) |

---

## Written 2026-12-12..14, built on b13258 (rebased 2026-12-14, no conflicts), model A/B pending

Round 1 of the 5 x 4k A/B (agent sampling, 140 W, one run each, per-slot tok/s / all slots / prefill): profile B 54.2 / 88.4 / 586, xn kernels off 58.5 / 93.5 / 552, xn on with tiled from 8 42.6 / 89.0 / 557, probabilistic + block 45.3 / 83.9 / 577, budget 27.2 / 83.8 / 561. All inside this test's run-to-run spread; rounds 2-3 and the 5 x 150k runs (data/bench/d1212/n1/run.sh) decide. At 5 slots x 4 draft rows an expert gets about 0.6 tokens per step on average, so the xn kernels have little to do while generating.

| Feature | Group | Flag / setting / env | Status | Measured result | Details |
|---|---|---|---|---|---|
| Multi-token CPU MUL_MAT_ID kernels for 25 types (2, 3, 4, 8 tokens per expert; 7 = 4 + 3) and a measured per-type crossover to upstream's tiled path | F | `tools/gen_vec_dot_xn.py`, `tools/vec_dot_xn_wins.json`; `GGML_CPU_VEC_DOT_XN=0` off / `cpu_vec_dot_xn`; `GGML_CPU_XN_TILED_FROM=N` (8 = upstream) / `cpu_xn_tiled_from`; `GGML_CPU_MMID_STATS=N` stats / `trace_mmid_stats` | kernel-measured; model A/B 2026-12-15 (5 x 150k, agent, 768 tok, `data/bench/d1215/xn`): on round2 79.5 / 86.4 vs off 76.3 t/s, `n=20` 108.8 (n=53) vs 129.1 ms (n=6), server CPU 0.15-0.17 vs 0.17 s/token, GPU 14.8 vs 15.0 Wh, acceptance / VRAM / RAM equal: kept on | bit-identical to the single-row path (432 cases). 3 rounds, 8 threads, us/token vs single-row: IQ3_S 0.56 / 0.46 / 0.39 at 2 / 3 / 4 tokens, IQ3_XXS 0.61 / 0.51 / 0.46, Q4_K 0.90 / 0.79 / 0.74; Q2_K never wins (only 8 on), Q8_0 only 2 and 8. At 8 tokens xn is 0.40-0.91 of upstream's tiled time (IQ3_S 0.48, IQ3_XXS 0.61, Q4_K 0.40), so tiled now starts at the crossover: Q4_K / Q2_K 65, Q6_K / Q4_0 33, IQ3_S / IQ4_XS / Q3_K / Q5_K 17, IQ1 / IQ2 / IQ3_XXS 9 (one round at 16 / 32 / 64) | Q9 `g-F` 261ad13; generator docstring |
| Probabilistic drafts + block verification at 5 x 150k (re-run 2026-12-15) | E | `spec_draft_sampling=probabilistic`, `--spec-verify block` | **on (profile) since 2026-12-15** | 2026-12-15 `base pd base` (~116 W, `data/bench/d1215/pd`): round 2 94.5 vs 78.5 / 79.5 t/s (+19 %), med slot 34.6 vs 27.0 / 29.5 (slowest 23.9 vs 18.9), accept 69.8 vs 53.5 / 55.8 % (len 7.29 vs 5.17 / 5.97), CPU 1,085 vs 1,199 / 1,249 s, 14.58 vs 15.19 / 15.22 Wh, step<=24 99.3 vs 95.8 ms (earlier low-power `d1214/chunk2` was within noise) | PS "2026-12-15", `data/bench/d1215/pd` |
| ngram-suffix store shared across slots, hybrid gating with the model drafter | E | `--spec-suffix-global N`, `--spec-suffix-tau F` | built, A/B pending | unit test tests/test-spec-suffix-global.cpp | Q9 `wip-suffix` 60dd69d |
| HiDraft: DFlash drafter attends to far 64-token pages in host RAM (~2 GB at 5 x 150k q8_0) | E | `--spec-dflash-far-pages N` | built, A/B pending | target QSA pick not wired yet; +2 GB RAM puts 5 x 150k at about 30.4 GB, over the 30 GB server cap unless dedup covers the lent layers | Q9 `wip-hidraft` e6864e5 |
| Prefix log: one JSON line per request on prompt-cache mismatch | D | `--prefix-log FILE` | built, A/B pending (diagnostic) | - | Q9 `wip-prefix` a460472 |
| Checkpoint placement where the next prompt resumes, value-per-byte eviction | D | on (profile), with ctx_checkpoints 4 | 2026-12-16: placed 8 vs spaced 8 re-read 32.9k vs 39.7k tokens; 4 spaced re-read 88.5k. With the first user message as a fixed eviction point (same day), 4 placed re-read exactly what 8 placed do in every scenario (compaction 3 tokens) with half the checkpoint memory per slot (319 vs 639 MiB at most; 5 full slots 1.6 vs 3.2 GB): ctx_checkpoints 4 live | - | Q9 `wip-prefix` a460472 |
| LMCache restore fix: compare an entry with where the slot can really resume (get_reuse), not the shared token count | D | `--lmcache` | built, A/B pending (on with LMCache) | the bug re-read 13 requests / 273k tokens / 782 s slot time last night | Q9 `wip-prefix` 6c8f8bc, OWNER |
| Overlap trace: per layer, share of gathered rows the previous batch gathered too (CUDA graphs off) | B | `GGML_CUDA_KV_HOST_OVERLAP=N` | built (measuring only) | not measured; long contexts take the chunked path, the trace is there now | Q9 `g-B` 8b82a65..d1abb2a; 0003 header |
| Shared prompt prefix read once across requests (upstream's n_cmpl parent / child copy, for independent requests) | D | on (profile, 4096) | cache round 2026-12-16 (`data/bench/d1216/cs2`, `cs3`, chat endpoint, 28 requests over continue / compact / toolchange / rotate / parallel): v3 = lazy + one entry per conversation + placement + prompt share 4096 re-read 32.9k tokens vs 27.5k live, server RAM peak 19.9 vs 22.7 GB; checkpoint resume and slot lending bit-exact in deterministic mode (tuning guide, Pitfalls). On (profile) since 2026-12-16 | target: 5 identical ~20k prompts read concurrently at run starts (2026-12-11 night log: 13 run-start re-reads, part of 1,213 s) | Q9 `g-D` 1ecea8d; tools/server/server-prompt-share.h |
| AVX2 Q8_K activation quantiser (same bytes as the reference) | F | `GGML_CPU_Q8K_AVX2=0` off / `cpu_q8k_avx2` | built, A/B pending | 6.6 -> 2.2 ms per 2048 x 2048 floats, one thread; 1,990 blocks identical (tests/test-quantize-q8k.cpp) | Q9 `g-F` |
| MUL_MAT_ID skips activation rows no CPU expert reads (ids -1, experts on the GPU) | F | `GGML_CPU_MMID_SKIP_UNUSED=0` off / `cpu_mmid_skip_unused` | built, A/B pending | about 58 % of the down-projection rows at prefill; 60 MUL_MAT_ID cases identical | Q9 `g-F` |

---

## Ideas not done yet

| Idea | Source | Why not yet |
|---|---|---|
| Grouped expert kernel (one read per expert per step) | PS "`0011`" | second read of an expert in one step mostly hits L2 |
| GPU reads of missed experts straight from RAM | PS "`0011`" | would pin ~16 GB of host memory |
| Decode at depth (5 x 3-token step at 5 x 150k takes ~93-100 ms; was ~210-330 ms) | PS "Knob batch" | row copy: no gain (Tried and rejected, code removed). Compact `kv_index_vram=pooled` + `GGML_CUDA_KV_HOST_DEDUP` + `GGML_CUDA_MMID_CHUNK` cut `n=20` from ~150 to ~93-100 ms (2026-12-14). 2026-12-15 `opprof` (`slots=5, ntok=20`): GPU ops 120.6 ms (`FLASH_ATTN_EXT` 17.1 ms, `LIGHTNING_INDEXER` 7.95, `GET_ROWS` 5.60); `sprof` (`sched_prof`): CPU compute 28-35 ms + waits 22-35 ms + launch 11-22 ms. Chunked K/V copy + attention overlap was tried and rejected (2026-12-15); remaining candidates: cell-index GDN/conv kernels, `IQ2_S` CPU row kernel |
| CUDA graphs that change or cannot be used at depth | in-server A/B 2026-12-14 | per 500 computes at 5 x 150k: ~280 "changed" (0.4-0.6 ms each, run direct), ~8 "incompatible" (a MUL_MAT_ID that syncs, 17-20 ms); graphs on vs off 186 vs 211 ms per step. `GGML_CUDA_GRAPH_WHY=N` (Q9 745cd6e4f) counts what changed. Incompatible graphs left decode with `GGML_CUDA_MMID_CHUNK`; graph variants for the changed ones were rejected (below) |
| Faster gather of pooled keys from mapped RAM (one warp per 72-byte row, 16-byte loads) | research 2026-12-14 | the upstream get_rows kernel reads ~2.7 GB/s here (rows 576 bytes apart); maybe 3x. Moot if the compact VRAM copy fits |
| IQ2_S CPU row kernel (13 gate/up layers of the IQ3_XXS file) | PS "2026-12-08 IQ3_S CPU row kernel" | four-row version rejected 2026-12-15 (slower on one thread); see Tried and rejected |
| In-place indexer: 5 x 150k A/B (`VARIANTS="base inpl base"`) | PS "2026-12-15 in-place indexer test" | test case and exactness done 2026-12-15; the A/B needs full power. Target: the per-layer `GET_ROWS[128,187584]` (~5.6 ms of a 5 x 150k step) and its f32 buffer |
| Prompt compute buffer: mid-size FA conversion chunks (between whole and `GGML_CUDA_FA_CHUNK_ROWS`'s 8 slices) | breakdown 2026-12-15 (`data/bench/d1215/arena/summary.txt`) | breakdown done: the prompt graph lays out in 2,629 MiB, of which ~1.95 GB is the f16 K / V conversion reserved by one QSA FLASH_ATTN_EXT (the live tensors at the peak are only 330 MB: indexer selection 72, Q 64 + 32, l_last 64). Chunking that conversion was measured 2026-12-08 (arena 2,629 -> 964 MiB, prefill -12 %). Decode does not gain: `moe_hybrid_lend` already gives the arena to the last 13 layers' expert slots between prompt batches (819 MiB stay free for batches up to 64 tokens). Only a prompt-side gain is possible (fewer slots lent), so it needs a reason first: fewer, larger chunks than 12-08 |
| Benchmark prefill once: save the 5 x 150k slots (`--slot-save-path`) and restore them per run | plan 2026-12-15 | would cut each 5 x 150k run from ~12 to ~6 min; writes K/V to disk, needs the owner's OK (the LMCache disk tier stays off) |
| Fix the DFlash device-buffer path (`LLAMA_DFLASH_DEV`) | PS "DFlash2 acceptance" | crashes at 7 drafted, 1 slot; host copies used meanwhile. Gain is small: the host copies are ~40 KB per token, draft ctx 0.3 ms per step |
| Five fork commits (mmvf reduce, mmq-few clusters, wide Q8_0, copy kernel, PDL) + swiglu q8_1 write | PS "`0010` (2026-12-10)" | depend on fork changes in other groups' files |
| Fork's QSA speed commits on upstream's QSA code | PS "`0010` (2026-12-10)" | wait for the rebase after upstream's QSA merge |
| Layer-major prompt reading (PolyStrata) | PS "2026-12-07 session results", PS "`0010`-`0013`" | profile says ~10 % at most; a decode-loop rewrite |
| Raw-key half of the QSA index out of VRAM | PS "Same day, third pass" | 151 MiB at 200k; more slots measured no gain |
| MTP / draft context re-reads prompts in 256-token batches, f16 K/V (1,172 MiB at 600k) | PS "2026-12-07 (`0008`" | seen and open |
| Why the shared cell-list layout is ~1 GB larger | PS "2026-12-07 (`0008`" | not known; per-token lists work around it |
| Measure fused CPU experts, prompt-max, prefetch on / off, tool-call checkpoints | MH "Still to measure on the real models" | never measured on a model |
| Expert-union-aware verify window (draft length vs added misses) | [RX 4](research-expert-offload.md#4-top-8-ideas-we-have-not-implemented-benefit--effort) | not built; the nearest, `--spec-adaptive budget`, measured worse and was removed 2026-12-16 |
| Cache-conditional routing recipe; residency-aware verify expert limit | RX 4 | lossy; quality check needed |
| Multi-signal replacement score (frequency + average + router score + age) | RX 4 | gain unknown, noisy per the literature |
| Calibrated skip of missed experts (ACE); Expert Deferral (KTransformers) | RX 4, RM 4 | lossy; offline tables or graph changes |
| Draft-vocab subset head for the drafter (FR-Spec) | [RD ranked list](research-dense-offload.md#ranked-list-detail-in-section-8), SDB | the mechanism exists: `--spec-draft-head-subset[-ids]` (0001) applies to any draft context's head, DFlash2 included; needs a token-frequency ids file. Drafting is ~3 of ~43 ms per step, so low value |
| Async next-layer weight prefetch (PR #21067) for dense offload | RD ranked list | dense offload only; 0 on decode |
| Lazy KV (`--kv-grow`), VRAM-elastic cache (CUDA VMM segments) | [SPAR still not built](strata-parity.md#still-not-built) | L effort; low value on one 12 GB GPU |
| Hot-expert pinning by need, WDDM pin cap, large pages | SPAR, [SDB](strata-default-behaviours.md#prioritised-what-to-add-next) | experts are already pinned whole |
| CPU share of prefill batches (< 1,024 tokens) with an A/B gate | SPAR, SDB | designed for the old MoE cache; not ported to the hybrid |
| Prefill head alias (output head VRAM lent to prompts) | SDB | low value on 12 GB |
| MTP sliding window (draft layer attends last 32k) | SDB | not built |
| AVX2 Q8_K activation quantiser; skip quantising rows with no CPU work | SDB | built 2026-12-14 (see above) |
| Wave-partitioned prefill (each expert loaded once per ubatch) | [RM 4](research-moe-engines.md#4-techniques-strata-lacks-that-others-have-and-porting-into-llamacpp) | medium; prefill is device bound |
| SSD tier for experts | RM 4, SPAR | only for models larger than RAM |
