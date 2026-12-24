# tools/knob_bench.sh: one run per variant (default 5 slots x ~150k, 2 prompts per slot: round 2 = all slots decoding at depth), step trace on.
# usage: OUT=data/bench/<dir> [VARIANTS="base pd pd+sprof ... base"] [NPRED=768] [SAMPLING=greedy|agent] [SLOTS=5] [PAD=150000]
#        [PROMPTS=2] [EXE=llama/llama-server.exe] [EXTRA="--set k=v ..."] [QUIET=1] [AB=N ABV=<env variant>] [MIB=<moe_hybrid_mib>] bash tools/knob_bench.sh
#        MIB overrides the forced moe_hybrid_mib (default 5952). The 5952 baseline predates the current profile; on a 12 GB card with
#        the desktop up it can push the server past the VRAM guard at startup, so size it to what fits (e.g. MIB=4096).
#        (each run writes run.json with its own GPU / CPU samples; tools/bench_sampler.ps1 is only for older runs)
# SLOTCACHE=<dir>: each slot's 150k state is read once, saved there and restored by every later run (~6 min less per run at
# 5 x 150k; round 1 then reads the 4096-token chunk at depth). Compare such runs only with runs that also used SLOTCACHE.
# AB=N ABV=v: each listed variant is A, and N pairs of extra rounds (A B B A ...) run in the same loaded server with v's environment
# variables as variant B (GGML_AB, needs a build with ggml-ab.h and a knob that reads it). Rounds after the first prefill only the
# new suffix, so a pair costs two decode rounds. step_times.py splits the steps of such a run into A and B.
# A variant is one name from sets() / envs() or several joined with "+" (e.g. pd+sprof): sets() gives --set edits, envs() environment
# variables for llama-server. Variants that only switch an environment variable or a runtime knob can also be measured inside one loaded
# server (AB=1 below), which saves the prefill of every run. Read the result with: python tools/step_times.py <dir>
# CHECK=1 only checks the variant names and that the binary reads their variables, and exits.
# The CPU is not waited for by default (2026-12-14: real agent runs share the machine with other work); the load at the start of each run
# is logged next to it. QUIET=1 waits for three readings under 35 % first (no time limit).
export PYTHONIOENCODING=utf-8
D=${OUT:?set OUT=data/bench/<dir>}; mkdir -p $D; cp -n tools/bench_state.ps1 $D/state.ps1 2>/dev/null
quiet() {
  [ "${QUIET:-0}" = 1 ] || return 0
  ok=0
  while [ $ok -lt 3 ]; do
    l=$(powershell -NoProfile -Command "(Get-CimInstance Win32_Processor).LoadPercentage"); l=${l//[^0-9]/}
    if [ "${l:-100}" -lt 35 ]; then ok=$((ok+1)); else ok=0; fi
    sleep 10
  done
}
sets() {
  case $1 in
    base)   echo "" ;;
    kvpool) echo "--set kv_index_vram=pooled" ;;
    inpl)   echo "--set indexer_inplace=true" ;;
    nopack) echo "--set fattn_vec_pack=false" ;;
    nox4)   echo "--set cpu_vec_dot_x4=false" ;;
    ub4096) echo "--set ubatch_size=4096" ;;
    ub6144) echo "--set batch_size=6144 --set ubatch_size=6144" ;;
    ub8192) echo "--set batch_size=8192 --set ubatch_size=8192" ;;
    mib6336) echo "--set moe_hybrid_mib=6336" ;;   # the ~400 MiB LLAMA_MOE_LEND_SMALL_POOLS frees, as slots
    defer16) echo "--set prompt_defer_steps=16" ;;
    defer32) echo "--set prompt_defer_steps=32" ;;
    nodist) echo "--set kv_host_distinct=0" ;;
    ng16)   echo "--set spec_ngram_mod_n_max=16" ;;
    ng24)   echo "--set spec_ngram_mod_n_max=24" ;;
    mtpng)  echo "--set spec_type=draft-mtp,ngram-mod --set draft_model=null --set draft_n=2" ;;
    nong)   echo "--set spec_type=draft-mtp --set draft_model=null --set draft_n=2" ;;
    mtp3)   echo "--set spec_type=draft-mtp --set draft_model=null --set draft_n=3" ;;
    mtp1)   echo "--set spec_type=draft-mtp --set draft_model=null --set draft_n=1" ;;
    dflr4)  echo "--set spec_type=draft-dflash2 --set draft_model=D:/.models/qwen4-35B/dflash2-radixark/dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=4" ;;
    dfli4)  echo "--set spec_type=draft-dflash2 --set draft_model=D:/.models/qwen4-35B/dflash2-incoai/incoai-dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=4" ;;
    dfli4ng) echo "--set spec_type=draft-dflash2,ngram-mod --set draft_model=D:/.models/qwen4-35B/dflash2-incoai/incoai-dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=4" ;;
    dn4)    echo "--set draft_n=4" ;;                     # the live drafter (DFlash2 + ngram-mod), 4 draft tokens
    dn5)    echo "--set draft_n=5" ;;
    dfli3ng) echo "--set spec_type=draft-dflash2,ngram-mod --set draft_model=D:/.models/qwen4-35B/dflash2-incoai/incoai-dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=3" ;;
    dfli7)  echo "--set spec_type=draft-dflash2 --set draft_model=D:/.models/qwen4-35B/dflash2-incoai/incoai-dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=7" ;;
    kvpool56) echo "--set kv_index_vram=pooled --set moe_hybrid_mib=5600" ;;
    mib56)  echo "--set moe_hybrid_mib=5600" ;;
    kvp50)  echo "--set kv_index_vram=pooled --set moe_hybrid_mib=5000" ;;
    mib63)  echo "--set moe_hybrid_mib=6300" ;;
    oprof)  echo "--set trace_op_profile=true" ;;
    pd)     echo "--set spec_draft_sampling=probabilistic --set spec_verify=block" ;;
    ps2048) echo "--set prompt_share_min=2048" ;;
    place)  echo "--set ctx_checkpoint_place=true" ;;
    noplayce) echo "--set ctx_checkpoint_place=false" ;;  # placement off (spaced checkpoints): the A/B base for `place`
    fused)  echo "--set moe_hybrid_fused_cpu=true" ;;    # CPU experts in two fused ops
    pmax1k) echo "--set moe_hybrid_prompt_max=1024" ;;   # batches of 65..1024 tokens run hybrid too
    pmax256) echo "--set moe_hybrid_prompt_max=256" ;;   # batches of 65..256 tokens run hybrid too
    pmax512) echo "--set moe_hybrid_prompt_max=512" ;;   # batches of 65..512 tokens run hybrid too
    noinpl) echo "--set indexer_inplace=false" ;;        # the in-place indexer off (it is on in the profile)
    nopf)   echo "--set moe_hybrid_prefetch=0" ;;        # no second-stream expert prefetch
    mt32)   echo "--set moe_hybrid_max_tokens=32" ;;     # largest batch run hybrid (live 64)
    mt128)  echo "--set moe_hybrid_max_tokens=128" ;;
    sfx)    echo "--set spec_type=draft-dflash2,ngram-suffix" ;;  # suffix drafter instead of ngram-mod
    sfxmod) echo "--set spec_type=draft-dflash2,ngram-mod,ngram-suffix" ;;  # all three: suffix first, then ngram-mod, then DFlash2
    *) return 1 ;;
  esac
}
# environment variables for llama-server (inherited through the bench; the profile's own extras are added on top)
envs() {
  case $1 in
    pathtr)   echo "GGML_CUDA_KV_HOST_PATH=200" ;;           # log the kv-host attention path every 200 calls
    sprof)    echo "GGML_SCHED_PROF=20" ;;                   # scheduler split timing every 20 graphs
    opprof)   echo "GGML_CUDA_OP_PROFILE=2 GGML_CUDA_DISABLE_GRAPHS=1" ;;  # GPU time per op and shape
    q8off)    echo "GGML_CPU_Q8K_AVX2=0 GGML_CPU_MMID_SKIP_UNUSED=0" ;;    # reference Q8_K quantiser, no unused-row skip
    xnoff)    echo "GGML_CPU_VEC_DOT_XN=0" ;;                # CPU multi-token dot products off
    gstats)   echo "GGML_CUDA_GRAPH_STATS=500" ;;
    nograph)  echo "GGML_CUDA_DISABLE_GRAPHS=1" ;;           # CUDA graphs off (A/B-aware with ggml-ab.h)           # CUDA graph replay / capture / direct (and why) every 500 computes
    nochunk)  echo "GGML_CUDA_MMID_CHUNK=0" ;;              # IQ1_M MUL_MAT_ID above 6 tokens back on the syncing fallback
    dedup)    echo "GGML_CUDA_KV_HOST_DEDUP=1" ;;           # decode gather copies each distinct K/V row once
    nodedup)  echo "GGML_CUDA_KV_HOST_DEDUP=0" ;;
    qload)    echo "GGML_CUDA_FA_QLOAD=1" ;;                 # prompt attention reads q4_0 / q8_0 K/V in place (no f16 copy)
    qload2)   echo "GGML_CUDA_FA_QLOAD=2" ;;                 # verify mode: both paths, NaN where they differ
    trim)     echo "LLAMA_KV_INDEX_TRIM=1" ;;               # index cache rows without the pooled key (kv_host + kv_index_vram=pooled)
    async)    echo "LLAMA_SERVER_ASYNC_DECODE=1" ;;         # deferred decode sync
    small)    echo "LLAMA_MOE_LEND_SMALL_POOLS=1" ;;        # lend keeps free only what a small batch needs, not a full pool rebuild
    toklazy)  echo "LLAMA_TOK_EMBD_LAZY=1" ;;               # token table read a row per token on demand (lazy read)
    *) return 1 ;;
  esac
}
# "a+b": the --set edits and environment variables of every part
vsets() { local o=""; for p in ${1//+/ }; do o="$o $(sets $p)"; done; echo $o; }
venvs() { local o=""; for p in ${1//+/ }; do o="$o $(envs $p)"; done; echo $o; }
# an unknown name, or a variable this build does not read, would run as plain base and be recorded under the variant's name
VARIANTS=${VARIANTS:-base kvpool inpl nopack nox4 ub4096 defer16 base}
EXE=${EXE:-llama/llama-server.exe}
reads() { grep -aqE "$1([^A-Za-z0-9_]|\$)" "$(dirname "$EXE")"/*.dll "$EXE" 2>/dev/null; }
for V in $VARIANTS ${AB:+${ABV:?set ABV with AB}}; do
  for p in ${V//+/ }; do
    sets $p >/dev/null || envs $p >/dev/null || { echo "unknown variant: $p" >&2; exit 2; }
  done
  for e in $(venvs $V); do
    reads "${e%%=*}" || { echo "variant $V: $EXE does not read ${e%%=*}" >&2; exit 2; }
  done
done
if [ -n "${AB:-}" ]; then
  [ -n "$(venvs $ABV)" ] && [ -z "$(vsets $ABV)" ] || { echo "ABV=$ABV: only environment variables can switch inside one server" >&2; exit 2; }
  reads GGML_AB || { echo "AB: $EXE has no in-server A/B switch (GGML_AB): both variants would be the same" >&2; exit 2; }
fi
[ -n "${CHECK:-}" ] && { echo "variants ok: $VARIANTS"; exit 0; }
i=0
for V in $VARIANTS; do
  i=$((i+1)); quiet
  st=$(powershell -NoProfile -ExecutionPolicy Bypass -File $D/state.ps1 | tr -d "\r")
  E=$(venvs $V); L=$V; ABA=""
  if [ -n "${AB:-}" ]; then E="$E GGML_AB=$(venvs ${ABV:?set ABV with AB} | tr ' ' ',')"; L="${V}_ab_${ABV}"; ABA="--ab $AB"; fi
  env BENCH_VARIANT=$V $E telecode-venv/Scripts/python.exe tools/moe_cache_bench.py --model qwen4-35b-a3b --no-safe --ctx 1000000 --slots ${SLOTS:-5} \
    --pad-tokens ${PAD:-150000} --cache-prompt --pad-file proxy/server.py --pad-file proxy/translate.py --pad-file tray/qt_sections.py \
    --prompts ${PROMPTS:-2} --n-predict ${NPRED:-768} --sampling ${SAMPLING:-greedy} --vram-limit 11650 --ready-timeout 300 \
    --exe $EXE --out $D/r${i}_$L --set moe_hybrid_auto=false --set moe_hybrid_mib=${MIB:-5952} --set trace_steps=true \
    ${SLOTCACHE:+--slot-cache $SLOTCACHE} ${EXTRA:-} $ABA $(vsets $V) --label $L > $D/r${i}_$L.txt 2>&1
  rc=$?; echo "run $i $L exit $rc [$st] env [$E]: $(tail -1 $D/r${i}_$L.txt | cut -c1-160)"
  # the batch index: one line per run, its record is $D/r${i}_$L/run.json (docs/dev/bench-record.md)
  printf '{"i": %d, "variant": "%s", "label": "%s", "dir": "r%d_%s", "exit": %d, "state": "%s"}\n' $i "$V" "$L" $i "$L" $rc "$st" >> $D/batch.jsonl
done
echo KNOB_BENCH_DONE
