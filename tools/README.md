# tools/

Scripts for testing and maintaining the llama.cpp side of telecode. Everything runs from the repo root; the generic ones take their inputs as
arguments and know nothing about a particular model. Python: `telecode-venv\Scripts\python.exe` (it has aiohttp / PySide6 that telecode itself needs).

## Safety first (12 GB laptop GPU)

A GPU whose dedicated memory reaches **about 11.7 GB (Task Manager GiB, = 11981 MiB in nvidia-smi)** hard-crashes this machine (bugcheck 0x20001,
three times). Rules for every test that loads a model:

- one llama-server at a time, never two; close the Android emulator first (it takes ~3.4 GB of VRAM)
- stay at or below **11,650 MiB** in use including the desktop (about 11.7 GB hard-crashes the machine); `moe_cache_bench.py` and `bench_matrix.py`
  kill the server above `vram_limit` (pass `--vram-limit 11650`); `vram_guard.py` is a second, independent watcher
- look at the plan first: `vram_plan.py` prints what llama-server will use **without loading the weights**
- no power cut or battery during a test, and compare speeds only inside one session: a laptop varies 2x between runs

## Generic tools

| tool | what it does |
|---|---|
| `vram_plan.py MODEL [--ctx N] [--set key=v1,v2] [-- extra args]` | llama-server's own memory plan (model + KV of every slot + compute buffers + draft context) for a matrix of settings, no weights loaded, a few seconds each. Add ~450 MiB for the CUDA runtime. |
| `vram_guard.py --limit-mib N [--ram-limit-mib M]` | logs the GPU memory every second and kills llama-server above the limit; `--ram-limit-mib` kills a llama-server whose working set passes M (the 30 GB server RAM ceiling, e.g. for HiDraft tests). |
| `spec_bench.py --config CASES.json` | speculative decoding per configuration on telecode's argv (+ `set` overrides): write / code / edit (copy-heavy, prefilled) / deep (~29k context) tasks, decode tok/s, draft acceptance, peak VRAM; preflight plan first (a `known_peak_mib` lets a plan-less config run), VRAM kill. Run with the telecode venv python on an idle CPU (the 35B hybrid computes experts on the CPU). Each configuration: `<out without .jsonl>/<label>/` with the server log and `run.json`. |
| `bench_record.py` | the standard run record: every bench writes `run.json` (build, exact argv, env, conditions incl. power cap and CPU load, results, step times, profiler summaries, GPU / server-CPU samples every 2 s) through `Recorder`; format in `docs/dev/bench-record.md`. `python tools/bench_record.py RUN_DIR` re-parses a log. New bench tools use it instead of their own result files. |
| `bench_sampler.ps1 <dir>` | legacy: GPU power / util / temp and server CPU every 2 s into `samples.csv`. New runs sample in-process into `run.json`; `step_times.py` reads that first. |
| `moe_cache_bench.py` | one configuration: telecode's own command line for a model (+ `--set`, `--extra`), fixed greedy prompts, tokens/s, an output hash, the peak VRAM. `--slots N` every prompt to N slots at once, each with its own filler (N parallel conversations; adds per-slot and wall-clock speeds), `--pad-tokens T` cuts the filler to T tokens by the server's tokenizer. `--pad` long prompts (one repeated sentence), `--pad-file` real text as the long prompt, `--chat` chat turns (thinking + answer), `--cache-prompt` one prefill then decode at that context, `--probs` token probabilities, `--vram-limit` kill level, `--exe` binary under test. |
| `cache_scenario.py --model M [--scenarios continue,compact,toolchange,rotate,parallel]` | prompt reuse in agent-like conversations on telecode's argv (moe_cache_bench's settings copy, `--set`, `--env`, `--exe`, `--ctx` 1000000, `--slots` 5, VRAM kill): OpenAI messages to `/v1/chat/completions` (message spans, as proxy traffic) with `cache_prompt`, greedy, top-5 logprobs; prompts from repo source sized by `/tokenize`, the same messages through `/apply-template` for the reuse bookkeeping (`--no-template`: plain text to `/completion`). Per request: prompt tokens, reusable (longest prefix shared with an earlier prompt), `cache_n`, `prompt_n`, re-read waste, TTFT, wall, output hash; per scenario totals, the server RAM peak and the server log's checkpoint / LMCache activity (checkpoints created / restored / erased and their MiB, most held per slot, LMCache saves / restores / lends and MiB; the checkpoint lines are trace level, so the server gets `-lv 4` unless `--no-trace`), in `run.json`. `--compare DIR_A DIR_B`: identical outputs per request, first differing token, mean \|delta p(top1)\| (judging lossy cache changes). |
| `knob_bench.sh` + `step_times.py` | one run per knob variant at 5 slots x ~150k (round 2: every slot decoding at depth, step trace on), GPU power / load / temp and server CPU sampled every 2 s, then ms per step at equal batch size, prefill, VRAM, RAM, energy, CPU per token and the slot spread per run. The method of record for patch knobs (docs/llama-patch-series.md "Measuring a tweak"); `SAMPLING=agent` for anything that touches drafting. Variants: `--set` edits in `sets()`, environment variables in `envs()`, combined with `+`; `EXE=` (scratch build), `SLOTS`, `PAD`, `PROMPTS`, `NPRED`, `EXTRA`; no quiet-CPU wait unless `QUIET=1`. `step_times.py` pools repeats per variant. Add a variant here instead of writing a batch script. `AB=N ABV=<variant>`: N in-server A/B pairs (one prefill). `SLOTCACHE=<dir>`: each slot's state is read once and restored by later runs (moe_cache_bench `--slot-cache`, bit-exact, ~6 min less per 5 x 150k run); compare such runs only with each other. Writes `batch.jsonl` (one line per run) next to the runs. |
| `realwork/` (`run_round.sh`, `build_round.sh`, `full_round.sh`, `analyze.py`, `speed_report.py`, `scorer/` incl. `check_page.js`) | real Claude Code sessions, 5 at once, through the running Telecode: cache behaviour on real traffic (cached %, re-read after an append, prompt-share copies, asserts) and scored accuracy on build tasks (falling sand, voxel sandbox, dungeon crawler, particles, a class with hidden tests). `full_round.sh` gives the sessions the full toolset (headless Chrome MCP); `speed_report.py` reads prompt / decode speed of a round from llama.log. Not a synthetic speed bench; see `realwork/README.md`. |
| `bench_index.py [--root data/bench] [--since DATE] [--group model,slots,depth,power,cpu] [--where k=v]` | no model, no GPU: mines every bench run under `data/bench` (`run.json` records first, else the llama-server logs, the bench's JSON summary, batch lines with AC / CPU load, `samples.csv` matched by time, spec / context bench files) into `data/bench/index.jsonl` + `index.csv`, and prints medians grouped by model, slots, depth, GPU power and CPU load. |
| `agent_load_test.sh` | five Claude Code agents at once through the proxy (:1235), each with its own app variant and instruction style (dungeon / physics / research): the real-workload check of a tuned profile at n = 5. Needs telecode running. |
| `replay_bench.py {build,curate,degrade,run,score,report,baseline,diff} [--bench-dir DIR] [--set S] [--model M] [--slots N] [--replay-mode shadow\|multiturn] [--contract] [--managed]` | standalone transcript-replay benchmark: curates frozen stratified tasks from `~/.claude/projects` (or runs frozen sets like `.state/local-bench/standard-200`), executes single-turn shadow or multi-turn `turns.json` replays concurrently (`--slots N`) against the proxy (`:1235`), `llama-server`, `claude` CLI, or a `--managed` `llama-server` with VRAM guard + `bench_record`, scores strict/repairable/lenient JSON, schema, factual outcomes & optional semantic judge, and tracks baselines/diffs + TTFT/TG throughput. |
| `bench_matrix.py CASES.json [--baseline RESULTS.jsonl]` | a list of configurations through the bench, one at a time, with the VRAM kill, stopping at the first failure; compares output hashes with an earlier run = a regression check. See `bench_matrix.example.json`. Output under `data/bench/matrix/<time>/`, each case with its `run.json`. |
| `ocr_bench.py --model M [--thinking] [--levels ...] [--set k=v]` | OCR accuracy of a vision model on generated images with known text (clean to nearly illegible, plus full pages), same seed = same images. `--thinking` with the `page` level is what exposes lossy MoE settings: short answers do not. Writes `<out>/<label>/run.json`. |
| `compare_runs.py texts|probs` | how far two runs agree: shared prefix of the texts, or the first different token with the two best probabilities (a near-tie is harmless). |
| `patch_series.py regen|verify|independent|upgrade-check TAG` | maintain `patches/llama.cpp` (see below); `independent` applies every subset of the series to a clean worktree (the group-independence check). |
| `build_llama.ps1 [-Target ...] [-Jobs 2]` | build a llama.cpp checkout with Visual Studio, gently and until nothing is left to do. |
| `sanitize_server.py` | llama-server under compute-sanitizer memcheck with one small request. |
| `parallel_download.py URL OUT` | resumable download over many parallel ranged connections (a model file over a slow single connection). |
| `settings_audit_static.py`, `settings_audit_combo.py`, `settings_audit_coverage.py` | no model, no GPU: every settings key emits exactly its flag, 400 random combinations have no duplicate or unknown flags, every flag that only the patched build has a setting and a tray row. |

## Tools for the patched llama.cpp features

| tool | what it does |
|---|---|
| `moe_cache_lru_fuzz.bat` / `.cpp` | the expert-cache planner (`src/llama-moe-cache.cpp`) on random input, no GPU: invariants over 160000 steps. `FUZZ_TRACE=1` prints a fingerprint of the whole state per seed: build it against two versions and the traces must be equal for a refactor to be safe. |
| `vec_dot_xn_bench.py --exe test-vec-dot-x4.exe [--write tools/vec_dot_xn_wins.json]` | the CPU multi-token dot products (0007) against the single-row and tiled paths, 2..64 tokens, alternating rounds; writes the per-type win list and `_tiled_from` crossovers that `gen_vec_dot_xn.py` turns into `quants-xn.inc`. `--score-only` re-scores an earlier run. |
| `build_head_subset_ids.py` | ranks the tokens of your own text for `--head-subset-ids` and `--spec-draft-head-subset-ids`. |
| `prune_layers.py` | ShortGPT structural layer pruner: removes redundant middle layers from GGUF models so 27B-32B dense models fit 100% in 12GB VRAM at 40+ tok/s. |
| `prune_vocab.py` | Offline vocabulary trimmer: prunes unused multilingual tokens from `token_embd` and `output.weight`, saving 1.0–1.8 GB VRAM. |
| `build_open_pencil.py`, `vendor_drift.py` | TeleDesign editor build, vendored llama.cpp forks (see CLAUDE.md). |

## Typical workflows

**Is a new build / flag safe?** `bench_matrix.py cases.json --baseline <old>/results.jsonl` after `vram_plan.py` shows the memory fits: equal hashes = same
output. Differences: `compare_runs.py probs` tells a near-tie from a real change.

**Which settings fit the GPU?** `python tools/vram_plan.py qwen3.8-27b --ctx 80000 --set ub=512,2048 -- -np 1` (the table of context, micro-batch, slots,
draft depth against memory). Measured on this machine: the plan plus ~450 MiB is the real peak.

**Changing the llama.cpp patches.** Work in `build/llama.cpp` (it is disposable; the patches are the artifact), build with `build_llama.ps1`, test, then
`python tools/patch_series.py regen` (rewrites the patches from the working tree and proves the series applies to a clean `git archive HEAD`).
`patch_series.py upgrade-check b11641` says which patch fails on a newer upstream tag. Exact diffs (somebody else's patch, an upstream PR) are marked
`"exact": true` in `patches/llama.cpp/series.json` and are never rewritten.
