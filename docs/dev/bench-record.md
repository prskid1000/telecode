# Benchmark run record (`run.json`, schema 1)

Every llama.cpp benchmark run writes one `run.json` into its output folder, next to the server log (`tc_<label>.log`). It is written
by `tools/bench_record.py` (`Recorder`), so every tool records the same things in the same shape. `tools/bench_index.py` and
`tools/step_times.py` read it first; runs older than 2026-12-14 have no record and are parsed from their logs and summary lines.

Rule: a new bench tool, or a new measurement in an existing one, goes through `Recorder`. No tool invents its own result file. The
one-line JSON summary on stdout stays (scripts read it), and it is the `results` block of the record.

| block | contents |
|---|---|
| `schema` | `1`; bump it when a field changes meaning |
| `meta` | `time` / `end` (local ISO), `fingerprint` (16 hex: model file, argv without ports / temp paths, env, slots, depth, prompts, n_predict, sampling, A/B pairs, the hashes of the build's binaries; equal = the same measurement. Runs before 2026-12-24 stored one with the build commit instead, which many builds share; `find_repeats` computes theirs again from the record), `tool`, `args` (the tool's own arguments), `label`, `variant` (`BENCH_VARIANT`, set by `knob_bench.sh`), `ab_env` (`GGML_AB`: variant B of an in-server A/B), `repeats` (earlier run folders with the same fingerprint, found at start; `moe_cache_bench.py` prints them, and `--no-repeat` exits with code 3 instead of measuring again) |
| `build` | `exe`; `files`: mtime + first 12 hex of the sha256 of `llama-server.exe`, `llama-server-impl.dll`, `llama-common.dll` (since 2026-12-24), `llama.dll`, `ggml-cuda.dll`, `ggml-cpu.dll`, `ggml-base.dll`; `source` / `commit` / `branch` / `dirty` when the binary sits in (or under) a git tree such as `D:/q9rb`; `series_tag` from `patches/llama.cpp/series.json` |
| `config` | `model` (the telecode model name), `model_file`, `argv` (the exact llama-server command line), `env` (every `GGML_*` / `LLAMA_*` / `CUDA_*` variable the server got: the profile's extras, the variant's, `GGML_AB`), `slots`, `depth` (padded prompt tokens per slot), `prompts`, `n_predict`, `sampling` (`greedy` / `agent`), `sets`, `extra`, `ab_pairs` |
| `conditions` | at the start: `ac`, `charge_pct`, `cpu_load_start_pct`, `gpu`, `gpu_power_cap_w` (enforced limit: about 45 in Vantage quiet, 140 in Performance on the charger), `gpu_power_limit_w`, `gpu_sm_max_mhz`, `gpu_mem_used_start_mib`, `driver`, `top_processes` (the six busiest processes, the load that is not the bench); over the run: `gpu_power_avg_w`, `gpu_util_avg_pct`, `gpu_temp_max_c`, `server_cpu_s`; while the GPU works (util > 50 %): `gpu_sm_avg_mhz`, `gpu_thermal_pct` / `gpu_power_cap_pct` (share of samples whose clock was held back by heat / by the power limit); CPU from the RAPL meters and counters via one `typeperf` (Windows, no admin): `cpu_pkg_avg_w`, `cpu_pkg_wh`, `cpu_cores_avg_w`, `cpu_util_avg_pct` (system-wide, every process), `cpu_perf_avg_pct` (clock vs base, 100 = base); the CPU split (since 2026-12-16): `cpu_all_s` (busy CPU seconds of the whole machine), `cpu_other_s` (= all minus the server), `cpu_other_avg_cores`, `cpu_other_pct_machine`, and on the server's `--cpu-mask` cores `cpu_pin_cores`, `cpu_pin_busy_pct`, `cpu_pin_other_pct` (other work on the bench's own cores; a lower bound, server threads outside the mask count as the server's) |
| `results` | the tool's summary line: `pp_tok_s`, `tg_tok_s`, `rounds` [{`s`, `prompt_tokens`, `tokens`, `wall_tok_s`}], `slot_runs`, `peak_vram_mib`, `server_ram_mib`, `ram_free_mib`, `ready_s`, `outputs_sha256`, `ab_rounds` / `ab`, or `error` |
| `steps` | from the step trace: `busy_slots` (the most busy slots of the run), `by_variant` {`A` / `B`: {batch size: {`median_ms`, `n`}}} over the steps in which every busy slot generates and the batch holds generated tokens only, `small_steps_median_ms` (batches of 24 tokens or fewer) |
| `acceptance` | `accepted`, `drafted`, `rate`, `mean_len` (task 0, the warm-up, left out) |
| `sched_prof` | per split count (82 = a decode graph of the 35B, 121 = a prompt batch): median `wall_ms`, `cpu_ms`, `launch_ms`, `waits_ms`, `copies_ms`, `tail_ms`, `n` (only with `GGML_SCHED_PROF`) |
| `cuda_graphs` | per kind (`replay`, `capture`, `changed`, `incompatible`, `off`, `warmup`): `count`, `avg_ms` host time of the compute call (only with `GGML_CUDA_GRAPH_STATS`) |
| `kv_host_paths` | per kv-host attention path (`gather`, `whole`, `distinct`, `direct (...)`, `device (...)`): `count`, `avg_mib` read from host memory (only with `GGML_CUDA_KV_HOST_PATH`) |
| `gpu_ops_decode_ms` | top 30 GPU ops by time per decode print of the op profile (only with `GGML_CUDA_OP_PROFILE`, graphs off) |
| `samples` | every 2 s: `t`, `power_w`, `gpu_util`, `temp_c`, `sm_mhz`, `vram_mib`, `srv_cpu_s`, `all_cpu_s` / `pin_cpu_s` (busy CPU seconds since the first sample: every logical CPU / the server's mask) |

Reading a record: `python tools/bench_record.py RUN_DIR` re-parses its log; `bench_record.load(run_dir)` returns the dict.

Comparing runs: `tg_tok_s` is the plain mean of the per-request generation speeds (10 requests in a 5-slot run). One request that
finishes alone (no other slot busy) runs several times faster than the rest and moves the mean by tens of percent (2026-12-16:
329.7 vs 127.3 t/s for one request decided a "36 %" gap whose real size was 3 to 6 %). Compare runs on the round wall times
(`rounds[].s`, `rounds[].wall_tok_s`), the prompt speed and the decode step times (`steps`), never on `tg_tok_s` alone.

What the profiler numbers mean (and the traps) is in [docs/llama-tuning-guide.md](../llama-tuning-guide.md) "Reading the profilers".
