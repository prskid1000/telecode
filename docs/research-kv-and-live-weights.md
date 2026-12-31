# Research Synthesis: KV Caching, Compression & Live Weight Editing (2022–2026)

This note synthesizes **28 research papers and systems** across KV cache prefix sharing, tiered offloading, lossless/lossy KV compression, live weight editing, activation steering, and MoE/layer sensitivity analysis — mapped directly to what Telecode already implements and what this upgrade adds.

---

## Part I — KV Cache Prefix Indexing, Tiered Offloading & Serving (10 Papers)

| # | System / Paper | Venue / Year / arXiv | Core Mechanism | Applied in Telecode |
|---|---|---|---|---|
| 1 | **RadixAttention (SGLang)** | NeurIPS / arXiv 2023–2024 | Radix-tree organization of KV cache prefixes for dynamic cross-turn reuse | `server_lmcache` chunk-hash **Radix Trie** in `0005` replacing backward multimap scans |
| 2 | **LMCache** | arXiv 2025 | Decoupled multi-tier KV layer (GPU HBM, Host RAM, Local/Remote Storage) | `server_lmcache` (`LMC6`→`LMC7`) + `proxy` CacheScout `/lmcache/prefetch` |
| 3 | **Mooncake** | USENIX FAST 2025 (Best Paper) | Disaggregated prefill/decode + content-addressed 64 KiB DRAM/SSD block store | `Mooncake` 64 KiB block dedup (`LLAMA_LMCACHE_DEDUP`) in `0005` |
| 4 | **CacheBlend** | ACM EuroSys 2025 (Best Paper) | Selective partial KV recompute for non-prefix chunk fusion | `proxy/tool_registry.py` deterministic ordering + tail anchors to keep prefixes pure |
| 5 | **SGLang HiCache** | LMSYS 2025–2026 | Asynchronous hierarchical GPU → DRAM → NVMe/Remote KV backup | `save_worker` + `writer_loop` + `reader_loop` + optional remote L3 bridge |
| 6 | **Preble** | arXiv:2407.00023 | Distributed prefix-aware prompt scheduling & load balancing | `server_slot_sched` slot protection + `CacheAwareRouter` for multi-upstream proxy |
| 7 | **Continuum** | arXiv:2511.02230 | KV cache TTL pinning across agent tool-call pauses | `--slot-tool-ttl-sec` + `_apply_cache_admission` + `--lmcache-ttl-sec` |
| 8 | **Cake** | arXiv:2410.03065 | Compute-or-Load cost check between SSD read vs GPU prefill | `find_best_locked` Compute-or-Load threshold + `LMC7` partial segment seek |
| 9 | **IMPRESS** | USENIX FAST 2025 | Importance-informed partial disk KV loading to bypass I/O bottlenecks | `--lmcache-impress` + `LMC7` trunk/checkpoint-only selective disk reads |
| 10 | **Valkey 9.2 KV Caching** | Valkey Blog, Oct 2026 | Path Hash (`PH*`) radix index, `valkey-large-object` direct I/O, `<33 MB` chunk limit, 256-tok chunks, TTL, recompute-share KPI | `server_lmcache` Radix Trie + `LMC7` `<=16 MiB` disk segments + KV sizing & recompute telemetry + optional Valkey L3 |

---

## Part II — KV Compression, Quantization & Selective Attention (9 Papers)

| # | System / Paper | Venue / Year / arXiv | Core Mechanism | Applied in Telecode |
|---|---|---|---|---|
| 11 | **LoomKV** | arXiv:2611.32954 | Lossless KV compression across GPU pool & SSD tiers | `0005` `ram_compress` (`LoomKV`/plane-split + LZ per 64 KiB block) |
| 12 | **DFloat11** | arXiv:2504.13506 | Dynamic-length entropy coding over floating-point exponents | `0005` lossless plane-split codec (`SplitZip` `CKZ1` / RAM block codecs) |
| 13 | **ZipNN** | arXiv:2508.19263 | Byte-plane Huffman lossless compression for weights/KV/checkpoints | `0005` lossless checkpoint & RAM compression |
| 14 | **ShadowKV** | ICML 2025 | Low-rank keys kept on GPU + offloaded values in host RAM | `0003` `--kv-host` + `LLAMA_KV_INDEX_VRAM=pooled` + `LLAMA_SHADOWKV_DIR` |
| 15 | **KIVI** | arXiv:2402.02750 | Tuning-free asymmetric 2-bit per-channel K / per-token V quantization | `0003` / `0005` `LLAMA_KV_HOST_LOWBIT` & `LLAMA_RS_CKPT_QUANT` |
| 16 | **GEAR** | arXiv:2403.05527 | Low-bit quantization + outlier-preserving sparse residual | `0003` outlier-preserving FWHT + low-bit helpers |
| 17 | **KVzip / KVzap** | arXiv:2505.23416 / 2601.07891 | Query-agnostic context-reconstruction KV eviction/compression | `0003` `llama_kv_prune` scoring (`LLAMA_KV_PRUNE=kvzip`) |
| 18 | **R-KV** | arXiv:2505.24133 | Redundancy-aware KV compression for reasoning chains | `0003` `LLAMA_KV_PRUNE=rkv` + `LLAMA_KV_THINK_KEEP` |
| 19 | **ThinK / DuoAttention / Quest / H2O / StreamingLLM / KVMerger** | arXiv:2407.21018 / ICLR / ICML / arXiv:2306.14048 / 2309.17453 / 2407.08454 | Channel pruning, retrieval vs streaming heads, query-aware page selection, attention sinks | `0003` `llama-kv-prune.*` + QSA sparse indexer telemetry |

---

## Part III — Live Weight Editing, Mechanistic Interpretability & MoE/Layer Pruning (9 Papers)

| # | System / Paper | Venue / Year / arXiv | Core Mechanism | Applied in Telecode |
|---|---|---|---|---|
| 20 | **ROME** | NeurIPS 2022 / arXiv:2202.05262 | Locate-and-edit rank-one MLP associative memory updates | Targeted tensor/row editing in `--live-weights` Lab (`0001`) |
| 21 | **MEMIT** | ICLR 2023 / arXiv:2305.14792 | Multi-layer least-squares batched factual weight editing | Multi-tensor batch edit + undo timeline in `server_live_weights` |
| 22 | **AlphaEdit** | ICLR 2025 Oral / arXiv:2410.02355 | Project weight perturbations onto the **null space** of preserved keys to avoid collateral forgetting | `nullspace_project` orthogonal projection mode in live weight editor & `api_lab.py` |
| 23 | **WISE / PMET / EMMET** | arXiv:2403.14918 / 2308.08365 / 2403.14236 | Lifelong edit isolation, attention-module editing, unified constraints | Reservation lock, per-session edit journal (`journal.jsonl`), instant disk restore |
| 24 | **Representation Engineering (RepE)** | arXiv:2310.01405 | Top-down reading & control of internal representation directions | Live `/diag/routing` + paired before/after representation & logit checks |
| 25 | **Contrastive Activation Addition (CAA) & CAST** | arXiv:2312.06681 / ICLR 2025 | Contrastive steering vectors + conditional activation gating | `row_vector` steering & paired random-direction controls in `tools/damage_map.py` |
| 26 | **Tuned Lens** | arXiv:2303.08112 | Layer-by-layer latent prediction reading across transformer blocks | Layer-sensitivity & skip-layer diagnostic sweep in `tools/damage_map.py` |
| 27 | **The Super Weight in LLMs** | arXiv:2411.07191 | Single outlier parameters in early `ffn_down` whose perturbation collapses perplexity | **Super Weight detector** in `tools/moe_scanner.py` & `/weights/stats` safety badge |
| 28 | **ShortGPT / MoE-Pruner / ESI / HOPE / AWQ / SparseGPT** | ACL 2025 / OpenReview 2024–2026 / arXiv:2301.00774 | Block-Influence layer pruning, router-guided & pairwise expert pruning, activation-salient channel protection | `0001-pruning` live layer-mask toggles, `tools/moe_scanner.py` (ESI + outlier scan), `tools/damage_map.py` (McNemar + random sibling controls) |

---

## Key Architectural Takeaways for Telecode

1. **No `/proc/PID/mem` hacks on Windows:** Unlike Linux `live-weights` (which writes `/proc/<pid>/mem` and hits 4 KB `amdgpu` page-spill faults), Telecode implements **engine-native** `ggml_backend_tensor_get`/`set` inside `llama-server` under an explicit `--live-weights` opt-in + slot-drain lock + owner token, supporting `CUDA0`, `CPU`, and all `GGML` quant types cleanly on Windows.
2. **Same-box Valkey wastes host RAM; Valkey's patterns fix `0005` directly:** On a single 64 GB laptop, a local Valkey daemon competes with `server_lmcache` (`7.1 GiB` RAM + `ws_limit_mib=30720`). Instead, we bring Valkey 9.2's **Path Hash radix trie**, **<33 MiB segmented disk I/O**, **TTL**, and **recompute-share KPI** directly into `0005` & `proxy/`, while keeping remote Valkey L3 + `CacheAwareRouter` strictly opt-in for LAN/multi-node setups.
3. **Every edit must beat a random control:** Following `live-weights` (`findings/04-self-edit-controls.md`) and `AlphaEdit`, Telecode's Lab arena enforces `temperature=0`, fixed `seed`, random-sibling/direction controls, exact McNemar paired tests, and automatic `try/finally` restoration.

---

## Measured Verification Summary (2026-12-26 & 2026-12-31, `qwen4-35b-a3b`)

- **`lmcache_ram_compress=true` (`ram_t1` vs `ram_base`, `cache_scenario.py`):** **14/14 bit-identical** (`0.000e+00 max |delta p(top1)|`), trimmed peak rotate RAM (`12,081` vs `12,192 MiB`), and improved latency (`continue` `5,400` vs `5,925 ms`, `compact` `4,170` vs `4,712 ms`).
- **Lossy low-bit host KV + R-KV pruning + `hybrid_q8` (`ram_t2`/`ram_t3`/`ram_t3_opt`):** Drifted greedy outputs (`0/14` identical, `max |delta p| = 0.46`) and slowed `continue` (`6,549–11,169 ms` vs `5,400 ms`); left disabled by default per the tuning rule.
- **Radix-Trie LMCache + `--lmcache-impress --lmcache-disk-chunk-mb 16 --live-weights --routing-trace` (`b_p5_impress_lw` vs `b_p5_cur` at `ctx=1M, parallel=5`):** **21/21 bit-identical** (`0.000e+00` across `672` aligned positions), `99.97%` reuse (`304,882 / 304,978` tokens in `rotate`, `160,222` restored, `0` failed restores), `10,714 MiB` peak VRAM (~`936 MiB` below the `11,650 MiB` guard), `15,501 MiB` peak RAM, and faster `rotate` (`4,633 ms` TTFT vs `4,901 ms`).
- **Lean Surgery Mode (`TeleLab` `/lab`):** Capping `ctx=65,536`, `parallel=1`, disabling `lmcache`, and omitting `mmproj`/`draft`/`shard` cuts hybrid `vram_ram` estimated RAM from `~30.2 GiB` to `~17.5 GiB` (while streaming rank-1/SVD `.lora.gguf` offline exports use `0 MiB` VRAM, `~32 MiB` RAM, and `~52 MiB` disk).
