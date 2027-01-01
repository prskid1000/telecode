# Tuning a model on the patched llama.cpp

A playbook for the next model on this laptop, or a similar one. It reuses what the Qwen4-35B-A3B work of 2026-11-24 ..
2026-12-15 found, so the same experiments are not run twice. It is not a history. Per-feature numbers live in the
[feature catalogue](llama-feature-catalog.md); the full records in [llama-patch-series.md](llama-patch-series.md) (PS below).
Rows are linked, not copied.

Source keys: CAT = the catalogue, PS = the patch series record, DEV = [dev/llamacpp.md](dev/llamacpp.md),
MH = [moe-hybrid.md](moe-hybrid.md), TR = [tools/README.md](../tools/README.md), PWR = [laptop-power-tuning.md](laptop-power-tuning.md),
RD / RX / RM = the research docs (dense offload / expert offload / MoE engines, all dated 2026-10-14, literature, not measured here).

---

## 1. Machine and hard limits

**Hardware** (Lenovo Legion Pro 7 16IAX10H, PWR; RD section 1):

| Part | Value | Source note |
|---|---|---|
| GPU | RTX 5070 Ti Laptop, 12 GB GDDR7, 192-bit, ~672 GB/s, rated 140 W | spec sheet (RD); power from PWR |
| CPU | Core Ultra 9 275HX, 24 cores / 24 threads (8 P + 16 E, no SMT) | RD |
| RAM | 2 x 32 GiB DDR5-6400, 102.4 GB/s theoretical; real read bandwidth never measured (estimate 60-90 GB/s) | RD |
| PCIe | listed 5.0 x16, ~63 GB/s per direction theoretical; negotiated link never measured | RD; PS 2026-12-09 says "PCIe 5 x16" |
| Mapped host memory read by a kernel | 25-40 GB/s in 16-byte words, ~3 GB/s byte by byte | PS 2026-12-05 |
| Model drive | D: Micron 2450, ~2.6 GiB/s | PS "`0007` fast model load" |
| GPU interrupts | one MSI vector, pinned to E-cores 2-3 by the OS (Interrupt Affinity Policy, since 2026-12-17); Windows put it on core 0, a P-core in llama's mask | PS 2026-12-17; `docs/laptop-power-tuning.md` |

**VRAM: stay at or below 11,650 MiB for the whole GPU** (desktop, the Android emulator and the server together).
- Why: dedicated GPU memory near 11.7 GB (Task Manager GiB, = 11,981 MiB in nvidia-smi) hard-crashes the machine (bugcheck
  0x20001, three times; TR). The 27B with MTP crashed it 3 times near 11.9 GB (DEV).
- The guard: `llamacpp.vram_ceiling_mib` (11,700 in the profile) kills llama-server above that level, checked every 0.5 s from
  the spawn (DEV, CAT [outside the patches](llama-feature-catalog.md#outside-the-patches-telecode-settings-that-shape-the-profile)).
  `tools/vram_guard.py` is a second, independent watcher.
- The 27B with MTP needs a ceiling below 10.8 GB in tests (CLAUDE.md).
- The WDDM budget is lower than the card: 11,176 of 11,944 MiB here (DXGI), and the VMM pool aborts above it, so telecode sets
  `GGML_CUDA_DISABLE_VMM=1` on Windows. The WDDM budget is not a CUDA limit: a no-model probe held 11,543 MiB at full speed
  (PS "`0008` VMM switch", DEV).
- The Android emulator takes ~3.4 GB of VRAM: close it before a test (TR).

**One server at a time.** Never two llama-servers (TR, CLAUDE.md). `LlamaSupervisor` owns it (rule 4).

**Server RAM: 25 GB ceiling** (owner, 2026-12-17; was 30 GB). `vram_guard.py --ram-limit-mib` enforces it in tests (TR). Owner's rule: below 25 GB, never
trade speed for RAM (a RAM saving is only a win at equal speed; see the measuring rules in PS
[Measuring a tweak](llama-patch-series.md#measuring-a-tweak-rules-owner-2026-12-11)). Reference points: the profile at 5 x 150k
ran at 28.3 GB with DFlash2 vs 30.0 GB with MTP (2026-12-12); 5 slots without dedup needed 32.3 GB (2026-12-08); after the cache
settings of 2026-12-16 the profile peaks at 22.3 GB (5 x 150k, full power, 2026-12-17), under the 25 GB ceiling by ~2.7 GB.

**CPU threads & synchronization.** `threads` 8, `threads_batch` 8, `cpu_mask` c03c03, `cpu_strict` on, `prio` 1, `poll` 0, `poll_batch` 0, `win_process_priority` above_normal, `cuda_sync_mode` blocking (`GGML_CUDA_SYNC_MODE=blocking`), `async_decode` true (`LLAMA_SERVER_ASYNC_DECODE=1`), `thermal_pace` true (`LLAMA_SERVER_THERMAL_PACE=1`) (`settings.json` / `profiles/275hx-5070ti-64gbram.json`; lowered from `prio 3, poll 100` on 2026-12-21 to stop spin-wait P-core hogging across co-located agent processes and GPU cross-load power steal, with blocking WDDM GPU sync + event-driven idle timers).
Mask 0xc03c03 = logical CPUs 0, 1, 10, 11, 12, 13, 22, 23. PS (2026-12-08) calls them the P-cores; RD (2026-10-14) could not
confirm which logical CPUs are P-cores. Decode is CPU-bound on the missed experts: other processes on those cores halve it
(PS 2026-12-04). Time a CPU kernel pinned to one P-core and with 8 threads before keeping it (DEV).

**Power mode.** Speeds compare only inside one session and one power mode.
- Full power: Legion Custom mode with "GPU to CPU Dynamic Boost" 0 W; check `nvidia-smi` shows 130-141 W, P0, memory 14,001 MHz
  during decode. With the 25 W default the GPU sat at ~95 W, P4, 9,001 MHz (PWR, 2026-11-24..26).
- The 2026-12-12 drafter A/B ran at 140 W on AC (PS "DFlash2 acceptance").
- Vantage quiet mode holds the GPU at 45 W, 1.1-1.3 GHz of 3.09 GHz (PS knob batch 2026-12-11/12). A weak charger gave ~44-46 W
  (PS 2026-12-05, 2026-12-06). Battery drained 53 -> 34 % on AC in quiet mode during a 2.5 h batch.
- Kernel / CPU-side wins are larger at full power: re-check them there (PS measuring rules).

**Settings that do not change without the owner:**
- context is never reduced (profile: `ctx_size` 1,000,000 shared across `parallel` = 5 active/warm KV slots matching `proxy`; `parallel=8` calibrated at `11,661 MiB` VRAM in `moe-auto-calib.json`, right against the `11,650 MiB` guard, whereas `parallel=5` stayed at **`10,665–10,714 MiB`**);
- `kv_unified` on (upstream QSA row lists work only with a unified cache or one slot, PS b12973 entry; and 3 slots on a
  non-unified 200k cache overflowed, PS 2026-12-06);
- `ubatch_size` >= 2048;
- the sampling temperature (inference defaults 1.0 / top_p 0.95 / top_k 20);
- LMCache tiered config (`275hx` profile since 2026-12-20..31, tuned `lmcache_ram_mb` `4096` / `ctx_checkpoints` `3` for `qwen4-35b-a3b` 2027-01-01): `lmcache_ram_mb` 7168 default (`4096` on `qwen4-35b-a3b` for `190k` fan-outs, `Mooncake` 64 KiB block dedup across `state`/`state_dft` + `KVSET` reclaim + chunk-hash Radix Trie + `has_trunk_cover` anti-spill / trunk preservation), `lmcache_ram_compress` true (**measured 2026-12-26 (`ram_t1` vs `ram_base`)**: bit-identical `14/14`, `max|dp1| = 0.000`, lower rotate RAM `12,081` vs `12,192 MiB`, faster `continue` `5,400` vs `5,925 ms` and `compact` `4,170` vs `4,712 ms`; by contrast `ram_t2`/`ram_t3` with `LLAMA_KV_HOST_LOWBIT=kivi_q2` + `LLAMA_KV_PRUNE=r-kv` + `hybrid_q8` drifted outputs `0/14` and slowed `continue` to `11,169 ms`), `lmcache_checkpoints` 2 (`SplitZip CKZ1` lossless `BF16` checkpoints **38.7 MiB** compressed vs 49.9 MiB raw), `lmcache_min_tokens` 8192, `lmcache_disk` true (`disk_max_mb` 24576, `disk_idle_sec` 300, `disk_min_tokens` 32768, `disk_min_delta` 8192, `disk_spill` true with `disk_ghost`, `disk_preload_pct` 50, `disk_strip_checkpoints` true, `lmcache_disk_chunk_mb` 16, `lmcache_impress` true, `idle_flush_sec` 60), `ctx_checkpoints` 3 on `qwen4-35b-a3b` (with `skip_coarse_tail` + `need_tail_ckpt` `>= 2048` + `TAIL_SEP=192`), `slot_tool_ttl_sec` 20. **2026-12-31 validation (`b_p5_impress_lw` vs `b_p5_cur` at `ctx=1M, parallel=5`)**: enabling `--lmcache-impress --lmcache-disk-chunk-mb 16 --live-weights --routing-trace` gave **21/21 bit-identical** outputs (`0.000e+00 max|dp1|` over 672 aligned tokens), `99.97%` token reuse in `rotate` (`304,882 / 304,978`, `160,222` tokens restored, `0` failures), `15,501 MiB` peak RAM, `10,714 MiB` peak VRAM, and slightly faster `rotate` (`4,633 ms` TTFT / `7,974 ms` wall vs `4,901 / 8,208 ms`). **2027-01-01 `190k` parallel check (`par10_190k_s5_v2` vs `par10_190k_s5`, `slots=5, parallel=10, ~190k`)**: redundant `0.0 tokens saved` tail checkpoint evictions `10 -> 0`, `ckpt_held_max` `4 -> 3` (`821.8 -> 616.4 MiB`), `190k` disk spills `2 -> 0`, peak server RAM `30,137 -> 29,300 MiB` (`-837 MiB`), peak VRAM `11,087 -> 11,053 MiB`, preserving `184,956` reused tokens (`lmc_restores = 5`, `102,745` tokens).
- **TeleLab Lean Surgery defaults** (`/lab`): `lean=true` caps `ctx_size=65536`, `parallel=1`, disables `lmcache` (`0` stale RAM vs `7,168 MiB`), and omits `mmproj`/`draft`/`ngram` shard (~`17.5 GiB` host RAM vs `~30.2 GiB` full profile).

---

## 2. Where memory goes

**Weights (MoE in hybrid mode).** `moe_hybrid` turns on `--cpu-moe`: every expert stays in pinned host memory, and each layer
keeps the same number of expert slots in VRAM (`--moe-hybrid-mib`); the CPU computes the misses while the GPU runs the hits
(MH section 2, CAT [0002](llama-feature-catalog.md#0002-moe-hybrid-group-a)).
- Slot count per layer = slot MiB / bytes of one expert across every layer, minus one spare. Below `n_expert_used - 1` slots the
  patch refuses (MH 2.1). A cache with fewer slots than experts per token thrashes (GLM-5.3-Flash 15.1 -> 3.6 tok/s, RM).
- Scale: 5,952 MiB of slots = ~110 of 256 experts per layer on the 35B IQ3_XXS file (PS 2026-12-08).
- Auto Slot Memory (`moe_hybrid_auto`): the configured `moe_hybrid_mib` is a ceiling (6,144 in the profile; 6,600 passed 11,650 MiB when unscaled in `d1215/live`), the gate picks the
  Trust order: the per-PID NVML peak this exact setup reached before (`data/moe-auto-calib.json`, `pid_vram_mib()` excludes external app spikes and ignores ceiling-breach / unload samples), then llama-server's dry-run plan + overhead + 256 MiB for a draft context, then the GGUF estimate (DEV "Expert-slot auto size"). At `parallel = 8, ubatch = 4096, moe_hybrid_mib = 5952`, clean GPU peaks `10,395 MiB` at load (`p8_5952`) and `11,423 MiB` at `5 × 190k` (`p8_5952_n5_190k`: Round 2 `12.8 s`, `99.86%` reuse, `233.3 t/s` aggregate, `22,563 MiB` RAM). Delete the calib entry to measure again.
- Experts once in memory (`moe_hybrid_dedup`): host keeps only the experts that are not in a slot, for layers whose slots are
  never lent. RAM 32.3 -> 28.6 GB with decode 41.3 -> 45.9 tok/s (2026-12-08). Needs pinned host experts (no mmap).
- Experts must be pinned: pageable (`--no-host`) read prompts 40 % slower (403 -> 245 tok/s, 2026-12-08).
- Lookup-table models (a `per_layer_token_embd` over 4 GiB): `table_memory` disk = 18.8 GB RAM at full speed; ram = 29.8 GB, no
  faster; mmap weights read prompts 3.3x slower (DEV "Lookup-table models", 2026-12-04).
- Smaller quant = more experts per MiB: the IQ3_XXS file (experts 11.7 GiB vs 16.8) gave 93-96 % hits vs 80-90 %, peak 10,109 vs
  10,487 MiB, RAM 23.5 vs 28.0 GB, load 14.6 vs 28.8 s (PS 2026-12-06).

**KV cache.**
- `cache_type_k` / `cache_type_v` q4_0. A 2-bit V cache was lossy and saved RAM only (rejected list).
- `kv_host`: K/V in pinned host memory mapped into the device. Frees VRAM for slots: 61-75 % hits / 87 tok/s -> 87-92 % /
  114-120 tok/s at the same peak (with lending, 2026-12-05); 500k loads. Cost: decode ~20 % slower at ~100k than K/V in VRAM at
  equal slots (CAT [0003](llama-feature-catalog.md#0003-qwen4-attention-memory-group-b)).
- Indexer cache (Qwen4 QSA): 1,584 B per cell, 302 MiB at 200k, 755 MiB at 500k (PS 2026-12-05 third pass). Under `kv_host` it
  lives in mapped RAM. `kv_index_vram=pooled` keeps a compact device copy of the pooled keys, one 72-byte q4_0 row per pool slot
  (kpool 4), on in the profile since 2026-12-14: 5 x 150k decode step 148-151 -> 119-127 ms, prefill equal, peak 11,107 vs
  10,911 MiB; the live profile at 6,144 MiB of slots peaked 11,355 MiB. Greedy output equal to the full copy. The first version
  (one row per cache cell, 720 MiB at 1M) passed the 11,650 MiB limit at 5,952 MiB of slots.
- Multi-slot memory knobs, all on in the profile: `kv_index_unshared` (plan at 600k / 3 slots 10,395 -> 9,436 MiB),
  `kv_rows_per_token` 258 (gen-batch reserve 1,466 -> 558 MiB), `cuda_pool_trim_mib` 32 (3 x 190k peak 11,447 -> 10,028 MiB
  together with the others), chunked indexer (arena 4,290 -> 2,770 MiB at 1M). All in CAT 0003 / 0004.
- `cache_idle_slots` must stay off with several slots on one unified cache: it lost four conversations at 5 x 193k (DEV).

**Prompt arena and lending.** `moe_hybrid_lend` makes the compute buffer a view into the slot memory: a prompt batch borrows
the last layers' slot banks and they are refilled after; the draft context computes in the same memory (PS 2026-12-05). A lent
layer keeps all its experts in RAM, so a larger arena = more lent layers = less dedup. Lend sizing walks 48 fill levels at start
(~0.5 s).

**Drafter memory.**
- MTP context: ~1.3 GB here (DEV); its K/V is f16, 1,172 MiB RAM at 600k (PS 2026-12-07). A q8_0 MTP draft cache cost
  +1,350 MiB VRAM and 14 % decode: f16 stays.
- The draft context inherits the main ubatch: keep `spec_draft_n_ubatch` 256, or MTP takes a 2,100 MiB compute buffer at ubatch
  2048 (PS 2026-12-04). 1024 bought nothing for +400 MiB.
- DFlash2 Inco AI Q8_0 instead of MTP: VRAM 10,973 vs 11,349 MiB, RAM 28.3 vs 30.0 GB at 5 x 150k (2026-12-12).
- LMCache with a draft: +37 MiB draft state at 15k (~2.5 KiB per token); an entry was 171 MiB at 15k (PS 2026-12-08).
  DeltaNet checkpoints: 68 MiB each (DEV).

**Sizing a new model.**
1. `python tools/vram_plan.py MODEL --ctx N --set key=v1,v2 -- extra args`: llama-server's own plan, no weights loaded. Real peak
   = plan + ~450 MiB for the CUDA runtime (TR). A draft context used 315-423 MiB more than planned (DEV).
2. Plan for the whole GPU: desktop + server peak at or below 11,650 MiB.
3. Peaks rise with depth and slots: 5,952 MiB of slots peaked 11,001 MiB at 5 x 150k vs 9,923 at 5 x 8k (PS 2026-12-09). Plan at
   the full context and slot count, not at a short prompt.
4. Measure RAM at full depth too: 3 x 193k took 29.3 GB (2026-12-06), 800k / 4 slots 30.2 GB (2026-12-07).

---

## Anatomy of a decode step

Measured on the Qwen4-35B profile (DFlash2 + ngram-mod, `draft_n` 3, block verification), 2026-12-13..14. One step = one draft
pass, one target pass over every busy slot's drafted tokens (up to 4 per slot, so a 5-slot step is a 20-token batch), the draft
context's update. At depth the target pass is all but the whole step: ~144 ms = draft 5 + target 137 + draft context 1.5 ms
(5 x 150k, 140 W).

**Shallow vs deep, all 5 slots generating** (`GGML_SCHED_PROF`, medians per decode graph, ms):

| | 5 x 4k (CPU 58 %) | 5 x 150k (CPU 97 %) |
|---|---|---|
| Decode graph total | 60.8 | 97-148 |
| CPU compute (missed experts, 41 of 82 splits) | 24.7 | 23-41 |
| Device launch (host time in `graph_compute_async`, hidden syncs included) | 18.1 | 7-20 |
| Waits (CPU idle while the GPU works) | 13.2 | **50-85** |
| Input copies (includes waits, see "Reading the profilers") | 3.5 | 2.5-3 |

Shallow, the step is CPU and launch bound; deep, it is GPU bound and the CPU waits. So a CPU kernel win shows at 4k and
vanishes at 150k, and a GPU attention / indexer win shows only at depth.

**Where the GPU time goes at 5 x 150k** (`GGML_CUDA_OP_PROFILE=2` with graphs off, so ~1.8x inflated; read the shares, not the
sum): 255.6 ms per step = GET_ROWS 53.1 (the QSA indexer's gather of every pooled key, ~1.0 ms per call, 5 slots x 10 layers, from
mapped host memory), FLASH_ATTN_EXT 52.5, q8_0 matmuls 24.2, MUL_MAT_ID 22.2 (iq3_s 13.1, iq1_m 5.5, iq2_s 3.6), lightning
indexer 9.8, bf16 matmuls 7.4, top-k 3.2. The pooled-key gather reads 72-byte q4_0 rows 576 bytes apart over PCIe at ~2.7 GB/s:
it was the largest single item at depth; the compact `kv_index_vram=pooled` (2026-12-14) moved it into VRAM.

**The 5 x 150k step on 2026-12-14** (n=20, all 5 slots generating, in-server A/B where marked):

| Change | ms per step | Note |
|---|---|---|
| morning, profile as of 2026-12-13 | ~150 | |
| compact pooled keys (`kv_index_vram=pooled`) | 119-127 | two runs, off = 148-151 |
| IQ1_M MUL_MAT_ID in MMVQ chunks (`GGML_CUDA_MMID_CHUNK`) | ~108 | in-server A/B over 3 runs: -9 %, -1.7 %, +0.7 % |
| K/V gather copies each distinct row once (`GGML_CUDA_KV_HOST_DEDUP`) | 109.7 -> 92.6 | in-server A/B; n=65 steps 303 -> 264; 1-slot greedy hash equal |

That is ~16 -> ~26 tok/s per conversation of pure decode. What is left is mostly the mapped K/V attention: per call the copy
from RAM is ~90 % of it (2.9 ms copy vs 0.3 ms attention for 20 MiB, ~7 GB/s; `GGML_CUDA_KV_HOST_TIME`). A 20-token batch names
36,864 row entries (2,304 per token), ~17k of them distinct, and ~60 % of those were gathered the step before
(`GGML_CUDA_KV_HOST_OVERLAP`). Dedup removed the repeats inside a step. Removing the repeats across steps with a device row cache
(`GGML_CUDA_KV_HOST_RESCACHE`, scratch, 2026-12-14) was exact but not a win: -5 % at 20-token steps, +11 % at 65, and it needs
~150-300 MiB of VRAM the profile does not have (PS "2026-12-14 K/V row cache, rejected").

**CUDA graphs** (`GGML_CUDA_GRAPH_STATS=500`, per 500 graph computes at 5 x 150k): ~210 replays at 0.02 ms, ~280 "changed"
(captured again, 0.4-0.6 ms each), ~8 "incompatible" 1-node graphs at 17-20 ms each (a MUL_MAT_ID that needs a stream sync).
Graphs on vs off in one server (in-server A/B, 3 pairs): 186.4 vs 210.8 ms per step, 33.3 vs 31.1 t/s round 2 (CPU 83 %,
100 W). Graph reuse is worth ~12 %, and the "changed" and "incompatible" cases are what is left of it.
- "Incompatible" left decode with `GGML_CUDA_MMID_CHUNK` (0004, 2026-12-14): the IQ1_M MUL_MAT_ID (the one type without MMQ, one
  layer) runs as MMVQ chunks with no stream sync. It remains in prompt batches above 64 tokens (<1 % of their time).
- "Changed": `GGML_CUDA_GRAPH_WHY` (scratch) names the first property that moved. Here it is the node count (a new key) and the
  data pointers of the `cache_r_l*` views (the recurrent state of the busy slots, which move when the set of busy slots
  changes). Caching one graph per node fingerprint (`GGML_CUDA_GRAPH_VARIANTS`, 2026-12-14) made most of them replay but lowered
  whole-round throughput (new slot sets are run direct, then instantiated); rejected. What is left would need the GDN / conv
  kernels to take a cell-index input so the views stop moving.

**Power dominates everything.** Same profile, same 5 x 150k, by GPU power band (`tools/bench_index.py` over all runs):
quiet (<60 W) 240-280 ms per step, prefill 556 t/s, round 2 28.5-35.9 t/s; 60-110 W 147.5 ms, 940, 61.5; >110 W 144.4 ms, 1,013,
58.0. 5 x 4k: 46.9 ms (60-110 W) vs 67.4 ms (quiet). One slot: 25 ms at 4k (prefill 1,411 t/s), 35.1 ms at 60k.
A comparison across power bands measures the power mode, not the change.

---

## 3. Prefill

**What dominates: device time.** A prompt batch at 30k depth is device bound: ~770 ms of device work per 2048 tokens, while
~6.7 GB of expert uploads per batch overlap it on PCIe (PS 2026-12-09). An op profile of a 193k prefill put 79 of 124 s in GPU
ops (attention + indexer + top-k ~23 s, expert matmuls ~24 s), so layer-major prompt reading could save ~10 % at most and was not
built (PS 2026-12-07). Removing the host wait before the expert copy callback only moved the wait (795 -> 770 ms, noise).

**Op offload.** Batches above the hybrid limit (`moe_hybrid_max_tokens`, 64 in the profile) take upstream's op-offload path: the
scheduler copies the experts a batch uses to the GPU; experts that have a slot are copied GPU to GPU (MH section 2). Upstream's
threshold is `GGML_OP_OFFLOAD_MIN_BATCH` (default 32, RD); the profile sets 64 in its `env` (no measurement found in the sources).
`--moe-hybrid-prefetch 1024` copies the next expert tensor on a second stream (on in the profile, never measured alone).

**Slot lending** is the main prefill lever on 12 GB: it gives a prompt batch room without owning a compute buffer. Anything that
shrinks the arena (chunked indexer, range mask) means fewer lent layers and more RAM back through dedup.

**Prompt seed and refill.** After a long prompt the routing counts are so large that generated tokens cannot re-rank the slots.
`moe_hybrid_prompt_seed` 64 scales them down: after a 135k prefill 133 / 34 / 37 -> 114 / 95 / 123 tok/s (2026-12-05).
`moe_hybrid_prompt_all` lets the post-prompt rebalance change every slot (hits +0.6..2.2 points). Both exact.

**ubatch.** 2048 is the profile and the floor. 4096 at 5 x 150k read slower (559 vs 574 t/s, 2026-12-11/12); at 600k / 3 slots it
did not fit (plan 15.5 GB; 3072 = 12.6 GB). Batch 8192 read no faster than 4096 (2026-12-06).

**K/V in RAM during prefill.** `GGML_CUDA_KV_HOST_DISTINCT` 1 (default) copies only the rows a batch's lists name once the mapped
K/V pass 320 MiB: whole run 574 vs 481 t/s with it off (+19 %); mode 2 537 t/s (2026-12-11/12).

**Chunked f16 conversion trade-off** (`GGML_CUDA_FA_CHUNK_ROWS`, CAT 0003). Set to 147456 it shrinks the arena 2,629 -> 964 MiB
and saves 1.65-1.85 GB RAM (lent layers 13 -> 2), but prefill drops: 417 -> 403 tok/s at 8k, 636 vs 725 tok/s at 5 x 170k (-12 %).
Off by default. Under the 25 GB rule it stays off unless RAM goes over the ceiling.

**Prefill beside generation.** `prompt_defer_steps` 12 + `prompt_defer_batch` 1024 (`adaptive_pp_burst_batch` scaling up to full `4096` n_batch while `thermal_pace_level < 2`, and `adaptive_defer_batch` `2×`/`0.5×` when decode slots are active): a slot generating while another reads 193k went 20.9 -> 33.3 tok/s (2026-12-07). Tails of 64 tokens or less are never deferred, and shortest-remaining-PP slots go first. Since `2026-12-21` Wave 2, `_lane_limits(8)` caps concurrent heavy/cold requests at `4` (keeping `8` warm KV slots + `2` reserved fast lanes), `pure_pp_burst` keeps full `4096` burst width across `3–4` active decode slots (`2×` at `thermal_pace_level >= 2`), `TurboSpec` trims `cohort_cap` (`3 -> 1` or `0`) once `4+`/`5+` slots saturate CPU-MoE (`>70–90 ms` steps or `<0.55–0.60` acceptance), `create_checkpoint` preserves `512`-token spacing in `0..8k` + a `[512, n_system + 3072]` preamble anchor without redundant `4`-token tail churn (`n_ctx_checkpoints <= 6`), and `server_lmcache` adds a `512`-entry `ram_ghost` + `0.25×` S3-FIFO probation eviction shield alongside the proxy's `_apply_cache_admission` oracle.

**Measured prefill, for orientation** (shapes and power differ; do not compare across rows):

| Date | Shape, power | Prefill |
|---|---|---|
| 2026-12-07 | IQ3, 600k / 3 slots, full power, 193k prompt | 1,601 tok/s |
| 2026-12-06 | 3 x 193k, GPU at 46 W | 840-945 tok/s per slot; one slot alone 1,095 |
| 2026-12-11/12 | 5 x 150k, quiet 45 W | 573.8 / 574.3 t/s whole run (repeatable to ~0.1 %) |
| 2026-12-12 | 5 x 150k, agent sampling, DFlash2 profile vs MTP base | 601 vs 554 t/s |
| 2026-12-19 | Live 7-conv `claude-cli` swarm (`parallel = 5`, full power) | `2,315.8 t/s` solo `113k` boot; `567.9–796.8 t/s` mixed 5-slot PP |
| 2026-12-20 | `p8_5952_n5_190k` (`parallel = 8`, `5,952 MiB`, full power) | `1,042.1 t/s` R1 PP (`446.7 s`); R2 `12.8 s` (`99.86%` reuse), `233.3 t/s` 5-slot TG, `11,423 MiB` VRAM, `22,563 MiB` RAM |
| 2026-12-20 | `rot9x55k_v3` (`9 × 55k` over 5 slots) & `disk_strip_50k_v2` (`slots=1`) | `99.96%` RAM reuse (waste `89,318 → 218`, mean TTFT `10,210 ms`, ckpt `49.9 MiB`); `99.97%` SSD reuse (`waste 84,001 → 57`, `1.27–1.30 s` TTFT) |
| 2026-12-21 | `rot10x55k_fp` (`10 × 55k` over 5 slots, AC `140 W`, `32%` bg CPU) | `99.96%` RAM reuse (`641,050/641,295`, waste `245`, `0` evicts, `10/10` restores, `0` disk writes), R1 `2,181 t/s`, R2 mean TTFT `2,428 ms`, `10,513 MiB` VRAM, `30,663 MiB` RAM |
| 2026-12-21 | `rot10x55k_ramopt` (same + #1–#5 RAM opts, AC `140 W`, `5.85` bg CPU) | **`20/20` bit-exact** (`0.000e+00`), boot **`10.6 s`** (`-38%`), R1 mean TTFT `19,189 ms` (R2 `2,442 ms`), ckpt `38.7 MiB`, **`26,003 MiB` peak RAM (`-4,660 MiB`)**, `10,509 MiB` VRAM |
| 2026-12-21 | `live_10` 5-slot HTTP replay (`~20–23k` shadow tasks, `tools/replay_bench.py`) | Pre-fix (`qwen4-35b-a3b`, `2048` cap): `7m 06s`, `cached=0`, `badJson=10/10` (`<think>` prefix, `_pin_side_request` serialized on slot 7); post-fix `~sf` (`--response-format --max-tokens 2048`): **`5m 26s` (`-23%`)**, pure JSON on `briefy-1` (`1,798` tok), `9/10` truncated at `2,048`; `~sf4k` (3 tasks at `4096`): **`20,649–22,600` cached (`99.98%`)**, **`30.46–34.34 t/s` TG** (motivated 50% thinking headroom reserve + schema tail placement) |

---

## 4. Speculative decoding

**Drafter choice** (CAT [0006](llama-feature-catalog.md#0006-speculative-group-e)). One draft context per server: a DFlash
draft model replaces MTP.

| Drafter | Result | Date |
|---|---|---|
| MTP depth 2 + ngram-mod | code +45 %, prose +10 %, prefill -13 % vs n-gram only (greedy bench); profile until 2026-12-12 | 2026-12-04 |
| MTP 2 + ngram-mod, agent sampling, 5 x 150k | 42.4 t/s round 2, 70 % accepted | 2026-12-12 (s1) |
| MTP 3 / MTP alone | 36.2 / 33.1 t/s | 2026-12-12 (s1) |
| DFlash2 Inco AI Q8_0 alone, n_max 4 | 35.5 t/s, 28 % accepted, prefill +9 %, VRAM -440 MiB, RAM -2.5 GB (old tap) | 2026-12-12 (s1) |
| DFlash2 RadixArk Q8_0, n_max 4 | 19.0 t/s, 26 % | 2026-12-12 (s1) |
| **DFlash2 Inco AI + ngram-mod, `draft_n` 3 (profile)** | 27.3 vs 24.6 t/s base (+11 %), prefill 601 vs 554, CPU 0.33 vs 0.44 s per token, 9.96 vs 10.75 Wh | 2026-12-12 (s2) |

The s1 and s2 batches ran hours apart: their round-2 numbers do not compare with each other (drift, below).

**The DFlash2 tap.** Qwen4 DFlash2 drafts were trained on the gated stream each tapped layer's attention reads; the model handed
them the mean of the 4 hyper-connection streams. With the tap fixed, 5 x 150k went 19.5 -> 26.1 tok/s per slot, acceptance 37.5 ->
52.3 % (2026-12-12). For a new model with a separately trained drafter: check what hidden state the drafter was trained on before
judging its acceptance. A local 106 MB `dflash2/` file was not the 411 MiB RadixArk Q8_0 (incomplete): check file sizes.

**Measure drafting with agent sampling.** Greedy output (temperature 0, top_k 1) loops: the n-gram drafter had slots at 742 of
742 drafts accepted. Claude Code sends temperature 1.0 / top_p 0.95 / top_k 20; `SAMPLING=agent` in `knob_bench.sh` sends the same
(PS knob batch). Every candidate runs next to a `base` (`base A base B base`).

**draft_n.** MTP: depth 2 beat 1 and 3 (2026-12-04), 3 / 4 lost again at larger slots (2026-12-05), 3 lost under agent sampling
(2026-12-12). DFlash2 + ngram: 4 gave 26.7 t/s (+2 %), the rest about the same; 3 kept. ngram-mod lengths 16 / 48 / 24: max 16
made the big steps faster (377-491 vs 600+ ms) but prefill fell to 510 and agent-sampling decode 41.1 vs 42.4.

**Block verification / probabilistic drafts** (owner, 2026-12-12, 140 W; enabled in profile 2026-12-15):
- `--spec-verify block` with `spec_draft_sampling=probabilistic`: exact. 5 x 150k 26.1 -> 32.3 tok/s per slot (acceptance 64.8 %);
  1 slot T=1 97.9 -> 102.0; 5 x 4k 57.3 -> 42.2.
- Probabilistic alone: 1 slot 95.0 vs 97.9; 5 x 4k 50.6 vs 57.3.
- 2026-12-14 low-power re-run (`d1214/chunk2`) was within noise, so a clean full-power `base pd base` A/B ran on 2026-12-15 (`data/bench/d1215/pd`, ~116 W): round 2 **94.5 vs 78.5 / 79.5 t/s** (+18.9%), med slot **34.6 vs 27.0 / 29.5**, acceptance **69.8% (len 7.29) vs 53.5% / 55.8%**, CPU **1,085 vs 1,199 / 1,249 s**, energy **14.58 vs 15.19 / 15.22 Wh** at equal prefill (1,111 vs 993 / 1,103) and VRAM/RAM (`11,259 / 28,497`). Switched on in the profile.
- The 5 x 4k test spreads ~35 % run to run (58.5 and 38.2 for one config in one session): needs ABABAB medians before it decides.
  The round-1 A/B of 2026-12-12..14 is in CAT [Written 2026-12-12..14](llama-feature-catalog.md#written-2026-12-1214-built-on-b13258-rebased-2026-12-14-no-conflicts-model-ab-pending).

**Adaptive and budget modes (removed 2026-12-16).** `--spec-adaptive accept` / `cost` were worse on the Qwen4 profile (2026-12-04; 5 x 4k 38.3 / 26.2
on 2026-12-12). `joint` cost CPU (0.45 vs 0.34 s per token). `budget` at 5 x 150k: 25.0 vs 38.8 / 39.7 t/s (-36 %), prefill and GPU
energy worse too (2026-12-16). All modes and `--spec-budget-cap` are gone from the patch; draft length is the fixed `draft_n`.

**Draft head subset.** `--spec-draft-head-subset` gave the dense 27B with MTP +48 % (date not given). On the 35B drafting is ~3 of
~43 ms per step, so low value there. Worth a check on a dense model whose output head sits on the CPU.

**Warnings from outside.** n-gram speculation can double expert transfers on an expert cache; MTP lost 32 % at ~85 % hit rate in
another engine (RM). Here MTP and ngram won: measure, do not assume either way.

---

## Reading the profilers

Each switch is an env var on llama-server; `knob_bench.sh` has them as variants (`sprof`, `opprof`, `gstats`, `pathtr`,
`nograph`). The server drops ggml INFO lines: every diagnostic here logs at WARN. `tools/bench_record.py` parses them all
into the run's `run.json` (`sched_prof`, `cuda_graphs`, `kv_host_paths`, `gpu_ops_decode_ms`).

- **`GGML_SCHED_PROF=N`**: per graph with 8 or more splits, every N graphs: CPU compute, device launch, waits, input copies, tail.
  82 splits = a decode graph here (41 on the CPU), 121 = a prompt batch: select by split count. Traps: "input copies" include
  the wait for the GPU to finish the previous split, so a large copy share is often a GPU wait (ubatch 4096 did not make
  prefill faster although copies were 0.96 s of it); "launch" includes syncs hidden inside the backend.
- **`GGML_CUDA_OP_PROFILE=2`** (needs `GGML_CUDA_DISABLE_GRAPHS=1`): GPU time per op type, per graph of 1000+ nodes. Graphs off
  inflates the total ~1.8x; use it for shares. A run with one prompt per slot profiles slots generating while others still read:
  use `PROMPTS=2` so the second round has all slots at depth.
- **`GGML_CUDA_GRAPH_STATS=N`**: per N computes, how many were replay / capture / changed / warmup / incompatible / off and their
  time. "changed" = the graph's key (first and last node shapes) or a node property moved; "incompatible" = an op that needs a
  sync (MUL_MAT_ID fallback).
- **`GGML_CUDA_KV_HOST_PATH=N`**: every N attention calls, which mapped K/V path ran (gather, distinct, whole copy, direct and
  why). Decode at 150k mostly gathers ~10 MiB already.
- **`GGML_CUDA_KV_HOST_OVERLAP=N`** (in 0003; graphs off, a captured batch is skipped): of the distinct rows a decode gather
  copies, how many the previous gather of that layer also copied. This is the ceiling of any cross-step row cache.
- **`GGML_CUDA_KV_HOST_TIME`** (scratch only): device time of the copy vs the attention per mapped path, with events.
- **`GGML_CUDA_GRAPH_WHY`** (scratch only): with the graph stats, the first property that made each "changed" graph differ.
- **`GGML_CUDA_KV_HOST_RESCACHE_CHECK`** (scratch only; graphs off): compares every row served from the row cache with host
  memory and logs stale rows, every SET_ROWS / gather event and CPU ops writing into mapped memory. It found the fused-write
  pitfall below in one run; any device-side copy of host data needs a check like it before its first speed test.
- **The step trace** (`trace_steps`): one line per step with batch size and time; `tools/step_times.py` compares variants at
  equal batch size (n=20 = 5 slots x 4 tokens). Steps are the comparison metric; per-request `tg` is not (it swings with how
  the slots overlap).

---

## Measuring: method and tools

Rules (PS [Measuring a tweak](llama-patch-series.md#measuring-a-tweak-rules-owner-2026-12-11)): a win = prefill, ms per step,
VRAM, RAM, GPU energy, CPU per token or slot spread better with none worse; same session and power mode; drafting changes at
agent sampling with a `base` next to them. No waiting for a quiet CPU since 2026-12-14 (real agent runs share the machine): the
load is logged per run, and the A/B pair runs back to back.

**Reference for this machine (2026-12-16, live profile, new build f8b2ea0be, full power, 5 x 150k greedy):** prefill 1,390 t/s
overall (~2,100 per slot early in the context, ~2,010 late), small decode steps (1-24 tokens) 30 ms p50 / 75 ms p90, step medians
n=20 ~81 ms and n=65 ~243 ms, acceptance ~78 %, VRAM peak ~11,430 MiB with 6,336 MiB of slots, server RAM ~25.3 GB, GPU ~14 Wh
per run (~65 J per 1k tokens). Before 2026-12-16: prefill 993-1,145, n=20 ~94 ms, RAM ~28.4 GB (PS "2026-12-16 full power").

| Tool | Use |
|---|---|
| `tools/bench_analyze.py` | detailed comparison of run folders: prefill by depth, decode steps by size, mixed steps, GPU expert share, VRAM margin, power and energy per token (`label=run_dir ...`) |
| `tools/knob_bench.sh` | the standard batch: `VARIANTS="base X base"`, `PROMPTS`, `SLOTS`, `PAD`, `SAMPLING=agent`, `EXE` (a snapshot folder), one `batch.jsonl` line per run |
| `AB=N ABV=variant` | in-server A/B: one server, one prefill, N pairs of rounds A B B A; env-only variants (`GGML_AB`); the step trace tags B steps `ab 1` |
| `tools/moe_cache_bench.py` | the engine under knob_bench (`--slots --pad-tokens --rounds --ab`) |
| `tools/step_times.py DIR` | ms per step at equal batch size, A vs B rows, power and CPU per token from `run.json` |
| `tools/bench_record.py` | the `run.json` every tool writes: conditions (power, battery, CPU load, top processes), build (DLL hashes, commit), env, argv, fingerprint, samples every 2 s, parsed log |
| `tools/bench_index.py` | indexes every `run.json` and legacy run into `data/bench/index.jsonl` / `.csv`; look a fingerprint up before repeating a run |
| `tools/vram_guard.py` | kills llama-server above `--limit-mib 11650` / `--ram-limit-mib 25000` |
| `tools/vram_plan.py` | the server's own memory plan without loading weights (does not read with `moe_hybrid` off-auto: then measure with the guard) |
| `tools/spec_bench.py`, `ocr_bench.py`, `vec_dot_xn_bench.py`, `bench_matrix.py` | drafting, OCR, CPU kernel and matrix runs, same record |

Method that held up:
1. Env-only knobs: in-server A/B (one prefill, ~4x faster than two servers). Argv or memory knobs: two runs back to back.
2. 5 x 150k with `PROMPTS=2` for anything that touches depth; 5 x 4k spreads ~35 % run to run and needs ABABAB medians.
3. Read steps at n=20 and round-2 wall t/s; prefill from the whole run.
4. Benchmarks run from a snapshot of `build-cuda/bin` (`bench-ab`, ...), so the next build can link while they run.
5. Exactness: 1 slot, greedy, one 60k prompt, 512 tokens (`SLOTS=1 PAD=60000 PROMPTS=1 NPRED=512 SAMPLING=greedy`), then compare
   `outputs_sha256`. Several slots in greedy are not reproducible run to run (the batch make-up follows timing), so a 5-slot
   hash difference proves nothing. A change that makes the prompt graph smaller or larger (QLOAD, the in-place indexer) changes
   what the lend planner lends, i.e. which experts run on the GPU and which on the CPU, and that alone changes the greedy hash.
   Compare such a change with lending off as well (`EXTRA="--set moe_hybrid_mib=4096 --set moe_hybrid_lend=false"`); only a
   difference there is the change's own. The baseline hash also follows the live pad files (proxy / tray sources), so always run
   `base` in the same session.
6. `moe_cache_bench.py` uses the configured `moe_hybrid_mib` as is (no auto gate): pass the gate's size (6,144 here) or the run
   can pass the VRAM limit (6,600 did, 2026-12-14). It warns when a run's fingerprint was measured before (`--no-repeat` exits 3).

---


Real traffic as the last check: a change that passes the synthetic benches still goes through `tools/realwork/` (5 real Claude Code sessions at once, scored build tasks) before it is called done. It catches what synthetic prompts cannot: proxy bugs that only show with a real client (2026-12-17: the working directory stripped from the prompt), stalls under a full machine, and drafters that win on padded text but lose on real code (ngram-suffix, +32 % ms per token).

Real work with the full toolset: `tools/realwork/full_round.sh` runs N sessions with every tool a normal Claude Code session has plus headless Chrome (chrome-devtools MCP and `scorer/check_page.js`), so the model can look at its own page; voxel went from ~6 with file tools only to 9, 9, 9, 8, 9 (2026-12-17). Its speed on that traffic comes from `tools/realwork/speed_report.py LABEL=llama.log@BYTE:MIN`: prompt ms per token by prompt size (1-16 up to >4096 tokens, mean / p90), decode in 3 s windows and per request. Compare rounds over the same minutes, skip the first 3 minutes after a cold boot or a fresh load (first long prompt 1.10 ms per token vs ~0.42 later: cold file cache and first-use kernels), and log the other load (`load.txt`): a shared CPU moved decode between 21.9 and 29.0 tok/s across rounds of the same settings. A/B rounds on a shared CPU only show large effects; `moe_hybrid_prompt_max` 256 vs 1024 was inside the noise and stayed at 1024.

## 5. Procedure for a new model

Each step: what to do, the tool, what to record, the catalogue rows to read first. Search the catalogue for the knob before
building or retrying anything (CLAUDE.md rule).

1. **Facts first.** Read the GGUF header (`llamacpp/gguf_info.py`): arch, expert count and experts per token, KV layers vs
   recurrent layers, head size, lookup tables over 4 GiB. Decide dense or MoE; dense partial offload is a DRAM-bandwidth roofline
   (RD section 0), MoE goes hybrid.
2. **Power and room.** Full power (130-141 W in `nvidia-smi`), emulator closed, no second server. Note the desktop's VRAM.
3. **Fit plan.** `vram_plan.py` at the full context and slot count the owner wants, with the drafter on. Plan + ~450 MiB must sit
   under 11,650 MiB with the desktop. Run every load with `vram_guard.py --limit-mib 11650 --ram-limit-mib 25000` or the
   bench's own `--vram-limit`.
4. **Memory placement, MoE.** `moe_hybrid` + `moe_hybrid_auto` with a ceiling; `kv_host`, `moe_hybrid_lend`, `moe_hybrid_dedup`;
   q4_0 K/V; `kv_unified` for several slots. For a QSA / indexer model also `kv_index_unshared`, `kv_rows_per_token` 258,
   `cuda_pool_trim_mib` 32. Lookup-table model: `table_memory` disk. Read CAT 0002, 0003, "Outside the patches".
5. **First load and peak.** Load once with the guard; record peak VRAM, server RAM and load time. Tune load readers with
   `python -m llamacpp.load_bench MODEL --apply` (only real loads; a file stand-in mispredicted). Let the gate store its peak.
6. **Slot size.** Fill all slots to depth (`moe_cache_bench.py --slots N --pad-tokens T`, or `knob_bench.sh`) and watch the peak:
   it grows with depth. The largest slot pool whose deep peak stays under 11,650 MiB wins. 5,952 MiB passed and 6,900 did not at
   5 x 150k on the 35B; on 600k / 3 slots 6,200 left only ~300 MiB under the WDDM budget, so the ceiling went to 5,800.
7. **Hit rate before speed.** With `--moe-hybrid-state`, prompt seed 64, prompt-all, swap 4 / 48 as start values, read the
   `moe hybrid = X of the selected experts on the GPU` line. Judge rebalance knobs by hit rate on a real long prompt
   (`moe_cache_bench.py --pad-file`), not by speed or output hashes (runs are not deterministic). Read MH "slot policy".
8. **Drafter.** Try what the model ships with (MTP) and any trained draft model, each with and without ngram-mod, at agent
   sampling, 5 x 150k, ABAB with `base`. Then `draft_n` +-1. Keep `spec_draft_n_ubatch` 256. Read CAT 0006 and section 4 above.
9. **Knob sweep, in this order** (one variant per `knob_bench.sh` run, `base` first and last, `SAMPLING=agent` when drafting is
   touched): ngram-mod lengths, then `prompt_defer_steps`, then the 0003 copy knobs (`kv_host_distinct`, `kv_host_dedup`), then CPU
   kernel switches (`cpu_vec_dot_x4`, xn kernels), then anything experimental. Record prefill t/s, ms per step at equal batch
   size (`step_times.py`), peak VRAM, server RAM, Wh, CPU s per generated token, slot spread.
10. **Decide.** A win is any of those better with none worse. Generation may drop at most 5 % and only for a clear gain elsewhere;
    prefill must not drop (PS measuring rules). RAM savings below 25 GB do not buy speed losses.
11. **Real workload.** `tools/agent_load_test.sh` (five Claude Code agents through the proxy) on the tuned profile.
12. **Stop** when the last two sweeps found nothing outside the run-to-run spread, or when the remaining ideas are in the
    rejected list below. Write the results into the catalogue rows and PS in the same commit.

---

## Pitfalls

- **Editing a script while bash runs it** breaks the run (bash reads the file as it goes): copy it, or wait.
- **Killing by command-line match** can match the killing shell itself: find the PIDs first, or use `'pr[o]f'`.
- **ggml INFO lines never reach the server log**: diagnostics at WARN, or they look like "never ran".
- **DLL locks**: a server running from `build-cuda/bin` makes the next link fail (LNK1104): benchmark from a snapshot.
- **One prompt per slot** profiles a mix of reading and generating slots, not all slots at depth.
- **Copies include waits** in the scheduler profile, and launch includes hidden syncs.
- **Power mode drift**: Vantage modes and the charger change the GPU from 45 to 140 W; the power limit cannot be set from
  `nvidia-smi` here. Check the power band in `run.json` before comparing runs.
- **Per-request tg** varies with slot overlap; compare steps and round-2 wall t/s.
- **Greedy sampling** inflates n-gram acceptance (loops); drafting needs agent sampling.
- **Fused ops skip the op's own code.** ggml-cuda fuses ROPE+VIEW+SET_ROWS and RMS_NORM+MUL+ROPE+VIEW+SET_ROWS (K with a k_norm);
  `ggml_cuda_op_set_rows` never runs for those K writes. A hook that must see every write into the K/V cache goes into all three
  paths (the row cache served stale sliding-window K rows until it did, 2026-12-14).
- **Mapped host memory says it is host memory** (`is_host` true), so `ggml_backend_tensor_copy` from a device tensor memcpys
  straight into it, past `set_tensor`. Device-side copies of mapped rows must be told (the mapped buffer's `cpy_tensor`).
- **A captured CUDA graph replays only what was launched at capture time**: a kernel added later by a lazily created structure
  is missing from it. Create such state on the first uncaptured run (a graph always runs uncaptured before it is captured).
- **Writes through views**: a SET_ROWS destination can be a view with an offset; key per-tensor state by `view_src`, not `data`.
- **No VRAM headroom shows up as RAM first.** At 5,952 MiB of slots the 5 x 150k profile peaks within ~250 MiB of the limit; a
  build that allocated ~100-300 MiB more on the device was killed by the 30 GB RAM guard (30.1-30.2 GB) before the VRAM guard,
  likely WDDM demoting device memory to system memory. Test anything that allocates device memory at a smaller slot pool.
- **`kv_index_vram=pooled` before 2026-12-14** allocated one VRAM row per cache cell (720 MiB at 1M), 4x what the pools use.
- **Interrupts on llama's cores.** Windows placed the GPU's single MSI interrupt on core 0, a P-core inside `--cpu-mask`; under 5 slots core 0 took ~12,500 interrupts/s, 12.9 % in the dxgkrnl ISR plus ~4.5 % in GPU DPCs, and the 8 decode threads wait for the slowest one every step. Check with an elevated `xperf -on PROC_THREAD+LOADER+INTERRUPT+DPC` trace (`xperf -i ... -a dpcisr` per CPU) or `typeperf "\Processor(0)\Interrupts/sec"`. Fixed at OS level (2026-12-17, `docs/laptop-power-tuning.md`): core 0 down to ~4,900 /s, 1.9 % ISR + 1.6 % DPC; decode on real work 21.9 -> 29.0 tok/s, partly a quieter machine. A new driver or GPU device instance can drop the setting: re-check after driver updates.
- **Old runs** lack power (before 12-08), CPU load (before 12-11) and argv: the index marks them, do not compare blindly.

---

- **Exactness: compare like with like.** With the MoE hybrid on, the same prompt does not give bit-identical output in different histories: which experts sit in VRAM depends on what ran before, and the GPU and CPU copies of an expert round differently. A batch computed in a different shape (13 tokens alone vs inside a 1,600-token batch) rounds differently too, and this IQ3 / q4_0 / recurrent model turns those last-bit differences into first-token shifts of 0.1-0.4 (2026-12-16: live settings matched a no-cache reference on 4 / 28 requests). So "identical outputs vs a from-scratch run" can not judge a cache or precision change. Deterministic mode instead: `--set moe_hybrid=false --set cpu_moe=true --ctx 65536`, and either the same batches on both sides (`cache_scenario.py --no-system` puts the first user message where the warm-up's is, so a no-cache reference splits at the same token) or the same cache path on both sides (A vs B differ only in the tested setting). Exact settings then give max |delta p| = 0.0 (checkpoint restore and slot lending: bit-identical to a from-scratch run, 2026-12-16); whatever a lossy setting shows there is its own error.
- **Other work on the bench's own cores.** Since 2026-12-16 every run records the CPU split (`bench_analyze.py` line "CPU split"): other work in cores on average, and the share of the server's `--cpu-mask` cores taken by other processes. Decode steps are CPU-bound in part (experts on the CPU), so compare decode times only between runs with a similar "other work on them" share (the ub 8192 run of 2026-12-16 had 36 %: its decode steps were not used). Prefill runs mostly on the GPU and is less affected.
- **CPU package power is the whole machine.** `cpu_pkg_wh` counts every process, so compare it only between runs with a similar
  `cpu_load_start_pct` (2026-12-16: a base run that started at 70 % CPU load from another job read 10.4 Wh against 7.7-9.0 for the
  variant). GPU energy is the server's alone; the sampler covers the whole run (462 of 465 s), the "partly covered" note is seconds.

- **Device buffers kept outside the ggml allocator must not move under a CUDA graph.** ggml replays a graph whose ggml tensors did not change without capturing it again, so a static buffer that grows and frees its old copy (the kv-host stage copy did, crash fixed 2026-12-15) leaves earlier graphs pointing at freed memory: an illegal memory access a step later, gone with `GGML_CUDA_DISABLE_GRAPHS=1` or `CUDA_LAUNCH_BLOCKING=1`. Either never move such a buffer, or make the graph check notice (`ggml_cuda_fattn_stage_moved`). Bisect a crash like this with the feature switches one run each; compute-sanitizer is too slow to reach a step deep in a 5-slot run.

- **Reading the compute buffer.** `#define GGML_ALLOCATOR_DEBUG` at the top of `ggml/src/ggml-alloc.c` (scratch build only, `ggml-base` rebuilds alone) plus `-v` logs every tensor live each time a buffer's high-water mark grows; the last report before `moe_hybrid_lend_reserve ... largest prompt graph` is the peak. Sizes are `ggml_nbytes`, so an op that reserves scratch behind its output (`get_alloc_size`: FLASH_ATTN_EXT's f16 K / V) shows as a gap between the last tensor's start and `max_size`. The log is ~170 MB per load; keep a summary.

## 6. Rejected and why

From CAT [Tried and rejected](llama-feature-catalog.md#tried-and-rejected). Retry one only with a stated difference (new model
shape, new hardware, new upstream code).

**Memory and K/V**
- Resident K/V pool on the device (2026-12-08): exact, not faster (217-229 vs 220-223 tok/s at 135k), ~250 MiB. Retried
  2026-12-14 as the decode row cache after dedup, with the stated difference that dedup made the copy, not the attention, the
  cost (`GGML_CUDA_KV_HOST_RESCACHE`): exact, 20-token steps -5 % but 65-token steps +11 %, ~150-300 MiB VRAM. Rejected again.
- 2-bit `q2_1` V cache (2026-12-07): top-token probability 0.634 -> 0.432; saves ~735 MiB RAM only, no VRAM.
- `kv_index_vram=pooled` at 5,952 MiB of slots (2026-12-11/12): over the VRAM limit (guard kill at 11,666). That was the
  one-row-per-cell copy; the compact copy of 2026-12-14 fits and is on.
- Slot pool 6,900 MiB at 5 x 150k (2026-12-09): passed 11,650 MiB.
- Chunked f16 conversion as default (2026-12-08): prefill -12 % at 5 x 170k for ~1.65 GB RAM.
- Chunked re-pooling gather (2026-12-08): did not lower the peak.
- Experts in pageable memory, `--no-host` (2026-12-08): prompts 40 % slower.
- mmap weights for a lookup-table model (2026-12-04): prompts 3.3x slower.
- `cache_idle_slots` on a shared unified cache (2026-12-08): lost four conversations.
- `KV_HOST_DISTINCT=2` (2026-12-11/12): 537 vs 574 t/s (mode 2 code removed 2026-12-16).
- Chunked K/V copy + attention overlap (2026-12-15): exact (`35eca84d...` at 1 slot 60k), but at 5 x 150k (`pd` on, ~120 W) `steps <= 24` were slower (`99.2` at 2 chunks / `95.5` at 4 chunks vs `93.5 ms` base) because 10-layer attention (~3 ms total) is smaller than the split launch and stream-event overhead.

**Expert placement**
- Router lookahead (2026-11-26, again 2026-12-09): residency up to 88 %, decode 3-8 % slower; no gain on b13043.
- Fill on Miss 8, swap 2 / 64 and 4 / 96 (2026-12-05): worse hits than 4 / 48.
- Swap 32 / 32 (2026-11-26): 43.9 vs 47.5 tok/s for 8 / 32.
- `moe_swap_steps 4` (2026-12-11/12): prefill 508 vs 574 (the `LLAMA_MOE_SWAP_*` knobs were removed 2026-12-16).
- Per-layer slot shares from routing, half-life on prompt counts, counts per output phase (2026-12-05): no hit-rate gain.
- First dedup with copy-out on the device stream (2026-12-08): 3-5 % slower.
- Doorbell, one device graph per step (2026-12-11/12): +1 % prefill (noise), RAM +3.5 GB, CPU 0.42 s per token (code removed 2026-12-16).
- No host wait before the prompt expert copy (2026-12-09): within noise.
- Old MoE cache modes: CPU-miss, promotion, foresight, PCIe share, tail skip, route bias, prewarm (dropped ~2026-10-19): 35.6-38.2
  vs static 54.6 tok/s.
- Lossy tail skip on the hybrid: no faster than exact (61.4-66.6 vs 62.0-62.9 tok/s, 2026-11-26; code removed 2026-12-16).

**Batch and scheduling**
- `ubatch 4096` (2026-12-11/12): prefill 559 vs 574; at 600k / 3 slots it does not fit.
- Batch 8192 (2026-12-06): no faster than 4096.
- `prompt_defer_steps 16` (2026-12-11/12): CPU 0.55 s per token, 12.1 Wh, prefill equal.
- `spec_draft_n_ubatch 1024` (2026-12-07): no faster, +400 MiB.
- Per-token lists off / pool trim off (2026-12-07): same speed, lists off +~900 MiB.

**Speculative**
- MTP depth 1 / 3, p_min 0.5 / 0.75, q8_0 draft KV, accept / cost modes (2026-12-04): all worse than MTP 2 + ngram-mod.
- MTP 3 / 4 and a q4_0 draft cache at larger slots (2026-12-05): worse.
- q8_0 MTP draft cache (2026-12-08): +1,350 MiB, decode -14 %.
- MTP 3, MTP alone, DFlash2 RadixArk under agent sampling (2026-12-12): 36.2 / 33.1 / 19.0 vs 42.4 t/s.
- `draft_n 4` with DFlash2 + ngram (2026-12-12): +2 %, kept 3.
- `spec_adaptive joint` (2026-12-11/12): CPU 0.45 s per token. Cost mode cutting n-gram drafts (2026-12-04).
- `spec_ngram_mod_n_max 16` (2026-12-11/12): prefill 510.

**Kernels**
- Four-row Q4_K / Q5_K CPU kernels (2026-12-04): 13-29 % slower than single-row.
- `vpgatherdd` IQ3_S (2026-12-08): 1,221 us on one core, slower than upstream.
- Sign-mask lookup tables in IQ CUDA dot products (2026-11-26): exact, 10 % slower.
- Fused add + norm + q8_1 quantize (2026-11-26): ~1 %, upstream fuses most.
- NVIDIA driver profile settings (2026-11-24..26): no effect; the power budget matters.

**Other**
- `--image-min-tokens 1024` (2026-12-08): CER 0.032 -> 0.064, 10 -> 25 s per image.
- Message-boundary checkpoints (2026-11-26): upstream already does it.
- Basalt ideas: int8 K/V, elastic K/V, next-layer router warm-up, cumulative draft rule (2026-12-05): lossy, moot with kv_host, or
  measured slower as equivalents.
