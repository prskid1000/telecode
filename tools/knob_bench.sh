# tools/knob_bench.sh: one run per variant, 5 slots x ~150k, 2 prompts per slot (round 2 = all slots decoding at depth), step trace on.
# usage: OUT=data/bench/<dir> [VARIANTS="base bell ... base"] [NPRED=768] [SAMPLING=greedy|agent] bash tools/knob_bench.sh   (run tools/bench_sampler.ps1 <dir> alongside)
# add a variant: one line in sets(). Read the result with: python tools/step_times.py <dir>
export PYTHONIOENCODING=utf-8
D=${OUT:?set OUT=data/bench/<dir>}; mkdir -p $D; cp -n tools/bench_state.ps1 $D/state.ps1 2>/dev/null
quiet() {
  ok=0; t0=$(date +%s)
  while [ $ok -lt 3 ]; do
    l=$(powershell -NoProfile -Command "(Get-CimInstance Win32_Processor).LoadPercentage"); l=${l//[^0-9]/}
    if [ "${l:-100}" -lt 35 ]; then ok=$((ok+1)); else ok=0; fi
    if [ $(( $(date +%s) - t0 )) -gt 600 ]; then echo "(CPU still $l% after 10 min, running anyway)"; return; fi
    sleep 10
  done
}
sets() {
  case $1 in
    base)   echo "" ;;
    bell)   echo "--set moe_doorbell=true --set moe_hybrid_dedup=false" ;;
    swap)   echo "--set moe_swap_steps=4" ;;
    kvpool) echo "--set kv_index_vram=pooled" ;;
    inpl)   echo "--set indexer_inplace=true" ;;
    nopack) echo "--set fattn_vec_pack=false" ;;
    nox4)   echo "--set cpu_vec_dot_x4=false" ;;
    sacc)   echo "--set spec_adaptive=accept" ;;
    sjoint) echo "--set spec_adaptive=joint" ;;
    ub4096) echo "--set ubatch_size=4096" ;;
    defer16) echo "--set prompt_defer_steps=16" ;;
    defer32) echo "--set prompt_defer_steps=32" ;;
    nodist) echo "--set kv_host_distinct=0" ;;
    dist2)  echo "--set kv_host_distinct=2" ;;
    ng16)   echo "--set spec_ngram_mod_n_max=16" ;;
    ng24)   echo "--set spec_ngram_mod_n_max=24" ;;
    mtpng)  echo "--set spec_type=draft-mtp,ngram-mod --set draft_model=null --set draft_n=2" ;;
    nong)   echo "--set spec_type=draft-mtp --set draft_model=null --set draft_n=2" ;;
    mtp3)   echo "--set spec_type=draft-mtp --set draft_model=null --set draft_n=3" ;;
    mtp1)   echo "--set spec_type=draft-mtp --set draft_model=null --set draft_n=1" ;;
    dflr4)  echo "--set spec_type=draft-dflash2 --set draft_model=D:/.models/qwen4-35B/dflash2-radixark/dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=4" ;;
    dfli4)  echo "--set spec_type=draft-dflash2 --set draft_model=D:/.models/qwen4-35B/dflash2-incoai/incoai-dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=4" ;;
    dfli4ng) echo "--set spec_type=draft-dflash2,ngram-mod --set draft_model=D:/.models/qwen4-35B/dflash2-incoai/incoai-dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=4" ;;
    dfli3ng) echo "--set spec_type=draft-dflash2,ngram-mod --set draft_model=D:/.models/qwen4-35B/dflash2-incoai/incoai-dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=3" ;;
    dfli7)  echo "--set spec_type=draft-dflash2 --set draft_model=D:/.models/qwen4-35B/dflash2-incoai/incoai-dflash2-Qwen4-35B-A3B-Q8_0.gguf --set draft_n=7" ;;
    kvpool56) echo "--set kv_index_vram=pooled --set moe_hybrid_mib=5600" ;;
    mib56)  echo "--set moe_hybrid_mib=5600" ;;
    kvp50)  echo "--set kv_index_vram=pooled --set moe_hybrid_mib=5000" ;;
    mib63)  echo "--set moe_hybrid_mib=6300" ;;
    oprof)  echo "--set trace_op_profile=true" ;;
  esac
}
i=0
for V in ${VARIANTS:-base bell swap kvpool inpl nopack nox4 sacc sjoint ub4096 defer16 base}; do
  i=$((i+1)); quiet
  st=$(powershell -NoProfile -ExecutionPolicy Bypass -File $D/state.ps1 | tr -d "\r")
  telecode-venv/Scripts/python.exe tools/moe_cache_bench.py --model qwen4-35b-a3b --no-safe --ctx 1000000 --slots 5 --pad-tokens 150000 --cache-prompt --pad-file proxy/server.py --pad-file proxy/translate.py --pad-file tray/qt_sections.py --prompts 2 --n-predict ${NPRED:-768} --sampling ${SAMPLING:-greedy} --vram-limit 11650 --ready-timeout 300 --exe llama/llama-server.exe --out $D/r${i}_$V --set moe_hybrid_auto=false --set moe_hybrid_mib=5952 --set trace_steps=true $(sets $V) --label $V > $D/r${i}_$V.txt 2>&1
  rc=$?; echo "run $i $V exit $rc [$st]: $(tail -1 $D/r${i}_$V.txt | cut -c1-160)"
done
echo P2_DONE
